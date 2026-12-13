"""Delistings, sectors and dividend franking (FR-DATA-3, FR-DATA-8, FR-DATA-9).

    uv run trader-reference              # delistings and sectors from ASX
    uv run trader-reference --only delistings

Point-in-time stamps:
- A delisting is published when this system first sees it (`now`). The ASX list has
  no announcement time, so this is honest for forward collection (ADR 0004).
- A sector snapshot is effective from the snapshot date (Sydney) and recorded at
  `now`. A changed classification closes the previous row the day before.
- Franking and final returns are recorded later than the row they belong to; their
  `*_recorded_at` stamps keep them hidden from earlier `as_of` answers.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import duckdb
from pydantic import TypeAdapter, ValidationError

from trader.data.accessors import MARKET_TZ
from trader.data.sources.asx import (
    GICS_SECTOR_BY_INDUSTRY_GROUP,
    AsxReferenceSource,
    DelistingNotice,
    ListedCompany,
)
from trader.data.store import connect, migrate
from trader.observability.logging import configure_logging, get_logger
from trader.schemas.core import Ticker

log = get_logger(__name__)

_TICKER = TypeAdapter(Ticker)


def _valid_ticker(code: str) -> bool:
    try:
        _TICKER.validate_python(code)
    except ValidationError:
        return False
    return True


def _aware(now: datetime | None) -> datetime:
    now = now if now is not None else datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now


@dataclass
class ReferenceReport:
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------- delistings


def ingest_delistings(
    conn: duckdb.DuckDBPyConnection,
    notices: Sequence[DelistingNotice],
    *,
    source: str = "asx",
    now: datetime | None = None,
) -> ReferenceReport:
    """Store new delistings; re-running with the same list changes nothing.

    An existing row keeps its `published_at`; only a changed reason is updated.
    """
    now = _aware(now)
    report = ReferenceReport()
    conn.execute("BEGIN TRANSACTION")
    try:
        for n in notices:
            if not _valid_ticker(n.code):
                report.skipped[n.code] = "not a valid ticker"
                continue
            row = conn.execute(
                "SELECT reason FROM delistings WHERE ticker = ? AND delisted_on = ?",
                [n.code, n.delisted_on],
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO delistings (ticker, delisted_on, reason, source, published_at, "
                    "ingested_at) VALUES (?, ?, ?, ?, ?, ?)",
                    [n.code, n.delisted_on, n.reason, source, now, now],
                )
                report.inserted += 1
            elif row[0] != n.reason:
                conn.execute(
                    "UPDATE delistings SET reason = ? WHERE ticker = ? AND delisted_on = ?",
                    [n.reason, n.code, n.delisted_on],
                )
                report.updated += 1
            else:
                report.unchanged += 1
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    log.info("delistings_ingested", inserted=report.inserted, updated=report.updated)
    return report


def record_delisting_return(
    conn: duckdb.DuckDBPyConnection,
    ticker: str,
    delisted_on: date,
    final_return: Decimal,
    *,
    now: datetime | None = None,
) -> None:
    """Record the final return of a delisting once known (e.g. the takeover price
    against the last close). Visible to accessors from `now` on."""
    now = _aware(now)
    if final_return < -1:
        raise ValueError(f"final_return {final_return} is below -100%")
    row = conn.execute(
        "UPDATE delistings SET final_return = ?, final_return_recorded_at = ? "
        "WHERE ticker = ? AND delisted_on = ? RETURNING ticker",
        [final_return, now, ticker, delisted_on],
    ).fetchone()
    if row is None:
        raise KeyError(f"no delisting for {ticker} on {delisted_on}")


# ---------------------------------------------------------------- franking


def record_franking(
    conn: duckdb.DuckDBPyConnection,
    ticker: str,
    ex_date: date,
    franking_pct: Decimal,
    *,
    now: datetime | None = None,
) -> None:
    """Record the franking percentage (0 to 1) of a stored dividend. Visible to
    accessors from `now` on. Price re-ingestion never overwrites it."""
    now = _aware(now)
    if not Decimal(0) <= franking_pct <= Decimal(1):
        raise ValueError(f"franking_pct {franking_pct} is not between 0 and 1")
    row = conn.execute(
        "UPDATE dividends SET franking_pct = ?, franking_recorded_at = ? "
        "WHERE ticker = ? AND ex_date = ? RETURNING ticker",
        [franking_pct, now, ticker, ex_date],
    ).fetchone()
    if row is None:
        raise KeyError(f"no dividend for {ticker} with ex-date {ex_date}")


# ---------------------------------------------------------------- sectors


def ingest_sectors(
    conn: duckdb.DuckDBPyConnection,
    companies: Sequence[ListedCompany],
    *,
    source: str = "asx",
    now: datetime | None = None,
    effective_from: date | None = None,
) -> ReferenceReport:
    """Snapshot GICS sectors. A ticker whose classification is unchanged is left
    alone; a change closes the previous row on the day before `effective_from`.

    Companies whose industry group does not map to a GICS sector (ASX uses
    'Not Applic' for funds and 'Class Pend' for pending classification) are skipped.
    """
    now = _aware(now)
    snapshot = effective_from or now.astimezone(MARKET_TZ).date()
    report = ReferenceReport()
    conn.execute("BEGIN TRANSACTION")
    try:
        for c in companies:
            sector = GICS_SECTOR_BY_INDUSTRY_GROUP.get(c.industry_group)
            if sector is None:
                report.skipped[c.code] = f"unmapped industry group {c.industry_group!r}"
                continue
            if not _valid_ticker(c.code):
                report.skipped[c.code] = "not a valid ticker"
                continue
            current = conn.execute(
                "SELECT sector, industry_group, effective_from FROM sectors "
                "WHERE ticker = ? AND effective_from <= ? "
                "ORDER BY effective_from DESC LIMIT 1",
                [c.code, snapshot],
            ).fetchone()
            if current is not None and (current[0], current[1]) == (sector, c.industry_group):
                report.unchanged += 1
                continue
            if current is not None and current[2] == snapshot:
                conn.execute(
                    "UPDATE sectors SET sector = ?, industry_group = ?, source = ?, "
                    "recorded_at = ? WHERE ticker = ? AND effective_from = ?",
                    [sector, c.industry_group, source, now, c.code, snapshot],
                )
                report.updated += 1
                continue
            if current is not None:
                conn.execute(
                    "UPDATE sectors SET effective_to = ? WHERE ticker = ? AND effective_from = ?",
                    [snapshot - timedelta(days=1), c.code, current[2]],
                )
                report.updated += 1
            else:
                report.inserted += 1
            conn.execute(
                "INSERT INTO sectors (ticker, sector, effective_from, effective_to, source, "
                "recorded_at, industry_group) VALUES (?, ?, ?, NULL, ?, ?, ?)",
                [c.code, sector, snapshot, source, now, c.industry_group],
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    log.info(
        "sectors_ingested",
        inserted=report.inserted,
        updated=report.updated,
        skipped=len(report.skipped),
    )
    return report


# ---------------------------------------------------------------- command


def main(argv: Sequence[str] | None = None, source: AsxReferenceSource | None = None) -> int:
    p = argparse.ArgumentParser(prog="trader-reference", description="Ingest ASX reference data")
    p.add_argument("--only", choices=["delistings", "sectors"], help="run one feed only")
    p.add_argument("--db", type=Path, help="database path (default DUCKDB_PATH)")
    args = p.parse_args(argv)
    configure_logging()
    src = source or AsxReferenceSource()
    conn = connect(args.db)
    try:
        migrate(conn)
        if args.only in (None, "delistings"):
            ingest_delistings(conn, src.delistings(), source=src.name)
        if args.only in (None, "sectors"):
            ingest_sectors(conn, src.listed_companies(), source=src.name)
    except Exception as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
