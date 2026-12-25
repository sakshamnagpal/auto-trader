"""Signal IC report and signal gate (issue #21; FR-EVAL-5, FR-SIG-8)."""

from __future__ import annotations

import json
import math
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import numpy as np
import pytest

from config.settings import Settings
from trader.backtest.ic import (
    CrossSection,
    IcPoint,
    analyse,
    half_window_ics,
    nw_lags,
    rank_ic,
    signal_turnover,
    summarise,
)
from trader.backtest.signal_report import (
    GATE_FAMILY,
    DeflatedSharpe,
    SignalReportConfig,
    collect,
    default_window,
    gate_checks,
    gate_conditions,
    main,
    passes_gate,
    render_markdown,
    run_signal_report,
    write_report,
)
from trader.data.migrations import MIGRATIONS
from trader.data.signal_gates import gate_history, latest_gate, record_gate
from trader.data.store import connect, migrate
from trader.research.data import ResearchData
from trader.research.registry import HoldoutError, trials
from trader.research.stats import newey_west_tstat, spearman
from trader.schemas import SignalGate

SYDNEY = ZoneInfo("Australia/Sydney")
NOW = datetime(2026, 12, 16, tzinfo=UTC)


# ---------------------------------------------------------------- statistics


def test_spearman_handles_ties_and_constants() -> None:
    assert spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    # ranks x: 1, 2.5, 2.5, 4; y: 1, 2, 3, 4 -> Pearson of ranks
    rx, ry = np.array([1, 2.5, 2.5, 4]), np.array([1, 2, 3, 4])
    assert spearman([1, 2, 2, 3], [1, 2, 3, 4]) == pytest.approx(np.corrcoef(rx, ry)[0, 1])
    assert spearman([1, 1, 1], [1, 2, 3]) is None
    assert spearman([1], [1]) is None


def test_newey_west_without_lags_is_the_plain_t_statistic() -> None:
    x = [0.05, -0.02, 0.03, 0.01, 0.04, -0.01]
    n = len(x)
    mean = sum(x) / n
    sd_pop = math.sqrt(sum((v - mean) ** 2 for v in x) / n)
    assert newey_west_tstat(x, 0) == pytest.approx(mean / (sd_pop / math.sqrt(n)))


def test_newey_west_hand_computed_with_one_lag() -> None:
    x = [1.0, 2.0, 3.0, 2.0]
    # mean 2; d = -1, 0, 1, 0; gamma0 = 2/4 = 0.5; gamma1 = (0 + 0 + 0)/4 = 0
    # with lag 1 weight 0.5: lrv = 0.5; se = sqrt(0.5 / 4); t = 2 / 0.35355 = 5.657
    assert newey_west_tstat(x, 1) == pytest.approx(2 / math.sqrt(0.5 / 4))
    y = [1.0, 3.0, 1.0, 3.0]
    # mean 2; d = -1, 1, -1, 1; gamma0 = 1; gamma1 = (-1 - 1 - 1)/4 = -0.75
    # lrv = 1 + 2 x 0.5 x -0.75 = 0.25; t = 2 / sqrt(0.25 / 4) = 8
    assert newey_west_tstat(y, 1) == pytest.approx(8.0)


def test_newey_west_positive_autocorrelation_lowers_t() -> None:
    rng = np.random.default_rng(1)
    noise = rng.normal(0.01, 0.05, 400)
    smooth = np.convolve(noise, np.ones(10) / 10, mode="valid").tolist()
    plain = newey_west_tstat(smooth, 0)
    robust = newey_west_tstat(smooth, 9)
    assert plain is not None and robust is not None
    assert abs(robust) < abs(plain)


# ---------------------------------------------------------------- IC maths


def test_nw_lags() -> None:
    assert (nw_lags(1, 1), nw_lags(5, 1), nw_lags(21, 1)) == (0, 4, 20)
    assert (nw_lags(21, 5), nw_lags(21, 21), nw_lags(5, 21)) == (4, 0, 0)


def test_rank_ic_needs_minimum_names() -> None:
    sig = {"A": 1.0, "B": 2.0, "C": 3.0}
    fwd = {"A": 0.01, "B": 0.02, "C": 0.03, "D": 0.5}
    assert rank_ic(sig, fwd, 3) == pytest.approx(1.0)
    assert rank_ic(sig, fwd, 4) is None
    assert rank_ic(sig, fwd, 2, names=["A", "B"]) == pytest.approx(1.0)


