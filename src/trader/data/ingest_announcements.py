"""Announcement ingestion (FR-DATA-2): source -> `announcements`, deduplicated by
source id.

    uv run trader-announcements --tickers BHP CBA
    uv run trader-announcements --universe      # current liquidity-proxy universe

Publish timestamps are stored as UTC TIMESTAMPTZ. A row that already exists is
never modified, so re-runs are idempotent. News is not ingested: ADR 0004 chose
announcements only for v1.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from trader.data.accessors import get_universe
from trader.data.backfill import read_tickers
from trader.data.sources.announcements import AnnouncementSource, MarkitAnnouncementSource
from trader.data.store import connect, migrate
from trader.observability.logging import configure_logging, get_logger

log = get_logger(__name__)


@dataclass
class AnnouncementReport:
    """What one run stored. `possible_gaps` lists tickers where every fetched item
    was new although older items were already stored: announcements between the two
    may have been missed, because the source only returns the most recent few."""

    tickers: int = 0
    fetched: int = 0
    inserted: int = 0
    duplicates: int = 0
    possible_gaps: list[str] = field(default_factory=list)
    failures: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.failures


def ingest_announcements(
    conn: duckdb.DuckDBPyConnection,
    source: AnnouncementSource,
    tickers: Sequence[str],
    *,
    now: datetime | None = None,
) -> AnnouncementReport:
    now = now if now is not None else datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    report = AnnouncementReport()
    for ticker in tickers:
        report.tickers += 1
        try:
            items = list(source.fetch(ticker))
        except Exception as exc:
            report.failures[ticker] = str(exc)
            log.error("announcements_fetch_failed", ticker=ticker, error=str(exc))
            continue
        report.fetched += len(items)
        count = conn.execute(
            "SELECT count(*) FROM announcements WHERE ticker = ?", [ticker]
        ).fetchone()
        had_rows = bool(count and count[0])
        new = 0
        seen: set[str] = set()
        for a in items:
            if a.source_id in seen:
                report.duplicates += 1
                continue
            seen.add(a.source_id)
            exists = conn.execute(
                "SELECT 1 FROM announcements WHERE source_id = ?", [a.source_id]
            ).fetchone()
            if exists:
                report.duplicates += 1
                continue
            conn.execute(
                "INSERT INTO announcements (source_id, ticker, published_at, title, url, "
                "document_type, market_sensitive, body_text, ingested_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    a.source_id,
                    a.ticker,
                    a.published_at.astimezone(UTC),
                    a.title,
                    a.url,
                    a.document_type,
                    a.market_sensitive,
                    a.body_text,
                    now,
                ],
            )
            new += 1
        report.inserted += new
        if had_rows and items and new == len(seen):
            report.possible_gaps.append(ticker)
            log.warning("announcements_possible_gap", ticker=ticker, fetched=len(items))
    log.info(
        "announcements_ingested",
        tickers=report.tickers,
        inserted=report.inserted,
        duplicates=report.duplicates,
        gaps=len(report.possible_gaps),
        failures=len(report.failures),
    )
    return report


def main(argv: Sequence[str] | None = None, source: AnnouncementSource | None = None) -> int:
    p = argparse.ArgumentParser(prog="trader-announcements", description="Ingest ASX announcements")
    p.add_argument("--tickers", nargs="*", default=[], help="ASX codes, e.g. BHP CBA")
    p.add_argument("--tickers-file", type=Path, help="file with one ASX code per line")
    p.add_argument("--universe", action="store_true", help="add the current universe")
    p.add_argument("--db", type=Path, help="database path (default DUCKDB_PATH)")
    args = p.parse_args(argv)
    configure_logging()
    conn = connect(args.db)
    try:
        migrate(conn)
        tickers = read_tickers(args.tickers, args.tickers_file)
        if args.universe:
            universe = get_universe(conn, datetime.now(UTC)).tickers
            tickers = list(dict.fromkeys([*tickers, *universe]))
        if not tickers:
            print("No tickers. Use --tickers, --tickers-file or --universe.", file=sys.stderr)
            return 2
        report = ingest_announcements(conn, source or MarkitAnnouncementSource(), tickers)
    finally:
        conn.close()
    for ticker, error in sorted(report.failures.items()):
        print(f"FAILED {ticker}: {error}", file=sys.stderr)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
