"""News ingestion (FR-DATA-2, ADR 0007): source -> `news`, deduplicated by item id.

    uv run trader-news --tickers BHP CBA
    uv run trader-news --universe

The same article fetched for several tickers is stored once with the union of its
ticker links: a later fetch may add tickers to an existing row, nothing else
changes. Publish timestamps are stored as UTC. A source failure is recorded in the
report and never raised: news is supplementary and must not stop a run.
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
from trader.data.sources.news import NewsSource, YahooNewsSource
from trader.data.store import connect, migrate
from trader.observability.logging import configure_logging, get_logger

log = get_logger(__name__)


@dataclass
class NewsReport:
    """`linked` counts existing rows that gained ticker links. `possible_gaps` lists
    tickers whose fetched items were all new although the ticker already had news:
    the source returns only the latest few, so items in between may be missing."""

    tickers: int = 0
    fetched: int = 0
    inserted: int = 0
    linked: int = 0
    duplicates: int = 0
    possible_gaps: list[str] = field(default_factory=list)
    failures: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.failures


def ingest_news(
    conn: duckdb.DuckDBPyConnection,
    source: NewsSource,
    tickers: Sequence[str],
    *,
    now: datetime | None = None,
) -> NewsReport:
    now = now if now is not None else datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    report = NewsReport()
    for ticker in tickers:
        report.tickers += 1
        try:
            items = list(source.fetch(ticker))
        except Exception as exc:
            report.failures[ticker] = str(exc)
            log.error("news_fetch_failed", ticker=ticker, source=source.name, error=str(exc))
            continue
        report.fetched += len(items)
        count = conn.execute(
            "SELECT count(*) FROM news WHERE list_contains(tickers, ?)", [ticker]
        ).fetchone()
        had_news = bool(count and count[0])
        new_for_ticker = 0
        seen: set[str] = set()
        for item in items:
            if item.source_id in seen:
                report.duplicates += 1
                continue
            seen.add(item.source_id)
            row = conn.execute(
                "SELECT tickers FROM news WHERE source_id = ?", [item.source_id]
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO news (source_id, published_at, title, url, publisher, tickers, "
                    "ingested_at, summary) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        item.source_id,
                        item.published_at.astimezone(UTC),
                        item.title,
                        item.url,
                        item.publisher,
                        list(item.tickers),
                        now,
                        item.summary,
                    ],
                )
                report.inserted += 1
                new_for_ticker += 1
                continue
            stored: list[str] = list(row[0])
            if ticker not in stored:
                new_for_ticker += 1
            merged = list(dict.fromkeys([*stored, *item.tickers]))
            if merged != stored:
                conn.execute(
                    "UPDATE news SET tickers = ? WHERE source_id = ?", [merged, item.source_id]
                )
                report.linked += 1
            else:
                report.duplicates += 1
        if had_news and seen and new_for_ticker == len(seen):
            report.possible_gaps.append(ticker)
            log.warning("news_possible_gap", ticker=ticker, fetched=len(items))
    log.info(
        "news_ingested",
        tickers=report.tickers,
        inserted=report.inserted,
        linked=report.linked,
        duplicates=report.duplicates,
        gaps=len(report.possible_gaps),
        failures=len(report.failures),
    )
    return report


def known_asx_codes(conn: duckdb.DuckDBPyConnection) -> set[str] | None:
    """ASX codes from the sectors snapshot (ASX listed companies), or None if empty."""
    rows = conn.execute("SELECT DISTINCT ticker FROM sectors").fetchall()
    return {r[0] for r in rows} or None


def main(argv: Sequence[str] | None = None, source: NewsSource | None = None) -> int:
    p = argparse.ArgumentParser(prog="trader-news", description="Ingest news headlines")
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
        src = source or YahooNewsSource(known=known_asx_codes(conn))
        report = ingest_news(conn, src, tickers)
    finally:
        conn.close()
    for ticker, error in sorted(report.failures.items()):
        print(f"FAILED {ticker}: {error}", file=sys.stderr)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
