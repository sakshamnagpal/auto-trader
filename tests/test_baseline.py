"""Baseline strategies, report, charts and nightly check (issue #15)."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, time
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import cast
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import duckdb
import numpy as np
import pytest

from config.settings import Settings
from trader.backtest import nightly
from trader.backtest.baseline_report import (
    INDEX,
    INDEX_AND_CASH,
    BaselineReport,
    compare_returns,
    first_fit_day,
    index_and_cash,
    main,
    render_markdown,
    run_baselines,
    summary,
    write_report,
    yearly_returns,
)
from trader.backtest.charts import Line, line_chart, nice_ticks, spread
from trader.backtest.engine import BacktestConfig, run_backtest, settings_snapshot
from trader.backtest.metrics import daily_returns
from trader.backtest.reproduce import compare, reproduce
from trader.backtest.result import OrderOutcome
from trader.backtest.signal_report import GATE_FAMILY, TopNStrategy, signals_at
from trader.backtest.strategies import (
    BUY_AND_HOLD,
    NAIVE,
    PRICE_ALPHA,
    STRATEGY_SETTINGS,
    build_strategy,
)
from trader.backtest.strategy import Decision, StrategyContext, TargetRebalancer
from trader.data.accessors import get_universe
from trader.data.store import connect, migrate
from trader.research.data import ResearchData
from trader.research.registry import family_deflated_sharpe, record_trial, trials
from trader.schemas import (
    MarketContext,
    PortfolioSnapshot,
    Position,
    Side,
    TickerMarket,
    Universe,
)
from trader.signals.alpha_inputs import decision_at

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


def test_naive_momentum_holds_the_top_names_equally(world: World) -> None:
    _, report = world
    orders = report.runs[NAIVE].orders
    first = [o for o in orders if o.decided_on == report.start]
    assert len(first) == 15 and all(o.side is Side.BUY for o in first)
    values = [float(o.quantity * o.limit_price) for o in first]
    assert max(values) - min(values) < 100_000 * 0.002  # equal but for whole shares
    # unfinished orders are carried over; none is lost to unsettled cash
    lost = [o for o in orders if o.outcome is OrderOutcome.INSUFFICIENT_CASH]
    assert lost == []
    # a new name can only enter on the first trading day of a month
    month_of: dict[tuple[int, int], date] = {}
    for d in report.days:
        month_of.setdefault((d.year, d.month), d)
    days = sorted({o.decided_on for o in orders})
    assert set(month_of.values()) & set(days)
    assert any(d not in month_of.values() for d in days)


def _ctx(
    day: date, held: dict[str, int], cash: str, equity: str, tickers: str = "ABCDZ"
) -> StrategyContext:
    as_of = datetime.combine(day, time(17, 30), tzinfo=ZoneInfo("Australia/Sydney"))
    price = Decimal(10)
    return StrategyContext(
        as_of=as_of,
        day=day,
        data=cast(ResearchData, None),
        portfolio=PortfolioSnapshot(
            as_of=as_of,
            cash=Decimal(equity) - sum(held.values()) * price,
            equity=Decimal(equity),
            peak_equity=Decimal(equity),
            daily_pnl=Decimal(0),
            positions=tuple(
                Position(ticker=f"{t}{t}{t}", quantity=q, avg_cost=price) for t, q in held.items()
            ),
        ),
        settled_cash=Decimal(cash),
        market=MarketContext(
            as_of=as_of,
            tickers={
                f"{t}{t}{t}": TickerMarket(last_close=price, adv_20d=Decimal(10**6))
                for t in tickers
            },
        ),
        universe=cast(Universe, None),
    )


def test_rebalancer_buys_the_strongest_first_and_the_rest_when_cash_settles() -> None:
    r = TargetRebalancer(Settings(), ("x",))
    half = Decimal("0.5")
    # A and B are held; the new targets are Z (strongest) then C
    ctx = _ctx(date(2024, 1, 2), {"A": 400, "B": 400}, "2000", "10000")
    day1 = r.start(ctx, {"ZZZ": half, "CCC": half}).proposals
    assert [(p.ticker, p.side) for p in day1] == [
        ("AAA", Side.SELL),
        ("BBB", Side.SELL),
        ("ZZZ", Side.BUY),
    ]
    assert day1[2].quantity == 198  # what 2,000 buys at 10.10

    # both sells filled but unsettled, B only half; no cash yet
    ctx = _ctx(date(2024, 1, 3), {"B": 200, "Z": 198}, "0", "10000")
    day2 = r.resume(ctx).proposals
    assert [(p.ticker, p.side, p.quantity) for p in day2] == [("BBB", Side.SELL, 200)]

    # cash settled: Z is finished first, then C
    ctx = _ctx(date(2024, 1, 4), {"Z": 198}, "8020", "10000")
    day3 = r.resume(ctx).proposals
    assert [p.ticker for p in day3] == ["ZZZ", "CCC"]
    assert sum(p.quantity * p.limit_price for p in day3) <= Decimal(8020)

    # everything bought: nothing more, whatever prices do
    done = {"Z": 198 + day3[0].quantity, "C": day3[1].quantity}
    assert r.resume(_ctx(date(2024, 1, 5), done, "100", "10000")).proposals == ()
    assert r.resume(_ctx(date(2024, 1, 8), done, "100", "90000")).proposals == ()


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


def test_gate_backtest_buys_by_rank_and_loses_nothing_to_unsettled_cash(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #72: the signal gate's strategy trades like the naive baseline."""
    conn, report = world
    s = report.settings
    strategy = TopNStrategy(conn, "mom_12_1", 12, s)
    sent: list[list[str]] = []
    decide = strategy.decide

    def spy(ctx: StrategyContext) -> Decision:
        decision = decide(ctx)
        sent.append([p.ticker for p in decision.proposals])
        return decision

    monkeypatch.setattr(strategy, "decide", spy)
    config = BacktestConfig(strategy="gate:test", start=report.start, end=report.end)
    conn.execute("BEGIN TRANSACTION")  # the other tests count trials
    try:
        orders = run_backtest(conn, strategy, config, settings=s, code_commit=CLEAN).orders
    finally:
        conn.execute("ROLLBACK")
    assert [o for o in orders if o.outcome is OrderOutcome.INSUFFICIENT_CASH] == []
    names = [
        t
        for t in get_universe(conn, decision_at(report.start, s), size=s.universe_size).tickers
        if t != "STW"
    ]
    z = signals_at(conn, names, decision_at(report.start, s), ["mom_12_1"], s).z["mom_12_1"]
    ranked = sorted(z, key=lambda t: (-z[t], t))[:12]
    assert sent[0] == ranked and ranked != sorted(ranked)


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


