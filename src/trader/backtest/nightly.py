"""Nightly baseline check on a fixed, invented dataset (issue #15).

    uv run trader-baseline-nightly [--dir backtest/nightly] [--out DIR] [--update]

Loads the committed dataset into an empty in-memory database, runs the baseline
report on it with the settings fixed below, and compares every metric with
`expected.json`. Exits 1 when one moved by more than BASELINE_DRIFT_TOLERANCE.

When a change is meant to alter results, run it with `--update` and commit the new
`expected.json`, so the review shows how the numbers moved. The metrics describe
invented prices: they say nothing about performance.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from config.settings import RiskLimits, Settings, get_settings
from trader.backtest.baseline_report import (
    BaselineReport,
    first_fit_day,
    run_baselines,
    summary,
    write_report,
)
from trader.backtest.reproduce import compare
from trader.data.ingest_prices import ingest_prices
from trader.data.reference import ingest_delistings, ingest_sectors, record_delisting_return
from trader.data.sources.asx import DelistingNotice, ListedCompany
from trader.data.sources.base import CashDividend, PriceHistory, SourceBar, Split
from trader.data.store import connect, migrate
from trader.observability.logging import configure_logging

DIRECTORY = Path("backtest/nightly")
END = date(2023, 12, 29)
NOTE = "Invented prices for the nightly check. These results say nothing about performance."

# Every setting a result depends on is either fixed here or left at its default, and
# environment variables are overridden, so only code and dependencies can move results.
_FIXED: dict[str, Any] = {
    "universe_size": 30,
    "signal_resid_window_months": 12,
    "signal_resid_min_months": 6,
    "signal_min_sector_peers": 3,
    "alpha_min_ic_obs": 6,
    "bootstrap_samples": 200,
}
# A copy, not config/limits.yaml: changing a limit must not look like drift.
_LIMITS = RiskLimits(
    max_position_pct=Decimal("0.10"),
    max_sector_pct=Decimal("0.30"),
    max_open_positions=15,
    max_orders_per_day=10,
    daily_loss_halt_pct=Decimal("0.02"),
    drawdown_halt_pct=Decimal("0.10"),
    max_price_deviation_pct=Decimal("0.03"),
    max_adv_participation_pct=Decimal("0.01"),
    long_only=True,
    restricted_tickers=[],
)


# Settings that reach a result: these prefixes, or full names
_PINNED = (
    "signal_",
    "alpha_",
    "cov_",
    "construct_",
    "backtest_",
    "cost_",
    "universe_",
    "bootstrap_",
    "research_holdout_",
    "baseline_top_n",
    "confidence_level",
    "market_proxy_ticker",
    "price_available_time",
)


def nightly_settings() -> Settings:
    defaults = {
        name: f.get_default(call_default_factory=True)
        for name, f in Settings.model_fields.items()
        if name.startswith(_PINNED)
    }
    return Settings(**{**defaults, **_FIXED})


class FileSource:
    """The dataset as a price source, so loading takes the normal ingestion path."""

    name = "nightly"

    def __init__(self, directory: Path) -> None:
        self.events: dict[str, Any] = json.loads((directory / "events.json").read_text())
        rows = duckdb.execute(
            "SELECT ticker, date, open, high, low, close, volume FROM read_parquet(?) "
            "ORDER BY ticker, date",
            [str(directory / "prices.parquet")],
        ).fetchall()
        self.bars: dict[str, list[SourceBar]] = {}
        for t, d, o, h, lo, c, v in rows:
            bar = SourceBar(date=d, open=o, high=h, low=lo, close=c, volume=v)
            self.bars.setdefault(t, []).append(bar)

    def fetch(self, ticker: str, start: date, end: date) -> PriceHistory:
        def mine(kind: str) -> list[dict[str, Any]]:
            return [e for e in self.events[kind] if e["ticker"] == ticker]

        return PriceHistory(
            ticker=ticker,
            source=self.name,
            bars=tuple(b for b in self.bars[ticker] if start <= b.date <= end),
            splits=tuple(
                Split(ex_date=e["ex_date"], ratio=Decimal(e["ratio"])) for e in mine("splits")
            ),
            dividends=tuple(
                CashDividend(ex_date=e["ex_date"], amount=Decimal(e["amount"]))
                for e in mine("dividends")
            ),
        )


def load_dataset(conn: duckdb.DuckDBPyConnection, directory: Path) -> None:
    source = FileSource(directory)
    after = datetime.combine(END, datetime.min.time(), tzinfo=UTC) + timedelta(days=30)
    tickers = sorted(source.bars)
    first = min(b[0].date for b in source.bars.values())
    loaded = ingest_prices(conn, source, tickers, first, END, now=after)
    if loaded.failures:
        raise ValueError(f"the dataset did not load: {loaded.failures}")
    for e in source.events["delistings"]:
        day = date.fromisoformat(e["delisted_on"])
        known = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
        notice = DelistingNotice(code=e["ticker"], name="Invented", delisted_on=day)
        ingest_delistings(conn, [notice], source="nightly", now=known)
        record_delisting_return(conn, e["ticker"], day, Decimal(e["final_return"]), now=known)
    companies = [
        ListedCompany(code=t, name=t, industry_group=g) for t, g in source.events["sectors"].items()
    ]
    ingest_sectors(conn, companies, source="nightly", now=after)


def run_nightly(directory: Path = DIRECTORY) -> BaselineReport:
    settings = nightly_settings()
    conn = connect(Path(":memory:"))
    try:
        migrate(conn)
        load_dataset(conn, directory)
        start = first_fit_day(conn, END, settings)
        return run_baselines(
            conn, start, END, settings=settings, limits=_LIMITS, exploratory=True, note=NOTE
        )
    finally:
        conn.close()


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="trader-baseline-nightly", description="Check the baselines for metric drift"
    )
    p.add_argument("--dir", type=Path, default=DIRECTORY, help="dataset directory")
    p.add_argument("--out", type=Path, help="also write the full report here")
    p.add_argument("--update", action="store_true", help="accept the new metrics")
    args = p.parse_args(argv)
    configure_logging()
    report = run_nightly(args.dir)
    if args.out:
        write_report(report, args.out)
    found = json.loads(json.dumps(summary(report)))
    path = args.dir / "expected.json"
    if args.update:
        path.write_text(json.dumps(found, indent=2, sort_keys=True) + "\n")
        print(f"Wrote {path}")
        return 0
    tolerance = get_settings().baseline_drift_tolerance
    compared, differences = compare(json.loads(path.read_text()), found, tolerance)
    for d in differences:
        print(f"  {d.metric}: expected {d.logged}, found {d.reproduced}")
    if differences:
        print(f"DRIFT: {len(differences)} of {compared} metrics moved by > {tolerance}")
        return 1
    print(f"No drift: {compared} metrics within {tolerance}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
