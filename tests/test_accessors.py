"""Point-in-time accessors (issue #8, FR-DATA-4, FR-DATA-6)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from trader.data.accessors import (
    get_announcements,
    get_prices,
    get_splits,
    get_universe,
    rebalance_date,
)
from trader.data.store import connect, migrate

SYDNEY = ZoneInfo("Australia/Sydney")
INGESTED = datetime(2030, 1, 1, tzinfo=UTC)


def _memory_db() -> duckdb.DuckDBPyConnection:
    conn = connect(Path(":memory:"))
    migrate(conn)
    return conn


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = _memory_db()
    yield c
    c.close()


def _close_utc(d: date) -> datetime:
    """When a bar for trading date `d` becomes available: 18:00 Sydney."""
    return datetime(d.year, d.month, d.day, 18, tzinfo=SYDNEY).astimezone(UTC)


def add_bar(
    conn: duckdb.DuckDBPyConnection,
    ticker: str,
    d: date,
    close: float = 10.0,
    volume: int = 1000,
    available_at: datetime | None = None,
    table: str = "prices_raw",
) -> None:
    avail = available_at or _close_utc(d)
    px = Decimal(str(close))
    if table == "prices_raw":
        conn.execute(
            "INSERT INTO prices_raw VALUES (?, ?, ?, ?, ?, ?, ?, 'test', ?, ?)",
            [ticker, d, px, px, px, px, volume, avail, INGESTED],
        )
    else:
        conn.execute(
            "INSERT INTO prices_adj VALUES (?, ?, ?, ?, ?, ?, ?, 1.0, ?, ?)",
            [ticker, d, px, px, px, px, volume, avail, INGESTED],
        )


def add_announcement(
    conn: duckdb.DuckDBPyConnection, source_id: str, ticker: str, published_at: datetime
) -> None:
    conn.execute(
        "INSERT INTO announcements VALUES (?, ?, ?, 'title', NULL, NULL, false, 'body', ?)",
        [source_id, ticker, published_at, INGESTED],
    )


def add_delisting(
    conn: duckdb.DuckDBPyConnection, ticker: str, delisted_on: date, published_at: datetime
) -> None:
    conn.execute(
        "INSERT INTO delistings VALUES (?, ?, NULL, NULL, 'test', ?, ?, NULL)",
        [ticker, delisted_on, published_at, INGESTED],
    )


def business_days(start: date, end: date) -> list[date]:
    days, d = [], start
    while d <= end:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


AS_OF = datetime(2024, 3, 15, 9, tzinfo=UTC)


# ---------------------------------------------------------------- argument checks


def test_naive_as_of_is_rejected(conn: duckdb.DuckDBPyConnection) -> None:
    naive = datetime(2024, 3, 15)  # noqa: DTZ001
    with pytest.raises(ValueError, match="timezone-aware"):
        get_prices(conn, ["BHP"], date(2024, 1, 1), date(2024, 3, 1), naive)
    with pytest.raises(ValueError, match="timezone-aware"):
        get_announcements(conn, ["BHP"], AS_OF - timedelta(days=1), naive)
    with pytest.raises(ValueError, match="timezone-aware"):
        get_universe(conn, naive)


def test_naive_since_is_rejected(conn: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        get_announcements(conn, ["BHP"], datetime(2024, 1, 1), AS_OF)  # noqa: DTZ001


def test_start_after_end_is_rejected(conn: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(ValueError, match="start"):
        get_prices(conn, ["BHP"], date(2024, 3, 2), date(2024, 3, 1), AS_OF)


def test_empty_ticker_list_returns_nothing(conn: duckdb.DuckDBPyConnection) -> None:
    add_bar(conn, "BHP", date(2024, 3, 1))
    assert get_prices(conn, [], date(2024, 1, 1), date(2024, 3, 31), AS_OF) == []
    assert get_announcements(conn, [], AS_OF - timedelta(days=30), AS_OF) == []


# ---------------------------------------------------------------- get_prices


def test_get_prices_filters_tickers_dates_and_sorts(conn: duckdb.DuckDBPyConnection) -> None:
    for d in business_days(date(2024, 2, 26), date(2024, 3, 8)):
        add_bar(conn, "BHP", d, close=40.5)
        add_bar(conn, "CBA", d, close=110.0)
        add_bar(conn, "WES", d)
    bars = get_prices(conn, ["CBA", "BHP"], date(2024, 3, 1), date(2024, 3, 6), AS_OF)
    assert [(b.ticker, b.date) for b in bars] == [
        (t, d) for t in ("BHP", "CBA") for d in business_days(date(2024, 3, 1), date(2024, 3, 6))
    ]
    assert bars[0].close == Decimal("40.5")
    assert all(b.available_at.tzinfo is not None for b in bars)


def test_get_prices_excludes_bars_not_yet_available(conn: duckdb.DuckDBPyConnection) -> None:
    as_of = datetime(2024, 3, 15, 9, tzinfo=UTC)  # 20:00 Sydney on 15 March
    add_bar(conn, "BHP", date(2024, 3, 14))
    add_bar(conn, "BHP", date(2024, 3, 15))  # available 18:00 Sydney = 07:00 UTC
    add_bar(conn, "BHP", date(2024, 3, 18))
    # A late correction of an old bar, published after as_of.
    add_bar(conn, "BHP", date(2024, 3, 13), available_at=as_of + timedelta(seconds=1))
    bars = get_prices(conn, ["BHP"], date(2024, 3, 1), date(2024, 3, 31), as_of)
    assert [b.date for b in bars] == [date(2024, 3, 14), date(2024, 3, 15)]


def test_get_prices_includes_bar_available_exactly_at_as_of(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    add_bar(conn, "BHP", date(2024, 3, 14), available_at=AS_OF)
    assert len(get_prices(conn, ["BHP"], date(2024, 3, 1), date(2024, 3, 31), AS_OF)) == 1


def test_get_prices_adjusted_reads_prices_adj(conn: duckdb.DuckDBPyConnection) -> None:
    add_bar(conn, "BHP", date(2024, 3, 1), close=40.0)
    add_bar(conn, "BHP", date(2024, 3, 1), close=20.0, table="prices_adj")
    raw = get_prices(conn, ["BHP"], date(2024, 3, 1), date(2024, 3, 1), AS_OF)
    adj = get_prices(conn, ["BHP"], date(2024, 3, 1), date(2024, 3, 1), AS_OF, adjusted=True)
    assert raw[0].close == Decimal("40")
    assert adj[0].close == Decimal("20")


# ---------------------------------------------------------------- get_announcements


def test_get_announcements_window_and_order(conn: duckdb.DuckDBPyConnection) -> None:
    since = AS_OF - timedelta(days=2)
    add_announcement(conn, "a-old", "BHP", since - timedelta(seconds=1))
    add_announcement(conn, "a-since", "BHP", since)
    add_announcement(conn, "a-mid", "CBA", AS_OF - timedelta(hours=1))
    add_announcement(conn, "a-asof", "BHP", AS_OF)
    add_announcement(conn, "a-future", "BHP", AS_OF + timedelta(seconds=1))
    add_announcement(conn, "a-other", "WES", AS_OF - timedelta(hours=1))
    got = get_announcements(conn, ["BHP", "CBA"], since, AS_OF)
    assert [a.source_id for a in got] == ["a-since", "a-mid", "a-asof"]
    assert got[0].body_text == "body"
    assert got[0].market_sensitive is False


# ---------------------------------------------------------------- universe


def test_rebalance_date_is_start_of_sydney_quarter() -> None:
    assert rebalance_date(datetime(2024, 3, 15, tzinfo=UTC)) == date(2024, 1, 1)
    assert rebalance_date(datetime(2024, 4, 1, 0, tzinfo=SYDNEY)) == date(2024, 4, 1)
    # 31 March 14:00 UTC is already 1 April 01:00 in Sydney.
    assert rebalance_date(datetime(2024, 3, 31, 14, tzinfo=UTC)) == date(2024, 4, 1)
    assert rebalance_date(datetime(2024, 12, 31, 12, tzinfo=UTC)) == date(2024, 10, 1)


def _fill_window(
    conn: duckdb.DuckDBPyConnection, ticker: str, traded_value: float, start: date, end: date
) -> None:
    for d in business_days(start, end):
        add_bar(conn, ticker, d, close=traded_value / 1000, volume=1000)


Q4 = (date(2023, 10, 1), date(2023, 12, 31))  # formation window for the 1 Jan 2024 universe


def test_universe_ranks_by_median_traded_value(conn: duckdb.DuckDBPyConnection) -> None:
    _fill_window(conn, "AAA", 5_000, *Q4)
    _fill_window(conn, "BBB", 9_000, *Q4)
    _fill_window(conn, "CCC", 7_000, *Q4)
    u = get_universe(conn, AS_OF, size=2)
    assert u.tickers == ("BBB", "CCC")
    assert u.effective_from == date(2024, 1, 1)
    assert u.method == "proxy"
    assert u.as_of == AS_OF


def test_universe_uses_median_not_mean(conn: duckdb.DuckDBPyConnection) -> None:
    _fill_window(conn, "AAA", 5_000, *Q4)
    _fill_window(conn, "SPK", 1_000, *Q4)
    # One huge day lifts SPK's mean above AAA's but not its median.
    conn.execute(
        "UPDATE prices_raw SET volume = 100000000 WHERE ticker = 'SPK' AND date = '2023-11-01'"
    )
    assert get_universe(conn, AS_OF, size=1).tickers == ("AAA",)


def test_universe_uses_only_the_trailing_window(conn: duckdb.DuckDBPyConnection) -> None:
    _fill_window(conn, "AAA", 5_000, *Q4)
    # BBB traded heavily before the window and on/after the rebalance date only.
    _fill_window(conn, "BBB", 9_000, date(2023, 7, 1), date(2023, 9, 29))
    _fill_window(conn, "BBB", 9_000, date(2024, 1, 2), date(2024, 3, 14))
    assert get_universe(conn, AS_OF).tickers == ("AAA",)


def test_universe_is_fixed_within_a_quarter(conn: duckdb.DuckDBPyConnection) -> None:
    _fill_window(conn, "AAA", 5_000, *Q4)
    _fill_window(conn, "BBB", 9_000, date(2024, 1, 2), date(2024, 3, 28))
    early = get_universe(conn, datetime(2024, 1, 2, 9, tzinfo=UTC))
    late = get_universe(conn, datetime(2024, 3, 29, 9, tzinfo=UTC))
    assert early.tickers == late.tickers == ("AAA",)
    # Next quarter BBB enters.
    nxt = get_universe(conn, datetime(2024, 4, 2, 9, tzinfo=UTC))
    assert nxt.effective_from == date(2024, 4, 1)
    assert nxt.tickers == ("BBB",)


def test_universe_ignores_formation_bars_not_yet_available(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    _fill_window(conn, "AAA", 5_000, *Q4)
    # LATE's window bars only arrive in a backfill on 3 January.
    backfill = datetime(2024, 1, 3, 9, tzinfo=UTC)
    for d in business_days(*Q4):
        add_bar(conn, "LATE", d, close=9.0, volume=1000, available_at=backfill)
    before = get_universe(conn, datetime(2024, 1, 2, 9, tzinfo=UTC))
    after = get_universe(conn, datetime(2024, 1, 4, 9, tzinfo=UTC))
    assert before.tickers == ("AAA",)
    assert after.tickers == ("LATE", "AAA")


def test_universe_needs_minimum_observations(conn: duckdb.DuckDBPyConnection) -> None:
    _fill_window(conn, "AAA", 5_000, *Q4)
    _fill_window(conn, "NEW", 9_000, date(2023, 12, 20), date(2023, 12, 29))  # 8 bars
    assert get_universe(conn, AS_OF, min_observations=20).tickers == ("AAA",)
    assert get_universe(conn, AS_OF, min_observations=5).tickers == ("NEW", "AAA")


def test_universe_ties_break_by_ticker(conn: duckdb.DuckDBPyConnection) -> None:
    for t in ("ZZZ", "MMM", "AAA"):
        _fill_window(conn, t, 5_000, *Q4)
    assert get_universe(conn, AS_OF, size=2).tickers == ("AAA", "MMM")


def test_universe_excludes_tickers_delisted_before_rebalance(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    _fill_window(conn, "AAA", 5_000, *Q4)
    _fill_window(conn, "GON", 9_000, *Q4)
    add_delisting(conn, "GON", date(2023, 12, 29), published_at=_close_utc(date(2023, 12, 29)))
    assert get_universe(conn, AS_OF).tickers == ("AAA",)


def test_universe_ignores_delisting_not_yet_published(conn: duckdb.DuckDBPyConnection) -> None:
    _fill_window(conn, "AAA", 5_000, *Q4)
    _fill_window(conn, "GON", 9_000, *Q4)
    add_delisting(conn, "GON", date(2023, 12, 29), published_at=AS_OF + timedelta(days=1))
    assert get_universe(conn, AS_OF).tickers == ("GON", "AAA")


def test_universe_defaults_come_from_settings(
    conn: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from config.settings import get_settings

    for i in range(3):
        _fill_window(conn, f"T{i}", 1_000 * (i + 1), *Q4)
    monkeypatch.setenv("UNIVERSE_SIZE", "2")
    get_settings.cache_clear()
    try:
        assert get_universe(conn, AS_OF).tickers == ("T2", "T1")
    finally:
        get_settings.cache_clear()


def test_empty_database_gives_empty_universe(conn: duckdb.DuckDBPyConnection) -> None:
    assert get_universe(conn, AS_OF).tickers == ()


# ---------------------------------------------------------------- no look-ahead (property)

TICKERS = ["AAA", "BBB", "CCC", "DDD"]
BASE = datetime(2023, 9, 1, tzinfo=UTC)
SPAN_DAYS = 240

offsets = st.integers(min_value=0, max_value=SPAN_DAYS * 24)  # hours from BASE

bar_rows = st.lists(
    st.tuples(
        st.sampled_from(TICKERS),
        st.integers(min_value=0, max_value=SPAN_DAYS),  # trading date offset
        st.integers(min_value=0, max_value=24 * 30),  # extra availability lag, hours
        st.integers(min_value=1, max_value=10_000),  # traded value
    ),
    max_size=120,
    unique_by=lambda r: (r[0], r[1]),
)
ann_rows = st.lists(
    st.tuples(st.sampled_from(TICKERS), offsets),
    max_size=40,
)
delisting_rows = st.lists(
    st.tuples(
        st.sampled_from(TICKERS),
        st.integers(min_value=0, max_value=SPAN_DAYS),
        st.integers(min_value=0, max_value=24 * 30),
    ),
    max_size=3,
    unique_by=lambda r: r[0],
)


def _load(
    conn: duckdb.DuckDBPyConnection,
    bars: list[tuple[str, int, int, int]],
    anns: list[tuple[str, int]],
    delists: list[tuple[str, int, int]],
    cutoff: datetime | None = None,
) -> None:
    """Load generated rows; with `cutoff`, keep only rows known by then."""
    for ticker, day, lag, value in bars:
        d = (BASE + timedelta(days=day)).date()
        avail = _close_utc(d) + timedelta(hours=lag)
        if cutoff is None or avail <= cutoff:
            add_bar(conn, ticker, d, close=value / 100, volume=100, available_at=avail)
            add_bar(
                conn,
                ticker,
                d,
                close=value / 100,
                volume=100,
                available_at=avail,
                table="prices_adj",
            )
    for i, (ticker, hours) in enumerate(anns):
        published = BASE + timedelta(hours=hours)
        if cutoff is None or published <= cutoff:
            add_announcement(conn, f"a{i}", ticker, published)
    for ticker, day, lag in delists:
        d = (BASE + timedelta(days=day)).date()
        published = _close_utc(d) + timedelta(hours=lag)
        if cutoff is None or published <= cutoff:
            add_delisting(conn, ticker, d, published)


@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(bars=bar_rows, anns=ann_rows, delists=delisting_rows, as_of_hours=offsets)
def test_no_accessor_looks_ahead(
    bars: list[tuple[str, int, int, int]],
    anns: list[tuple[str, int]],
    delists: list[tuple[str, int, int]],
    as_of_hours: int,
) -> None:
    """Every accessor returns only rows known at `as_of`, and its answer is the same as
    if rows published after `as_of` did not exist at all."""
    as_of = BASE + timedelta(hours=as_of_hours)
    start, end = BASE.date(), (BASE + timedelta(days=SPAN_DAYS)).date()
    since = BASE

    full, truncated = _memory_db(), _memory_db()
    try:
        _load(full, bars, anns, delists)
        _load(truncated, bars, anns, delists, cutoff=as_of)

        for adjusted in (False, True):
            got = get_prices(full, TICKERS, start, end, as_of, adjusted=adjusted)
            assert all(b.available_at <= as_of for b in got)
            assert got == get_prices(truncated, TICKERS, start, end, as_of, adjusted=adjusted)

        anns_got = get_announcements(full, TICKERS, since, as_of)
        assert all(a.published_at <= as_of for a in anns_got)
        assert anns_got == get_announcements(truncated, TICKERS, since, as_of)

        u = get_universe(full, as_of, size=2, min_observations=1)
        assert u == get_universe(truncated, as_of, size=2, min_observations=1)
        assert u.effective_from <= as_of.astimezone(SYDNEY).date()
    finally:
        full.close()
        truncated.close()


def test_get_splits_is_point_in_time(conn: duckdb.DuckDBPyConnection) -> None:
    published = datetime(2024, 3, 4, tzinfo=SYDNEY)
    conn.execute(
        "INSERT INTO corporate_actions VALUES ('AAA', ?, 'split', 2, 'test', ?, ?)",
        [date(2024, 3, 4), published, INGESTED],
    )
    start, end = date(2024, 3, 1), date(2024, 3, 31)
    assert get_splits(conn, ["AAA"], start, end, published - timedelta(seconds=1)) == []
    (split,) = get_splits(conn, ["AAA"], start, end, published)
    assert (split.ticker, split.ex_date, split.ratio) == ("AAA", date(2024, 3, 4), Decimal(2))
    assert get_splits(conn, ["BBB"], start, end, published) == []
    with pytest.raises(ValueError):
        get_splits(conn, ["AAA"], start, end, datetime(2024, 3, 5))  # noqa: DTZ001