def test_index_and_cash_matches_the_target_volatility() -> None:
    index = [float(v) for v in np.random.default_rng(5).normal(0.0004, 0.01, 750)]
    target = [0.5 * v for v in np.random.default_rng(6).normal(0.0002, 0.01, 750)]
    share, mix = index_and_cash(index, target)
    assert 0 < share < 1
    assert np.std(mix, ddof=1) == pytest.approx(np.std(target, ddof=1))
    assert mix == pytest.approx([share * v for v in index])  # cash earns nothing


def test_index_share_is_capped_at_all_index() -> None:
    index = [0.01, -0.01, 0.02, -0.02]
    assert index_and_cash(index, [3 * v for v in index]) == (1.0, index)
    # an index that never moves cannot be scaled to any volatility
    assert index_and_cash([0.0] * 4, index) == (1.0, [0.0] * 4)
    assert index_and_cash(index, [0.0] * 4)[0] == 0.0


def test_report_compares_alpha_with_index_and_cash(world: World) -> None:
    conn, report = world
    alpha = daily_returns(report.values[PRICE_ALPHA])
    index = daily_returns(report.values[INDEX])
    mix = daily_returns(report.values[INDEX_AND_CASH])
    share = report.index_share
    assert share == pytest.approx(min(1.0, np.std(alpha) / np.std(index)))
    assert mix == pytest.approx([share * v for v in index])
    (c,) = [c for c in report.comparisons if c.reference == INDEX_AND_CASH]
    assert c.strategy == PRICE_ALPHA and c.active_return_ci is not None
    assert c.active_return == pytest.approx(float(np.mean(np.subtract(alpha, mix))) * 252)
    # a yardstick, not an attempt: no trial, no run
    assert INDEX_AND_CASH not in report.runs
    assert all(t.config["strategy"] != INDEX_AND_CASH for t in trials(conn))
    assert summary(report)["index_share"] == share


def test_report_states_the_index_share_and_when_it_is_capped(world: World) -> None:
    _, report = world
    text = render_markdown(replace(report, index_share=0.834))
    assert "83.4% in the index proxy" in text and "hindsight" in text
    assert "Cash earns nothing" in text and "capped" not in text
    assert "capped at 100%" in render_markdown(replace(report, index_share=1.0))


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
