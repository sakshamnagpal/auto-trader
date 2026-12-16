"""Record a manual price correction and apply it (issue #46).

    uv run trader-price-correction SUN 2025-02-17 bar --delete \\
        --reason "Zero-volume phantom bar on the capital return ex-date" --author sak
    uv run trader-price-correction SUN 2025-02-17 dividend --field amount --value 3.00 \\
        --reason "Capital return of A$3.00 missing from vendor data" --author sak

A correction is a vendor error by default, so the corrected row keeps its original
availability (owner decision on #46). Pass --not-vendor-error for new information,
which becomes known at the time it is recorded.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from pydantic import ValidationError

from trader.data.corrections import record_correction
from trader.data.ingest_prices import apply_corrections
from trader.data.store import connect, migrate
from trader.observability.logging import configure_logging
from trader.schemas import CorrectionTarget, PriceCorrection


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="trader-price-correction", description="Record and apply a price correction"
    )
    p.add_argument("ticker")
    p.add_argument("date", type=date.fromisoformat, help="bar date or ex-date, YYYY-MM-DD")
    p.add_argument("target", choices=[t.value for t in CorrectionTarget])
    p.add_argument("--field", help="open, high, low, close, volume, ratio or amount")
    p.add_argument("--value", type=Decimal)
    p.add_argument("--delete", action="store_true", help="remove the bar or action")
    p.add_argument("--reason", required=True)
    p.add_argument("--author", required=True)
    p.add_argument("--not-vendor-error", action="store_true")
    p.add_argument("--db", type=Path, help="database path (default DUCKDB_PATH)")
    args = p.parse_args(argv)
    configure_logging()
    now = datetime.now(UTC)
    try:
        correction = PriceCorrection(
            correction_id=str(uuid.uuid4()),
            ticker=args.ticker.upper(),
            date=args.date,
            target=CorrectionTarget(args.target),
            field=args.field,
            value=args.value,
            is_delete=args.delete,
            reason=args.reason,
            vendor_error=not args.not_vendor_error,
            author=args.author,
            recorded_at=now,
        )
    except ValidationError as exc:
        print(f"Invalid correction: {exc}", file=sys.stderr)
        return 2
    conn = connect(args.db)
    try:
        migrate(conn)
        record_correction(conn, correction)
        report = apply_corrections(conn, [correction.ticker], now=now)
    finally:
        conn.close()
    if report.failures:
        for ticker, error in report.failures.items():
            print(f"FAILED {ticker}: {error}", file=sys.stderr)
        return 1
    print(f"Recorded {correction.correction_id}; adjusted: {report.adjusted_tickers}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
