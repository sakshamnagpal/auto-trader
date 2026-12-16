"""Data-quality gate (issue #11, FR-DATA-5). Each check has a passing and a failing fixture."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import duckdb
import pytest

from config.settings import Settings, get_settings
from trader.data import quality
from trader.data.quality import apply_quality_report, run_quality_gate
from trader.data.store import connect, migrate
from trader.schemas import QualityCheck, QualityReport, RunState

SYDNEY = ZoneInfo("Australia/Sydney")
INGESTED = datetime(2030, 1, 1, tzinfo=UTC)
LAST = date(2024, 3, 15)  # a Friday
AS_OF = datetime(2024, 3, 15, 20, tzinfo=SYDNEY)
TICKERS = ["AAA", "BBB", "CCC"]


def business_days(end: date, count: int) -> list[date]:
    days, d = [], end
    while len(days) < count:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    return sorted(days)


DAYS = business_days(LAST, 30)


def add_bar(
    conn: duckdb.DuckDBPyConnection, ticker: str, d: date, close: str = "10", volume: int = 1000
) -> None:
    px = Decimal(close)
    avail = datetime.combine(d, time(17), tzinfo=SYDNEY)
    conn.execute(
        "INSERT OR REPLACE INTO prices_raw VALUES (?, ?, ?, ?, ?, ?, ?, 'test', ?, ?)",
        [ticker, d, px, px, px, px, volume, avail, INGESTED],
    )


def drop_bar(conn: duckdb.DuckDBPyConnection, ticker: str, d: date) -> None:
    conn.execute("DELETE FROM prices_raw WHERE ticker = ? AND date = ?", [ticker, d])


@pytest.fixture(autouse=True)
def _fresh_settings() -> Iterator[None]:
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    """A clean market: three tickers, 30 business days, small daily moves."""
    c = connect(Path(":memory:"))
    migrate(c)
    for i, d in enumerate(DAYS):
        for j, t in enumerate(TICKERS):
            add_bar(c, t, d, close=str(10 + j + (i % 3) * Decimal("0.1")))
    yield c
    c.close()


def check(report: QualityReport, name: str) -> QualityCheck:
    return next(c for c in report.checks if c.name == name)


def gate(conn: duckdb.DuckDBPyConnection, **overrides: Any) -> QualityReport:
    return run_quality_gate(conn, TICKERS, AS_OF, settings=Settings(**overrides))


# ---------------------------------------------------------------- whole report


def test_clean_data_passes_every_check(conn: duckdb.DuckDBPyConnection) -> None:
    report = gate(conn)
    assert report.passed
    assert [c.name for c in report.checks] == [
        "market_lag",
        "missing_bars",
        "stale_prices",
        "duplicates",
        "unexplained_jumps",
    ]
    assert report.failures == ()
    assert report.as_of == AS_OF


def test_no_data_fails(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute("DELETE FROM prices_raw")
    report = gate(conn)
    assert not report.passed
    assert check(report, "market_lag").detail == "no price data known at as_of"


def test_naive_as_of_is_rejected(conn: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        run_quality_gate(conn, TICKERS, datetime(2024, 3, 15))  # noqa: DTZ001


def test_gate_ignores_data_after_as_of(conn: duckdb.DuckDBPyConnection) -> None:
    # A wild bar for the next trading day is not known yet, so it cannot fail the gate.
    add_bar(conn, "AAA", date(2024, 3, 18), close="100")
    assert gate(conn).passed


# ---------------------------------------------------------------- market_lag


def test_market_lag_passes_over_a_weekend(conn: duckdb.DuckDBPyConnection) -> None:
    monday = datetime(2024, 3, 18, 9, tzinfo=SYDNEY)
    report = run_quality_gate(conn, TICKERS, monday, settings=Settings())
    assert check(report, "market_lag").passed


def test_market_lag_fails_when_ingestion_loaded_nothing(conn: duckdb.DuckDBPyConnection) -> None:
    later = datetime(2024, 3, 21, 20, tzinfo=SYDNEY)  # Thursday, no bars since Friday
    report = run_quality_gate(conn, TICKERS, later, settings=Settings())
    c = check(report, "market_lag")
    assert not c.passed
    assert "6 day(s)" in c.detail


# ---------------------------------------------------------------- missing_bars


def test_missing_bars_within_threshold_passes(conn: duckdb.DuckDBPyConnection) -> None:
    drop_bar(conn, "AAA", DAYS[-5])
    drop_bar(conn, "AAA", DAYS[-6])  # 2 of 20 = 10%, not above 10%
    assert check(gate(conn), "missing_bars").passed


def test_missing_bars_over_threshold_fails(conn: duckdb.DuckDBPyConnection) -> None:
    for d in DAYS[-8:-5]:  # 3 of 20 = 15%
        drop_bar(conn, "BBB", d)
    c = check(gate(conn), "missing_bars")
    assert not c.passed
    assert c.tickers == ("BBB",)
    assert "3/20 bars missing" in c.detail


def test_missing_threshold_comes_from_settings(
    conn: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    for d in DAYS[-8:-5]:
        drop_bar(conn, "BBB", d)
    monkeypatch.setenv("QUALITY_MAX_MISSING_PCT", "0.2")
    assert run_quality_gate(conn, TICKERS, AS_OF).passed


def test_ticker_with_no_data_is_missing(conn: duckdb.DuckDBPyConnection) -> None:
    report = run_quality_gate(conn, [*TICKERS, "NEW"], AS_OF, settings=Settings())
    assert check(report, "missing_bars").tickers == ("NEW",)


def test_failing_ticker_allowance(conn: duckdb.DuckDBPyConnection) -> None:
    for d in DAYS[-8:-5]:
        drop_bar(conn, "BBB", d)
    c = check(gate(conn, quality_max_failing_tickers=1), "missing_bars")
    assert c.passed
    assert c.tickers == ("BBB",)  # still reported


# ---------------------------------------------------------------- stale_prices


def test_stale_lag_fails_when_a_ticker_stops_updating(conn: duckdb.DuckDBPyConnection) -> None:
    drop_bar(conn, "CCC", LAST)
    c = check(gate(conn), "stale_prices")
    assert not c.passed
    assert c.tickers == ("CCC",)
    assert "1 trading day(s) behind" in c.detail


def test_stale_lag_allowance_passes(conn: duckdb.DuckDBPyConnection) -> None:
    drop_bar(conn, "CCC", LAST)
    assert check(gate(conn, quality_max_stale_lag_days=1), "stale_prices").passed


def test_frozen_feed_fails(conn: duckdb.DuckDBPyConnection) -> None:
    for d in DAYS[-5:]:
        add_bar(conn, "AAA", d, close="10", volume=0)
    c = check(gate(conn), "stale_prices")
    assert not c.passed
    assert "zero volume for 5 bars" in c.detail


def test_short_frozen_run_or_traded_flat_price_passes(conn: duckdb.DuckDBPyConnection) -> None:
    for d in DAYS[-4:]:
        add_bar(conn, "AAA", d, close="10", volume=0)  # 4 < 5
    for d in DAYS[-10:]:
        add_bar(conn, "BBB", d, close="11", volume=500)  # flat but traded
    assert check(gate(conn), "stale_prices").passed


# ---------------------------------------------------------------- duplicates


def add_announcement(
    conn: duckdb.DuckDBPyConnection, source_id: str, ticker: str, title: str
) -> None:
    published = datetime(2024, 3, 14, 10, tzinfo=SYDNEY)
    conn.execute(
        "INSERT INTO announcements VALUES (?, ?, ?, ?, NULL, NULL, true, NULL, ?)",
        [source_id, ticker, published, title, INGESTED],
    )


def test_distinct_announcements_pass(conn: duckdb.DuckDBPyConnection) -> None:
    add_announcement(conn, "1", "AAA", "Half year results")
    add_announcement(conn, "2", "AAA", "Dividend")
    assert check(gate(conn), "duplicates").passed


def test_duplicate_announcement_fails(conn: duckdb.DuckDBPyConnection) -> None:
    add_announcement(conn, "1", "AAA", "Half year results")
    add_announcement(conn, "2", "AAA", "Half year results")
    c = check(gate(conn), "duplicates")
    assert not c.passed
    assert c.tickers == ("AAA",)


def test_duplicate_bars_fail(
    conn: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The primary key stops duplicate bars in prices_raw; the check still guards the
    # accessor output in case a future source or view produces them.
    real = quality.get_prices

    def doubled(*args: Any, **kwargs: Any) -> Any:
        bars = real(*args, **kwargs)
        return [*bars, bars[-1]]

    monkeypatch.setattr(quality, "get_prices", doubled)
    c = check(gate(conn), "duplicates")
    assert not c.passed
    assert "2 bars on" in c.detail


def test_duplicates_ignore_failing_ticker_allowance(conn: duckdb.DuckDBPyConnection) -> None:
    add_announcement(conn, "1", "AAA", "X")
    add_announcement(conn, "2", "AAA", "X")
    assert not check(gate(conn, quality_max_failing_tickers=5), "duplicates").passed


# ---------------------------------------------------------------- unexplained_jumps


def test_jump_with_no_corporate_action_fails(conn: duckdb.DuckDBPyConnection) -> None:
    add_bar(conn, "AAA", DAYS[-3], close="14")  # +40% then back
    c = check(gate(conn), "unexplained_jumps")
    assert not c.passed
    assert c.tickers == ("AAA",)
    assert "no corporate action" in c.detail


def test_drop_over_threshold_fails(conn: duckdb.DuckDBPyConnection) -> None:
    for d in DAYS[-3:]:
        add_bar(conn, "BBB", d, close="5")  # -55%
    assert check(gate(conn), "unexplained_jumps").tickers == ("BBB",)


def test_jump_at_threshold_passes(conn: duckdb.DuckDBPyConnection) -> None:
    for d in DAYS:
        add_bar(conn, "AAA", d, close="13" if d >= DAYS[-3] else "10")  # exactly +30%
    assert check(gate(conn), "unexplained_jumps").passed


def test_jump_explained_by_split_passes(conn: duckdb.DuckDBPyConnection) -> None:
    for d in DAYS[-3:]:
        add_bar(conn, "AAA", d, close="2.5")
    split_day = DAYS[-3]
    conn.execute(
        "INSERT INTO corporate_actions VALUES ('AAA', ?, 'split', 4, 'test', ?, ?)",
        [split_day, datetime.combine(split_day, time(0), tzinfo=SYDNEY), INGESTED],
    )
    assert check(gate(conn), "unexplained_jumps").passed


def test_split_not_yet_published_does_not_explain(conn: duckdb.DuckDBPyConnection) -> None:
    for d in DAYS[-3:]:
        add_bar(conn, "AAA", d, close="2.5")
    conn.execute(
        "INSERT INTO corporate_actions VALUES ('AAA', ?, 'split', 4, 'test', ?, ?)",
        [DAYS[-3], AS_OF + timedelta(days=1), INGESTED],
    )
    assert not check(gate(conn), "unexplained_jumps").passed


def test_jump_before_window_is_ignored(conn: duckdb.DuckDBPyConnection) -> None:
    add_bar(conn, "AAA", DAYS[0], close="40")  # outside the 20-day window
    assert check(gate(conn), "unexplained_jumps").passed


def test_jump_threshold_comes_from_settings(conn: duckdb.DuckDBPyConnection) -> None:
    add_bar(conn, "AAA", DAYS[-3], close="14")
    assert check(gate(conn, quality_max_jump_pct=0.5), "unexplained_jumps").passed


# ---------------------------------------------------------------- run state


def _state() -> RunState:
    return RunState(run_id="r1", as_of=AS_OF)


def test_passed_report_marks_run_ok(conn: duckdb.DuckDBPyConnection) -> None:
    state = apply_quality_report(_state(), gate(conn))
    assert state.quality_passed is True
    assert state.aborted_reason is None
    assert state.traces[-1].node == "quality_gate"
    assert state.traces[-1].event == "passed"


def test_failed_report_stops_run(conn: duckdb.DuckDBPyConnection) -> None:
    drop_bar(conn, "CCC", LAST)
    add_bar(conn, "AAA", DAYS[-3], close="14")
    state = apply_quality_report(_state(), gate(conn))
    assert state.quality_passed is False
    assert state.aborted_reason == "data quality gate failed: stale_prices, unexplained_jumps"
    trace = state.traces[-1]
    assert trace.event == "failed"
    assert "CCC" in trace.detail["stale_prices"]


# ---------------------------------------------------------------- settings


def test_quality_defaults() -> None:
    s = Settings()
    assert s.quality_lookback_days == 20
    assert s.quality_max_missing_pct == 0.10
    assert s.quality_max_jump_pct == 0.30
    assert s.quality_max_failing_tickers == 0


def test_quality_settings_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUALITY_MAX_MISSING_PCT", "1.5")
    with pytest.raises(ValueError):
        Settings()


def test_jump_not_matching_split_ratio_fails(conn: duckdb.DuckDBPyConnection) -> None:
    # A 4-for-1 split cannot explain a fall to 5 from 10 (issue #46).
    for d in DAYS[-3:]:
        add_bar(conn, "AAA", d, close="5")
    split_day = DAYS[-3]
    conn.execute(
        "INSERT INTO corporate_actions VALUES ('AAA', ?, 'split', 4, 'test', ?, ?)",
        [split_day, datetime.combine(split_day, time(0), tzinfo=SYDNEY), INGESTED],
    )
    c = check(gate(conn), "unexplained_jumps")
    assert not c.passed and "not explained by split ratio 4" in c.detail
