"""Baseline strategies, report, charts and nightly check (issue #15)."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from datetime import date
from itertools import pairwise
from pathlib import Path
from xml.etree import ElementTree

import duckdb
import numpy as np
import pytest

from config.settings import Settings
from trader.backtest import nightly
from trader.backtest.baseline_report import (
    BaselineReport,
    compare_returns,
    first_fit_day,
    main,
    run_baselines,
    summary,
    write_report,
    yearly_returns,
)
from trader.backtest.charts import Line, line_chart, nice_ticks, spread
from trader.backtest.engine import settings_snapshot
from trader.backtest.reproduce import compare, reproduce
from trader.backtest.signal_report import GATE_FAMILY
from trader.backtest.strategies import (
    BUY_AND_HOLD,
    NAIVE,
    PRICE_ALPHA,
    STRATEGY_SETTINGS,
    build_strategy,
)
from trader.data.store import connect, migrate
from trader.research.registry import family_deflated_sharpe, record_trial, trials
from trader.schemas import Side

CLEAN = "a" * 40
DATASET = Path(__file__).parent.parent / nightly.DIRECTORY


@pytest.fixture(scope="module")
def world() -> Iterator[tuple[duckdb.DuckDBPyConnection, BaselineReport]]:
    """The nightly dataset with an official baseline run in it."""
    conn = connect(Path(":memory:"))
    migrate(conn)
    nightly.load_dataset(conn, DATASET)
    s = nightly.nightly_settings()
    start = first_fit_day(conn, nightly.END, s)
    report = run_baselines(
        conn, start, nightly.END, settings=s, limits=nightly._LIMITS, code_commit=CLEAN
    )
    yield conn, report
    conn.close()


World = tuple[duckdb.DuckDBPyConnection, BaselineReport]


# ---------------------------------------------------------------- strategies


def test_the_first_day_already_has_a_fit(world: World) -> None:
    conn, report = world
    assert report.start == date(2022, 7, 1)
    row = conn.execute("SELECT CAST(min(as_of) AS DATE) FROM alpha_models").fetchone()
    assert row == (report.start,)
    assert min(o.decided_on for o in report.runs[PRICE_ALPHA].orders) == report.start


def test_naive_momentum_holds_the_top_names_equally_and_trades_monthly(world: World) -> None:
    _, report = world
    orders = report.runs[NAIVE].orders
    first = [o for o in orders if o.decided_on == report.start]
    assert len(first) == 15 and all(o.side is Side.BUY for o in first)
    values = [float(o.quantity * o.limit_price) for o in first]
    assert max(values) - min(values) < 100_000 * 0.002  # equal but for whole shares
    month_starts = {}
    for d in report.days:
        month_starts.setdefault((d.year, d.month), d)
    assert {o.decided_on for o in orders} <= set(month_starts.values())


def test_price_alpha_goes_through_the_constructor(world: World) -> None:
    _, report = world
    orders = report.runs[PRICE_ALPHA].orders
    per_day: dict[date, int] = {}
    for o in orders:
        per_day[o.decided_on] = per_day.get(o.decided_on, 0) + 1
    # the constructor's order cap, and the deferred orders carried to the next day
    assert max(per_day.values()) == 9
    assert report.days[1] in per_day


def test_buy_and_hold_never_sells_or_rebalances(world: World) -> None:
    _, report = world
    orders = report.runs[BUY_AND_HOLD].orders
    assert {o.side for o in orders} == {Side.BUY}
    assert max(o.decided_on for o in orders) <= report.days[4]
    filled = [o.ticker for o in orders if o.filled_quantity > 0]
    assert len(filled) == len(set(filled))


def test_unknown_strategy_name(world: World) -> None:
    with pytest.raises(KeyError):
        build_strategy(world[0], "mystery", {}, Settings())


def test_alpha_trials_record_every_setting_they_read() -> None:
    recorded = settings_snapshot(Settings(), STRATEGY_SETTINGS[PRICE_ALPHA])
    read = {k for k in Settings.model_fields if k.startswith(("alpha_", "cov_", "construct_"))}
    assert read | {"signal_ic_min_names", "signal_reversal_days"} <= recorded.keys()
    assert "signal_gate_top_n" not in recorded


# ---------------------------------------------------------------- trials


def test_trials_families_and_deflated_sharpe(world: World) -> None:
    conn, report = world
    by_name = {t.config["strategy"]: t for t in trials(conn)}
    assert {n: t.family for n, t in by_name.items()} == {
        PRICE_ALPHA: "baseline",
        NAIVE: "baseline",
        BUY_AND_HOLD: "reference",
    }
    for name in (PRICE_ALPHA, NAIVE):
        t = by_name[name]
        assert (t.deflated_sharpe, t.n_trials) == report.deflated[name]
        assert t.n_trials == 2


def test_price_alpha_trial_can_be_reproduced(world: World) -> None:
    conn, report = world
    before = len(trials(conn))
    r = reproduce(conn, report.runs[PRICE_ALPHA].trial_id, commit=CLEAN)
    assert r.matches and r.same_data and r.same_commit
    assert len(trials(conn)) == before


def test_other_families_can_count_towards_the_trials() -> None:
    conn = connect(Path(":memory:"))
    migrate(conn)
    days = (date(2024, 1, 1), date(2024, 6, 1))
    for family, sharpe in (("baseline", 0.05), (GATE_FAMILY, 0.02), (GATE_FAMILY, 0.09)):
        config = {"strategy": family, "x": sharpe}
        record_trial(
            conn, config, {}, *days, family=family, sharpe=sharpe, n_obs=100, code_commit=CLEAN
        )
    returns = [float(v) for v in np.random.default_rng(1).normal(0.001, 0.01, 100)]
    alone, n_alone = family_deflated_sharpe(conn, "baseline", returns)
    pooled, n_pooled = family_deflated_sharpe(conn, "baseline", returns, also_count=(GATE_FAMILY,))
    assert (n_alone, n_pooled) == (1, 3)
    assert pooled < alone
    conn.close()


# ---------------------------------------------------------------- comparison


def test_comparison_uses_the_difference_series() -> None:
    rng = np.random.default_rng(4)
    base = rng.normal(0.0004, 0.01, 750)
    better = base + rng.normal(0.0005, 0.001, 750)
    s = Settings(bootstrap_samples=200)
    c = compare_returns("a", "b", [float(v) for v in better], [float(v) for v in base], s)
    assert c.active_return == pytest.approx(float((better - base).mean()) * 252)
    assert c.active_return_ci is not None
    assert 0 < c.active_return_ci.low < c.active_return < c.active_return_ci.high
    assert c.beta == pytest.approx(1.0, abs=0.02)


def test_yearly_returns_compound_to_the_total() -> None:
    days = [date(2022, 12, 1), date(2022, 12, 30), date(2023, 6, 1), date(2023, 12, 29)]
    got = yearly_returns(days, [100.0, 110.0, 90.0, 121.0])
    assert got == pytest.approx({2022: 0.10, 2023: 0.10})


# ---------------------------------------------------------------- report and charts


def test_report_files(world: World, tmp_path: Path) -> None:
    _, report = world
    write_report(report, tmp_path)
    md = (tmp_path / "report.md").read_text()
    for text in ("Active returns", "Deflated Sharpe", "Index proxy", "Buy and hold", CLEAN):
        assert text in md
    assert f"trader-reproduce {report.runs[NAIVE].trial_id}" in md
    assert "\u2014" not in md  # no em-dashes in reports
    for name in ("growth.svg", "drawdown.svg", "active.svg"):
        assert f"({name})" in md
        ElementTree.fromstring((tmp_path / name).read_text())
    rows = (tmp_path / "daily.csv").read_text().splitlines()
    assert len(rows) == len(report.days) + 1
    assert json.loads((tmp_path / "summary.json").read_text())["reproducible"] is True


def test_report_command_refuses_uncommitted_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("trader.backtest.baseline_report.configure_logging", lambda: None)
    monkeypatch.setattr("trader.backtest.baseline_report.current_commit", lambda: "x-dirty")
    db = tmp_path / "t.duckdb"
    assert main(["--db", str(db)]) == 2
    assert "--exploratory" in capsys.readouterr().err
    assert not db.exists()


def test_ticks_are_round_and_cover_the_range() -> None:
    assert nice_ticks(-0.101, 0.0) == pytest.approx([-0.15, -0.10, -0.05, 0.0])
    ticks = nice_ticks(98_000, 254_000)
    assert ticks[0] <= 98_000 and ticks[-1] >= 254_000
    assert len(nice_ticks(1.0, 1.0)) > 1


def test_labels_do_not_overlap_and_stay_inside() -> None:
    got = spread([100.0, 101.0, 399.0, 400.0], 18, 72, 400)
    ordered = sorted(got)
    assert all(b - a >= 18 for a, b in pairwise(ordered))
    assert ordered[0] >= 72 and ordered[-1] <= 400


def test_chart_escapes_text_and_is_repeatable() -> None:
    points = ((date(2024, 1, 1), 1.0), (date(2024, 12, 31), 2.0))
    lines = [Line("A & B", "#257de0", points)]
    svg = line_chart("T < U", "s", lines, lambda v: f"{v:.0f}", baseline=0.0)
    assert "A &amp; B" in svg and "T &lt; U" in svg
    assert svg == line_chart("T < U", "s", lines, lambda v: f"{v:.0f}", baseline=0.0)


# ---------------------------------------------------------------- nightly


def test_the_committed_expected_metrics_still_hold(world: World) -> None:
    """The nightly check itself, so a change that moves results shows in its own PR."""
    _, report = world
    expected = json.loads((DATASET / "expected.json").read_text())
    tolerance = Settings().baseline_drift_tolerance
    _, differences = compare(expected, json.loads(json.dumps(summary(report))), tolerance)
    assert differences == ()


def test_nightly_command_fails_on_drift_and_can_accept_it(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(nightly, "configure_logging", lambda: None)
    monkeypatch.setattr(nightly, "run_nightly", lambda directory: world[1])
    shutil.copy(DATASET / "expected.json", tmp_path / "expected.json")
    assert nightly.main(["--dir", str(tmp_path)]) == 0
    moved = json.loads((tmp_path / "expected.json").read_text())
    moved["metrics"][NAIVE]["total_return"] += 0.001
    (tmp_path / "expected.json").write_text(json.dumps(moved))
    capsys.readouterr()
    assert nightly.main(["--dir", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "metrics.naive_momentum.total_return" in out and "DRIFT: 1 of" in out
    assert nightly.main(["--dir", str(tmp_path), "--update"]) == 0
    assert nightly.main(["--dir", str(tmp_path)]) == 0


def test_nightly_settings_ignore_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    before = nightly.nightly_settings()
    monkeypatch.setenv("CONSTRUCT_N", "3")
    monkeypatch.setenv("BASELINE_TOP_N", "3")
    after = nightly.nightly_settings()
    assert (after.construct_n, after.baseline_top_n) == (before.construct_n, before.baseline_top_n)