def test_summarise_and_turnover() -> None:
    assert summarise([], 0).n_dates == 0 and summarise([], 0).mean_ic is None
    st = summarise([0.1, 0.2, 0.3], 0)
    assert st.mean_ic == pytest.approx(0.2) and st.n_dates == 3
    same = [CrossSection(date(2024, 1, d), {"s": {"A": 1, "B": 2, "C": 3}}, {}) for d in (1, 2)]
    assert signal_turnover(same, "s") == pytest.approx(0.0)
    flipped = [same[0], CrossSection(date(2024, 1, 2), {"s": {"A": 3, "B": 2, "C": 1}}, {})]
    assert signal_turnover(flipped, "s") == pytest.approx(2.0)


def test_analyse_by_horizon_year_and_sector() -> None:
    tickers = [f"T{i}" for i in range(6)]
    sectors = {t: ("Banks" if i < 3 else "Mining") for i, t in enumerate(tickers)}
    sections = []
    for d in (date(2023, 12, 29), date(2024, 1, 2), date(2024, 1, 3)):
        sig = {t: float(i) for i, t in enumerate(tickers)}
        sections.append(
            CrossSection(
                day=d,
                signals={"s": sig},
                forward={
                    1: {t: 0.01 * i for i, t in enumerate(tickers)},  # perfect
                    5: {t: -0.01 * i for i, t in enumerate(tickers)},  # perfectly wrong
                },
                sectors=sectors,
            )
        )
    res = analyse(sections, "s", (1, 5), step=1, min_names=6, min_sector_names=3)
    assert res.by_horizon[1].mean_ic == pytest.approx(1.0)
    assert res.by_horizon[5].mean_ic == pytest.approx(-1.0)
    assert res.by_horizon[1].n_dates == 3
    assert set(res.by_year) == {2023, 2024}
    assert res.by_year[2024][1].n_dates == 2
    assert set(res.by_sector) == {"Banks", "Mining"}
    assert res.by_sector["Banks"][1].mean_ic == pytest.approx(1.0)
    strict = analyse(sections, "s", (1,), step=1, min_names=6, min_sector_names=4)
    assert strict.by_sector == {}
    assert res.turnover == pytest.approx(0.0)


PASSING: dict[str, float | None] = {
    "ic_tstat": 2.0,
    "net_return": 0.01,
    "alpha": 0.001,
    "mean_ic_first_half": 0.001,
    "mean_ic_second_half": 0.001,
}


def test_gate_passes_when_every_condition_holds() -> None:
    assert passes_gate(**PASSING, min_tstat=2.0)


@pytest.mark.parametrize(
    ("name", "bad"),
    [
        ("ic_tstat", 1.99),
        ("net_return", 0.0),
        ("alpha", 0.0),
        ("alpha", -0.01),
        ("mean_ic_first_half", 0.0),
        ("mean_ic_second_half", -0.001),
        *((name, value) for name in PASSING for value in (None, math.nan)),
    ],
)
def test_each_condition_fails_the_gate_on_its_own(name: str, bad: float | None) -> None:
    values = {**PASSING, name: bad}
    assert not passes_gate(**values, min_tstat=2.0)
    conditions = gate_conditions(**values, min_tstat=2.0)
    assert [k for k, ok in conditions.items() if not ok] == [name]


def _points(ics: list[float], horizon: int = 21) -> list[IcPoint]:
    first = date(2024, 1, 1)
    return [
        IcPoint(day=first + timedelta(days=i), horizon=horizon, ic=v) for i, v in enumerate(ics)
    ]


def test_half_window_ics_split_the_dates_at_the_midpoint() -> None:
    assert half_window_ics(_points([0.1, 0.3, -0.2, -0.4]), 21) == pytest.approx((0.2, -0.3))
    # odd count: the extra date goes to the second half
    assert half_window_ics(_points([0.1, 0.2, 0.6]), 21) == pytest.approx((0.1, 0.4))


def test_half_window_ics_use_date_order_and_one_horizon() -> None:
    points = _points([0.1, 0.3, -0.2, -0.4])
    mixed = [*reversed(points), *_points([9.0, 9.0], horizon=5)]
    assert half_window_ics(mixed, 21) == pytest.approx((0.2, -0.3))


def test_half_window_ics_are_missing_without_dates() -> None:
    assert half_window_ics([], 21) == (None, None)
    assert half_window_ics(_points([0.5]), 21) == (None, 0.5)


