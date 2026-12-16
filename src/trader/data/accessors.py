"""Point-in-time accessors: the only way signals and backtests read market data.

Every accessor takes a timezone-aware `as_of` and never returns a row whose
`available_at` (prices) or `published_at` (events) is after it (FR-DATA-4).
Answers depend only on rows known at `as_of`, so rows added later, including late
corrections of old bars, cannot change a past answer.

Adjusted prices: `prices_adj` keeps one row per (ticker, date), rescaled when a later
corporate action is processed. Filtering on `available_at` hides bars that did not
exist yet, but an old bar's adjusted level can reflect a later split. Use adjusted
prices for returns (scale-free) and raw prices for levels, such as traded value.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from zoneinfo import ZoneInfo

import duckdb

from config.settings import get_settings
from trader.schemas import (
    Announcement,
    Delisting,
    Dividend,
    NewsItem,
    PriceBar,
    SectorClassification,
    SplitEvent,
    Universe,
)

MARKET_TZ = ZoneInfo("Australia/Sydney")
_QUARTER_START_MONTHS = (1, 4, 7, 10)


def _require_aware(name: str, value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")


def get_prices(
    conn: duckdb.DuckDBPyConnection,
    tickers: Sequence[str],
    start: date,
    end: date,
    as_of: datetime,
    *,
    adjusted: bool = False,
) -> list[PriceBar]:
    """Daily bars for `tickers` dated `start`..`end` (inclusive) and known at `as_of`.

    Reads `prices_adj` when `adjusted` is true, else `prices_raw`. Sorted by ticker,
    then date.
    """
    _require_aware("as_of", as_of)
    if start > end:
        raise ValueError(f"start ({start}) is after end ({end})")
    if not tickers:
        return []
    table = "prices_adj" if adjusted else "prices_raw"
    rows = conn.execute(
        f"SELECT ticker, date, open, high, low, close, volume, available_at "
        f"FROM {table} "
        "WHERE list_contains(?, ticker) AND date BETWEEN ? AND ? AND available_at <= ? "
        "ORDER BY ticker, date",
        [list(tickers), start, end, as_of],
    ).fetchall()
    return [
        PriceBar(
            ticker=r[0],
            date=r[1],
            open=r[2],
            high=r[3],
            low=r[4],
            close=r[5],
            volume=r[6],
            available_at=r[7],
        )
        for r in rows
    ]


def get_announcements(
    conn: duckdb.DuckDBPyConnection,
    tickers: Sequence[str],
    since: datetime,
    as_of: datetime,
) -> list[Announcement]:
    """Announcements for `tickers` published in [`since`, `as_of`].

    Sorted by publication time, then source id. `body_text` is untrusted text.
    """
    _require_aware("since", since)
    _require_aware("as_of", as_of)
    if not tickers:
        return []
    rows = conn.execute(
        "SELECT source_id, ticker, published_at, title, url, document_type, "
        "market_sensitive, body_text "
        "FROM announcements "
        "WHERE list_contains(?, ticker) AND published_at >= ? AND published_at <= ? "
        "ORDER BY published_at, source_id",
        [list(tickers), since, as_of],
    ).fetchall()
    return [
        Announcement(
            source_id=r[0],
            ticker=r[1],
            published_at=r[2],
            title=r[3],
            url=r[4],
            document_type=r[5],
            market_sensitive=r[6],
            body_text=r[7],
        )
        for r in rows
    ]


def rebalance_date(as_of: datetime) -> date:
    """The quarterly rebalance date in force at `as_of`: the first day of the
    calendar quarter containing `as_of` in Sydney time."""
    _require_aware("as_of", as_of)
    local = as_of.astimezone(MARKET_TZ).date()
    month = max(m for m in _QUARTER_START_MONTHS if m <= local.month)
    return date(local.year, month, 1)


def _months_before(d: date, months: int) -> date:
    """`d` (always a first of month here) moved back by `months`."""
    index = d.year * 12 + (d.month - 1) - months
    return date(index // 12, index % 12 + 1, d.day)


def get_universe(
    conn: duckdb.DuckDBPyConnection,
    as_of: datetime,
    *,
    size: int | None = None,
    lookback_months: int | None = None,
    min_observations: int | None = None,
) -> Universe:
    """The liquidity-proxy universe in force at `as_of` (FR-DATA-6, ADR 0004).

    Membership is formed at the quarterly rebalance date R (see `rebalance_date`):
    the top `size` tickers by median daily traded value (raw close x volume) over
    the bars dated in [R - `lookback_months`, R), counting only bars known at
    `as_of`. A ticker needs at least `min_observations` bars in that window, and is
    excluded if a delisting dated before R was published by `as_of`. Ties break by
    ticker. Defaults come from settings (UNIVERSE_*).
    """
    _require_aware("as_of", as_of)
    settings = get_settings()
    size = settings.universe_size if size is None else size
    lookback = settings.universe_lookback_months if lookback_months is None else lookback_months
    min_obs = settings.universe_min_observations if min_observations is None else min_observations
    for name, value in (
        ("size", size),
        ("lookback_months", lookback),
        ("min_observations", min_obs),
    ):
        if value < 1:
            raise ValueError(f"{name} must be positive, got {value}")

    effective_from = rebalance_date(as_of)
    window_start = _months_before(effective_from, lookback)
    rows = conn.execute(
        """
        WITH formation AS (
            SELECT ticker,
                   median(CAST(close AS DOUBLE) * volume) AS median_traded_value,
                   count(*) AS observations
            FROM prices_raw
            WHERE date >= ? AND date < ? AND available_at <= ?
            GROUP BY ticker
        )
        SELECT ticker
        FROM formation
        WHERE observations >= ?
          AND ticker NOT IN (
              SELECT ticker FROM delistings WHERE delisted_on < ? AND published_at <= ?
          )
        ORDER BY median_traded_value DESC, ticker
        LIMIT ?
        """,
        [window_start, effective_from, as_of, min_obs, effective_from, as_of, size],
    ).fetchall()
    return Universe(
        as_of=as_of,
        effective_from=effective_from,
        method="proxy",
        tickers=tuple(r[0] for r in rows),
    )


def get_dividends(
    conn: duckdb.DuckDBPyConnection,
    tickers: Sequence[str],
    start: date,
    end: date,
    as_of: datetime,
) -> list[Dividend]:
    """Dividends ex-dated `start`..`end` and published by `as_of`, sorted by ticker
    then ex-date. `franking_pct` is None unless it was recorded by `as_of`."""
    _require_aware("as_of", as_of)
    if start > end:
        raise ValueError(f"start ({start}) is after end ({end})")
    if not tickers:
        return []
    rows = conn.execute(
        "SELECT ticker, ex_date, pay_date, amount, currency, "
        "CASE WHEN franking_recorded_at <= ? THEN franking_pct END, published_at "
        "FROM dividends "
        "WHERE list_contains(?, ticker) AND ex_date BETWEEN ? AND ? AND published_at <= ? "
        "ORDER BY ticker, ex_date",
        [as_of, list(tickers), start, end, as_of],
    ).fetchall()
    return [
        Dividend(
            ticker=r[0],
            ex_date=r[1],
            pay_date=r[2],
            amount=r[3],
            currency=r[4],
            franking_pct=r[5],
            published_at=r[6],
        )
        for r in rows
    ]


def get_splits(
    conn: duckdb.DuckDBPyConnection,
    tickers: Sequence[str],
    start: date,
    end: date,
    as_of: datetime,
) -> list[SplitEvent]:
    """Splits and consolidations ex-dated `start`..`end` and published by `as_of`,
    sorted by ticker then ex-date."""
    _require_aware("as_of", as_of)
    if start > end:
        raise ValueError(f"start ({start}) is after end ({end})")
    if not tickers:
        return []
    rows = conn.execute(
        "SELECT ticker, ex_date, ratio, published_at FROM corporate_actions "
        "WHERE action_type = 'split' AND list_contains(?, ticker) "
        "AND ex_date BETWEEN ? AND ? AND published_at <= ? ORDER BY ticker, ex_date",
        [list(tickers), start, end, as_of],
    ).fetchall()
    return [SplitEvent(ticker=r[0], ex_date=r[1], ratio=r[2], published_at=r[3]) for r in rows]


def get_delistings(
    conn: duckdb.DuckDBPyConnection,
    as_of: datetime,
    tickers: Sequence[str] | None = None,
) -> list[Delisting]:
    """Delistings published by `as_of` (optionally for `tickers`), sorted by date then
    ticker. `final_return` is None unless it was recorded by `as_of`."""
    _require_aware("as_of", as_of)
    if tickers is not None and not tickers:
        return []
    rows = conn.execute(
        "SELECT ticker, delisted_on, reason, "
        "CASE WHEN final_return_recorded_at <= ? THEN final_return END, published_at "
        "FROM delistings "
        "WHERE published_at <= ? AND (? OR list_contains(?, ticker)) "
        "ORDER BY delisted_on, ticker",
        [as_of, as_of, tickers is None, list(tickers or [])],
    ).fetchall()
    return [
        Delisting(ticker=r[0], delisted_on=r[1], reason=r[2], final_return=r[3], published_at=r[4])
        for r in rows
    ]


def get_sectors(
    conn: duckdb.DuckDBPyConnection,
    tickers: Sequence[str],
    as_of: datetime,
    *,
    backfill: bool = False,
) -> dict[str, SectorClassification]:
    """The sector that applied to each ticker on `as_of`'s Sydney date, as known at
    `as_of`. Tickers with no classification are absent from the result.

    Among rows recorded by `as_of` and effective on or before the date, the latest
    `effective_from` wins. `effective_to` is not used: it is written when a later
    change is recorded, so it may not have been known at `as_of`.

    `backfill=True` is the single exception to no look-ahead (ADR 0008), for
    backtests and research only. When `as_of` is before the first sector snapshot
    ever recorded, a ticker with no classification gets its earliest recorded one,
    marked `backfilled=True`. From the first snapshot on, the flag has no effect.
    """
    _require_aware("as_of", as_of)
    if not tickers:
        return {}
    on = as_of.astimezone(MARKET_TZ).date()
    rows = conn.execute(
        "SELECT ticker, sector, industry_group, effective_from, source FROM sectors "
        "WHERE list_contains(?, ticker) AND effective_from <= ? AND recorded_at <= ? "
        "QUALIFY row_number() OVER (PARTITION BY ticker ORDER BY effective_from DESC) = 1",
        [list(tickers), on, as_of],
    ).fetchall()
    result = {
        r[0]: SectorClassification(
            ticker=r[0], sector=r[1], industry_group=r[2], effective_from=r[3], source=r[4]
        )
        for r in rows
    }
    if not backfill:
        return result
    first = conn.execute("SELECT min(recorded_at) FROM sectors").fetchone()
    if first is None or first[0] is None or as_of >= first[0]:
        return result
    missing = [t for t in tickers if t not in result]
    if missing:
        filled = conn.execute(
            "SELECT ticker, sector, industry_group, effective_from, source FROM sectors "
            "WHERE list_contains(?, ticker) "
            "QUALIFY row_number() OVER (PARTITION BY ticker ORDER BY effective_from, "
            "recorded_at) = 1",
            [missing],
        ).fetchall()
        for r in filled:
            result[r[0]] = SectorClassification(
                ticker=r[0],
                sector=r[1],
                industry_group=r[2],
                effective_from=r[3],
                source=r[4],
                backfilled=True,
            )
    return result


def get_news(
    conn: duckdb.DuckDBPyConnection,
    tickers: Sequence[str],
    since: datetime,
    as_of: datetime,
) -> list[NewsItem]:
    """News linked to any of `tickers`, published in [`since`, `as_of`].

    Sorted by publication time, then source id. Title and summary are untrusted text.
    """
    _require_aware("since", since)
    _require_aware("as_of", as_of)
    if not tickers:
        return []
    rows = conn.execute(
        "SELECT source_id, published_at, title, summary, url, publisher, tickers "
        "FROM news "
        "WHERE list_has_any(tickers, ?) AND published_at >= ? AND published_at <= ? "
        "ORDER BY published_at, source_id",
        [list(tickers), since, as_of],
    ).fetchall()
    return [
        NewsItem(
            source_id=r[0],
            published_at=r[1],
            title=r[2],
            summary=r[3],
            url=r[4],
            publisher=r[5],
            tickers=tuple(r[6]),
        )
        for r in rows
    ]
