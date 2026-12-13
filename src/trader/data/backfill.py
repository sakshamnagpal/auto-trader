"""Backfill daily prices from Yahoo (ADR 0004, FR-DATA-7).

    uv run trader-backfill --tickers BHP CBA CSL
    uv run trader-backfill --tickers-file tickers.txt --years 15

Loads PRICE_HISTORY_YEARS (default 15, at least 10) up to --end (default: today in
Sydney) into DUCKDB_PATH, applying migrations first. The ticker list is the
candidate set the universe is drawn from: the universe itself is computed from
these prices (trader.data.accessors.get_universe). Exits 1 if any ticker failed.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path

from config.settings import get_settings
from trader.data.ingest_prices import MARKET_TZ, ingest_prices
from trader.data.sources.base import PriceSource
from trader.data.sources.yahoo import YahooPriceSource
from trader.data.store import connect, migrate
from trader.observability.logging import configure_logging, get_logger

log = get_logger(__name__)

MIN_YEARS = 10


def backfill_start(end: date, years: int) -> date:
    """`end` moved back by whole years (29 Feb becomes 28 Feb)."""
    try:
        return end.replace(year=end.year - years)
    except ValueError:
        return end.replace(year=end.year - years, day=28)


def read_tickers(tickers: Sequence[str], tickers_file: Path | None) -> list[str]:
    """Tickers from the command line and/or a file (one per line, # comments)."""
    names = [t.strip().upper() for t in tickers]
    if tickers_file is not None:
        for line in tickers_file.read_text().splitlines():
            entry = line.split("#", 1)[0].strip().upper()
            if entry:
                names.append(entry)
    return list(dict.fromkeys(n for n in names if n))


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="trader-backfill", description=__doc__.split("\n\n")[0])
    p.add_argument("--tickers", nargs="*", default=[], help="ASX codes, e.g. BHP CBA")
    p.add_argument("--tickers-file", type=Path, help="file with one ASX code per line")
    p.add_argument("--years", type=int, help="history length (default PRICE_HISTORY_YEARS)")
    p.add_argument("--end", type=date.fromisoformat, help="last date, YYYY-MM-DD")
    p.add_argument("--db", type=Path, help="database path (default DUCKDB_PATH)")
    return p


def main(argv: Sequence[str] | None = None, source: PriceSource | None = None) -> int:
    args = _parser().parse_args(argv)
    configure_logging()
    tickers = read_tickers(args.tickers, args.tickers_file)
    if not tickers:
        print("No tickers given. Use --tickers or --tickers-file.", file=sys.stderr)
        return 2
    years = args.years if args.years is not None else get_settings().price_history_years
    if years < MIN_YEARS:
        print(f"--years must be at least {MIN_YEARS} (FR-DATA-7).", file=sys.stderr)
        return 2
    end = args.end or datetime.now(MARKET_TZ).date()
    start = backfill_start(end, years)

    conn = connect(args.db)
    try:
        migrate(conn)
        report = ingest_prices(conn, source or YahooPriceSource(), tickers, start, end)
    finally:
        conn.close()
    log.info(
        "backfill_done",
        start=start.isoformat(),
        end=end.isoformat(),
        tickers=report.tickers,
        bars_inserted=report.bars_inserted,
        bars_updated=report.bars_updated,
        failures=len(report.failures),
    )
    for ticker, error in sorted(report.failures.items()):
        print(f"FAILED {ticker}: {error}", file=sys.stderr)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