# ---------------------------------------------------------------- gate storage


@pytest.fixture
def empty() -> Iterator[duckdb.DuckDBPyConnection]:
    c = connect(Path(":memory:"))
    migrate(c)
    yield c
    c.close()


def _gate(signal: str, at: datetime, passed: bool) -> SignalGate:
    return SignalGate(
        gate_id=f"{signal}-{at.isoformat()}",
        signal=signal,
        evaluated_at=at,
        window_start=date(2015, 1, 1),
        window_end=date(2025, 11, 30),
        horizon_days=21,
        mean_ic=0.02,
        ic_tstat=2.5,
        n_dates=2500,
        backtest_net_return=0.3,
        backtest_trial_id="t",
        passed=passed,
        config_hash="h",
    )


def test_gate_results_are_stored_with_their_date(empty: duckdb.DuckDBPyConnection) -> None:
    first = datetime(2026, 1, 1, tzinfo=UTC)
    second = datetime(2026, 6, 1, tzinfo=UTC)
    record_gate(empty, _gate("mom_12_1", first, True))
    record_gate(empty, _gate("mom_12_1", second, False))
    assert latest_gate(empty, "mom_12_1", first - timedelta(days=1)) is None
    in_force = latest_gate(empty, "mom_12_1", datetime(2026, 3, 1, tzinfo=UTC))
    assert in_force is not None and in_force.passed and in_force.evaluated_at == first
    now = latest_gate(empty, "mom_12_1", NOW)
    assert now is not None and not now.passed
    assert len(gate_history(empty, "mom_12_1")) == 2
    assert latest_gate(empty, "low_vol", NOW) is None
    with pytest.raises(ValueError):
        latest_gate(empty, "mom_12_1", datetime(2026, 1, 1))  # noqa: DTZ001


def test_gate_values_round_trip(empty: duckdb.DuckDBPyConnection) -> None:
    gate = _gate("low_vol", NOW, True).model_copy(
        update={
            "alpha": 0.03,
            "alpha_tstat": 1.27,
            "mean_ic_first_half": 0.02,
            "mean_ic_second_half": 0.05,
        }
    )
    record_gate(empty, gate)
    assert gate_history(empty) == [gate]


def test_rows_from_before_the_new_conditions_still_load() -> None:
    c = connect(Path(":memory:"))
    try:
        migrate(c, MIGRATIONS[:7])
        c.execute(
            "INSERT INTO signal_gates VALUES ('old', 'low_vol', ?, '2014-12-01', "
            "'2025-11-30', 21, 0.04, 2.86, 2700, 1.82, 't', TRUE, 'h')",
            [NOW],
        )
        migrate(c)
        old = latest_gate(c, "low_vol", NOW)
    finally:
        c.close()
    assert old is not None and old.passed and old.ic_tstat == 2.86
    assert old.alpha is None and old.alpha_tstat is None
    assert old.mean_ic_first_half is None and old.mean_ic_second_half is None


# ---------------------------------------------------------------- end to end

TICKERS = [f"T{i:02d}" for i in range(10)]
S = Settings(
    universe_size=12,
    universe_min_observations=5,
    signal_ic_min_names=5,
    signal_ic_min_sector_names=3,
    signal_min_sector_peers=2,
    signal_gate_top_n=3,
    bootstrap_samples=100,
    research_holdout_start=date(2025, 12, 1),
)


def business_days(start: date, end: date) -> list[date]:
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = business_days(date(2023, 1, 2), date(2024, 6, 28))


def seed_market(conn: duckdb.DuckDBPyConnection) -> None:
    rng = np.random.default_rng(42)
    rows = []
    for j, t in enumerate(["STW", *TICKERS]):
        price = 20.0 + j
        for d in DAYS:
            o = price
            price = max(1.0, price * (1 + rng.normal(0.0003, 0.015)))
            at = datetime.combine(d, time(17), tzinfo=SYDNEY).astimezone(UTC)
            hi, lo = max(o, price) * 1.01, min(o, price) * 0.99
            vals = [round(v, 4) for v in (o, hi, lo, price)]
            rows.append((t, d, *vals, 1_000_000 + 10_000 * j, at))
    conn.executemany(
        "INSERT INTO prices_raw VALUES (?, ?, ?, ?, ?, ?, ?, 'test', ?, ?)",
        [(*r, r[-1]) for r in rows],
    )
    conn.executemany(
        "INSERT INTO prices_adj VALUES (?, ?, ?, ?, ?, ?, ?, 1.0, ?, ?)",
        [(*r, r[-1]) for r in rows],
    )
    for i, t in enumerate(TICKERS):
        conn.execute(
            "INSERT INTO sectors VALUES (?, ?, ?, NULL, 'test', ?, NULL)",
            [t, "Financials" if i < 5 else "Materials", date(2024, 1, 1), NOW],
        )


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = connect(Path(":memory:"))
    migrate(c)
    seed_market(c)
    yield c
    c.close()


