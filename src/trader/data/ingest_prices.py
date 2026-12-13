"""Price ingestion: source -> prices_raw, corporate_actions, dividends -> prices_adj.

Implements FR-DATA-1 and FR-DATA-3. Re-running any range is idempotent: a row whose
values are unchanged is left exactly as it was, and `prices_adj` is only rebuilt for
a ticker when something it depends on changed.

Point-in-time stamps:
- A new bar is available at PRICE_AVAILABLE_TIME (Sydney) on its trading date. This
  is when the market knew it, which is what backtests need for backfilled history.
- A new split or dividend is published at 00:00 Sydney on its ex-date. Free sources
  carry no announcement time; ex-dates are announced well before, so this is late
  rather than early.
- A row whose values change on a later run (a vendor correction) is restamped with
  the ingestion time, because the corrected value was not known before then.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import duckdb

from config.settings import get_settings
from trader.data.adjust import adjust
from trader.data.sources.base import (
    CashDividend,
    PriceHistory,
    PriceSource,
    SourceBar,
    Split,
)
from trader.observability.logging import get_logger

log = get_logger(__name__)

MARKET_TZ = ZoneInfo("Australia/Sydney")


@dataclass
class IngestReport:
    """What one ingestion run changed. `failures` maps ticker to error message."""

    tickers: int = 0
    bars_inserted: int = 0
    bars_updated: int = 0
    actions_inserted: int = 0
    actions_updated: int = 0
    adjusted_tickers: list[str] = field(default_factory=list)
    failures: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.failures


def _at_sydney(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=MARKET_TZ).astimezone(UTC)


def ingest_prices(
    conn: duckdb.DuckDBPyConnection,
    source: PriceSource,
    tickers: Sequence[str],
    start: date,
    end: date,
    *,
    now: datetime | None = None,
) -> IngestReport:
    """Fetch `start`..`end` for each ticker and store it. A source failure for one
    ticker is recorded in the report and does not stop the others."""
    if start > end:
        raise ValueError(f"start ({start}) is after end ({end})")
    now = now if now is not None else datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    available_time = get_settings().price_available_time
    report = IngestReport()

    for ticker in tickers:
        report.tickers += 1
        try:
            history = source.fetch(ticker, start, end)
        except Exception as exc:
            report.failures[ticker] = str(exc)
            log.error("price_fetch_failed", ticker=ticker, source=source.name, error=str(exc))
            continue
        conn.execute("BEGIN TRANSACTION")
        try:
            changed = _store_history(conn, history, start, end, now, available_time, report)
            if changed:
                _rebuild_adjusted(conn, ticker, now)
                report.adjusted_tickers.append(ticker)
            conn.execute("COMMIT")
        except Exception as exc:
            conn.execute("ROLLBACK")
            report.failures[ticker] = str(exc)
            log.error("price_store_failed", ticker=ticker, error=str(exc))
            continue
        log.info("price_ingested", ticker=ticker, bars=len(history.bars), changed=changed)
    return report


# ---------------------------------------------------------------- raw storage


def _store_history(
    conn: duckdb.DuckDBPyConnection,
    history: PriceHistory,
    start: date,
    end: date,
    now: datetime,
    available_time: time,
    report: IngestReport,
) -> bool:
    ticker = history.ticker
    changed = False
    changed |= _upsert_bars(conn, ticker, history, start, end, now, available_time, report)
    changed |= _upsert_splits(conn, ticker, history.source, history.splits, now, report)
    changed |= _upsert_dividends(conn, ticker, history.source, history.dividends, now, report)
    return changed


def _upsert_bars(
    conn: duckdb.DuckDBPyConnection,
    ticker: str,
    history: PriceHistory,
    start: date,
    end: date,
    now: datetime,
    available_time: time,
    report: IngestReport,
) -> bool:
    existing = {
        row[0]: tuple(row[1:])
        for row in conn.execute(
            "SELECT date, open, high, low, close, volume FROM prices_raw "
            "WHERE ticker = ? AND date BETWEEN ? AND ?",
            [ticker, start, end],
        ).fetchall()
    }
    inserts: list[tuple[object, ...]] = []
    updates: list[tuple[object, ...]] = []
    for bar in history.bars:
        values = (bar.open, bar.high, bar.low, bar.close, bar.volume)
        old = existing.get(bar.date)
        if old is None:
            available_at = _at_sydney(bar.date, available_time)
            inserts.append((ticker, bar.date, *values, history.source, available_at, now))
        elif old != values:
            updates.append((*values, history.source, now, now, ticker, bar.date))
    if inserts:
        conn.executemany(
            "INSERT INTO prices_raw (ticker, date, open, high, low, close, volume, source, "
            "available_at, ingested_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            inserts,
        )
    if updates:
        conn.executemany(
            "UPDATE prices_raw SET open = ?, high = ?, low = ?, close = ?, volume = ?, "
            "source = ?, available_at = ?, ingested_at = ? WHERE ticker = ? AND date = ?",
            updates,
        )
        log.warning("price_bars_corrected", ticker=ticker, count=len(updates))
    report.bars_inserted += len(inserts)
    report.bars_updated += len(updates)
    return bool(inserts or updates)


def _upsert_splits(
    conn: duckdb.DuckDBPyConnection,
    ticker: str,
    source: str,
    splits: Sequence[Split],
    now: datetime,
    report: IngestReport,
) -> bool:
    changed = False
    for split in splits:
        row = conn.execute(
            "SELECT ratio FROM corporate_actions "
            "WHERE ticker = ? AND ex_date = ? AND action_type = 'split'",
            [ticker, split.ex_date],
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO corporate_actions VALUES (?, ?, 'split', ?, ?, ?, ?)",
                [
                    ticker,
                    split.ex_date,
                    split.ratio,
                    source,
                    _at_sydney(split.ex_date, time()),
                    now,
                ],
            )
            report.actions_inserted += 1
            changed = True
        elif row[0] != split.ratio:
            conn.execute(
                "UPDATE corporate_actions SET ratio = ?, source = ?, published_at = ?, "
                "ingested_at = ? WHERE ticker = ? AND ex_date = ? AND action_type = 'split'",
                [split.ratio, source, now, now, ticker, split.ex_date],
            )
            report.actions_updated += 1
            changed = True
    return changed


def _upsert_dividends(
    conn: duckdb.DuckDBPyConnection,
    ticker: str,
    source: str,
    dividends: Sequence[CashDividend],
    now: datetime,
    report: IngestReport,
) -> bool:
    """Franking and pay dates are not touched: price sources do not carry them."""
    changed = False
    for div in dividends:
        row = conn.execute(
            "SELECT amount, currency FROM dividends WHERE ticker = ? AND ex_date = ?",
            [ticker, div.ex_date],
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO dividends (ticker, ex_date, amount, currency, source, "
                "published_at, ingested_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    ticker,
                    div.ex_date,
                    div.amount,
                    div.currency,
                    source,
                    _at_sydney(div.ex_date, time()),
                    now,
                ],
            )
            report.actions_inserted += 1
            changed = True
        elif (row[0], row[1]) != (div.amount, div.currency):
            conn.execute(
                "UPDATE dividends SET amount = ?, currency = ?, source = ?, published_at = ?, "
                "ingested_at = ? WHERE ticker = ? AND ex_date = ?",
                [div.amount, div.currency, source, now, now, ticker, div.ex_date],
            )
            report.actions_updated += 1
            changed = True
    return changed


# ---------------------------------------------------------------- adjusted prices


def _rebuild_adjusted(conn: duckdb.DuckDBPyConnection, ticker: str, now: datetime) -> None:
    """Recompute the ticker's whole adjusted series from raw prices and actions."""
    raw = conn.execute(
        "SELECT date, open, high, low, close, volume, available_at FROM prices_raw "
        "WHERE ticker = ? ORDER BY date",
        [ticker],
    ).fetchall()
    bars = [
        SourceBar(date=r[0], open=r[1], high=r[2], low=r[3], close=r[4], volume=r[5]) for r in raw
    ]
    available = {r[0]: r[6] for r in raw}
    splits = [
        Split(ex_date=r[0], ratio=r[1])
        for r in conn.execute(
            "SELECT ex_date, ratio FROM corporate_actions "
            "WHERE ticker = ? AND action_type = 'split'",
            [ticker],
        ).fetchall()
    ]
    dividends = [
        CashDividend(ex_date=r[0], amount=r[1], currency=r[2])
        for r in conn.execute(
            "SELECT ex_date, amount, currency FROM dividends WHERE ticker = ? AND amount > 0",
            [ticker],
        ).fetchall()
    ]
    adjusted = adjust(bars, splits, dividends)
    conn.execute("DELETE FROM prices_adj WHERE ticker = ?", [ticker])
    if adjusted:
        conn.executemany(
            "INSERT INTO prices_adj (ticker, date, open, high, low, close, volume, adj_factor, "
            "available_at, computed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    ticker,
                    a.date,
                    a.open,
                    a.high,
                    a.low,
                    a.close,
                    a.volume,
                    a.adj_factor,
                    available[a.date],
                    now,
                )
                for a in adjusted
            ],
        )