def cfg(**kw: object) -> SignalReportConfig:
    base = SignalReportConfig.from_settings(date(2024, 4, 1), date(2024, 6, 28), 5, settings=S)
    return base.model_copy(update=kw)


def test_forward_returns_run_from_next_open_to_close_h_days_on(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    sections, _ = collect(conn, ResearchData(conn, settings=S), cfg(), S)
    window = [d for d in DAYS if date(2024, 4, 1) <= d <= date(2024, 6, 28)]
    assert [cs.day for cs in sections] == window[0 : len(window) - 1 : 5]
    first = sections[0]
    entry, exit_ = window[1], window[5]
    o = conn.execute(
        "SELECT open FROM prices_adj WHERE ticker = 'T03' AND date = ?", [entry]
    ).fetchone()
    c = conn.execute(
        "SELECT close FROM prices_adj WHERE ticker = 'T03' AND date = ?", [exit_]
    ).fetchone()
    assert o is not None and c is not None
    assert first.forward[5]["T03"] == pytest.approx(float(c[0] / o[0]) - 1)
    assert "STW" not in first.signals["rev_5d"]  # the market proxy is not ranked
    last = sections[-1]
    assert 21 not in last.forward  # would run past the window
    assert set(first.signals) == {"mom_12_1", "resid_mom_12_1", "low_vol", "rev_5d"}


def test_report_end_to_end(conn: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    report = run_signal_report(conn, cfg(), settings=S, now=NOW, code_commit="test")
    assert [r.signal for r in report.results] == [
        "mom_12_1",
        "resid_mom_12_1",
        "low_vol",
        "rev_5d",
    ]
    rev = next(r for r in report.results if r.signal == "rev_5d")
    assert set(rev.by_horizon) == {1, 5, 21}
    assert rev.by_horizon[1].n_dates > 0 and rev.by_horizon[1].tstat is not None
    assert rev.by_year and rev.turnover is not None
    assert set(rev.by_sector) == {"Financials", "Materials"}

    # gate stored per signal with its date
    stored = gate_history(conn)
    ranking = {r.signal for r in report.results}
    assert {g.signal for g in stored} == ranking
    assert all(g.evaluated_at == NOW and g.horizon_days == 21 for g in stored)
    for g in stored:
        assert g.passed == all(gate_checks(g, 2.0).values())
        assert g.backtest_trial_id is not None
        assert g.alpha is not None and g.alpha_tstat is not None
        points = next(r for r in report.results if r.signal == g.signal).series
        assert (g.mean_ic_first_half, g.mean_ic_second_half) == half_window_ics(points, 21)
        # the stored alpha is the one the gate backtest logged
        logged = next(
            t for t in trials(conn, GATE_FAMILY) if t.trial_id == g.backtest_trial_id
        ).metrics
        assert logged["alpha"] == pytest.approx(g.alpha)
        assert report.alpha_intervals[g.signal] is not None

    # trial registry: the IC run plus one backtest per signal, in one family
    assert len(trials(conn, "signal_ic")) == 1
    pooled = {t.config["params"]["signal"]: t for t in trials(conn, GATE_FAMILY)}
    assert set(pooled) == ranking and len(trials(conn, GATE_FAMILY)) == 4
    for name in ranking:
        assert pooled[name].n_trials == 4
        assert report.deflated_sharpes[name] == DeflatedSharpe(
            value=pooled[name].deflated_sharpe, n_trials=4
        )

    paths = write_report(report, tmp_path / "out")
    assert {p.name for p in paths} == {
        "report.md",
        "summary.json",
        "ic_series.csv",
        "ic_by_year.csv",
        "ic_by_sector.csv",
        "ic_summary.csv",
        "gates.csv",
    }
    md = (tmp_path / "out" / "report.md").read_text()
    assert any("ADR 0010" in c and "upper bounds" in c for c in report.caveats)
    assert "## Gate (FR-SIG-8)" in md and "`rev_5d`" in md and "Rank IC by sector" in md
    assert "| Signal | Condition | Value | Needed | Result |" in md
    for label in (
        "21-day rank IC, Newey-West t",
        "Net return after costs",
        "Annualised alpha after costs",
        "Mean IC, first half",
        "Mean IC, second half",
    ):
        assert md.count(label) == 4  # one row per signal
    assert md.count("95% interval") == 4
    assert "| Signal | Deflated Sharpe | Trials |" in md
    assert "—" not in md
    summary = json.loads((tmp_path / "out" / "summary.json").read_text())
    assert summary["trial_id"] == report.trial_id and len(summary["gates"]) == 4
    assert render_markdown(report) == md


def test_deflated_sharpe_ignores_signal_order_and_repeats(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    names = ("low_vol", "rev_5d", "mom_12_1")
    first = run_signal_report(conn, cfg(signals=names), settings=S, now=NOW, code_commit="a")
    again = run_signal_report(
        conn,
        cfg(signals=names[::-1]),
        settings=S,
        now=NOW + timedelta(days=1),
        code_commit="a",
    )
    assert first.deflated_sharpes == again.deflated_sharpes
    assert {d.n_trials for d in again.deflated_sharpes.values() if d} == {3}
    assert len(trials(conn, GATE_FAMILY)) == 6


def test_holdout_is_refused(conn: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(HoldoutError):
        run_signal_report(conn, cfg(end=date(2025, 12, 31)), settings=S, now=NOW)


def test_default_window(conn: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(ValueError, match="not enough history"):
        default_window(conn, S.model_copy(update={"research_holdout_start": date(2025, 1, 1)}))
    later = S.model_copy(update={"research_holdout_start": date(2027, 1, 1)})
    # first STW bar 2023-01-02, plus the 36-month residual momentum window
    assert default_window(conn, later) == (date(2026, 1, 1), date(2026, 12, 31))


def test_command_writes_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # the command would bind the logger to this test's captured output
    monkeypatch.setattr("trader.backtest.signal_report.configure_logging", lambda: None)
    db = tmp_path / "t.duckdb"
    file_conn = connect(db)
    migrate(file_conn)
    seed_market(file_conn)
    file_conn.close()
    for key, value in {
        "UNIVERSE_SIZE": "12",
        "UNIVERSE_MIN_OBSERVATIONS": "5",
        "SIGNAL_IC_MIN_NAMES": "5",
        "SIGNAL_IC_MIN_SECTOR_NAMES": "3",
        "SIGNAL_GATE_TOP_N": "3",
        "BOOTSTRAP_SAMPLES": "100",
    }.items():
        monkeypatch.setenv(key, value)
    from config.settings import get_settings

    get_settings.cache_clear()
    window = ["--start", "2024-04-01", "--end", "2024-06-28", "--step", "21"]

    def run(out: Path, commit: str, *extra: str) -> int:
        monkeypatch.setattr("trader.backtest.signal_report.current_commit", lambda: commit)
        return main(["--db", str(db), *window, "--out", str(out), *extra])

    def logged() -> int:
        c = connect(db, read_only=True)
        try:
            return len(trials(c))
        finally:
            c.close()

    clean, dirty = "a" * 40, "a" * 40 + "-dirty"
    label = "Exploratory run: not reproducible"
    try:
        # an official report needs code that a commit identifies
        for commit in (dirty, "unknown"):
            assert run(tmp_path / "refused", commit) == 2
            assert "--exploratory" in capsys.readouterr().err
        assert not (tmp_path / "refused").exists() and logged() == 0

        out = tmp_path / "official"
        assert run(out, clean) == 0
        assert logged() == 5
        md = (out / "report.md").read_text()
        assert label not in md and "trader-reproduce" in md and clean in md
        assert (out / "gates.csv").read_text().count("\n") == 5  # header + 4 signals

        # an exploratory run is allowed, logged and labelled
        out = tmp_path / "exploratory"
        assert run(out, dirty, "--exploratory") == 0
        assert logged() == 10
        md = (out / "report.md").read_text()
        assert label in md and "trader-reproduce" not in md
        assert run(tmp_path / "clean", clean, "--exploratory") == 0
        assert label in (tmp_path / "clean" / "report.md").read_text()
    finally:
        get_settings.cache_clear()
