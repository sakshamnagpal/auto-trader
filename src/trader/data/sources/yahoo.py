"""Yahoo Finance backfill client via `yfinance` (ADR 0004).

Unofficial and rate limited, so requests are throttled, retried with exponential
backoff and cached as Parquet under YAHOO_CACHE_DIR.

Yahoo's `Close`, `Volume` and `Dividends` are already adjusted for later splits.
This client undoes that, so the history it returns is as traded: a price on date d
is multiplied, and a volume divided, by the product of the ratios of splits with an
ex-date after d.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

import duckdb

from config.settings import get_settings
from trader.data.sources.base import CashDividend, PriceHistory, SourceBar, SourceError, Split
from trader.observability.logging import get_logger

log = get_logger(__name__)

_SIX_DP = Decimal("0.000001")


@dataclass(frozen=True)
class YahooRow:
    """One row of a Yahoo daily history response. Prices may be NaN."""

    date: date
    open: float
    high: float
    low: float
    close: float
    volume: float
    dividends: float
    splits: float


Downloader = Callable[[str, date, date], Sequence[YahooRow]]


def yahoo_symbol(ticker: str) -> str:
    """ASX ticker to Yahoo symbol: BHP -> BHP.AX."""
    return f"{ticker}.AX"


def _download_yfinance(symbol: str, start: date, end: date) -> list[YahooRow]:
    import yfinance as yf

    frame: Any = yf.Ticker(symbol).history(
        start=start.isoformat(),
        end=(end + timedelta(days=1)).isoformat(),  # Yahoo's end is exclusive
        interval="1d",
        auto_adjust=False,
        actions=True,
        raise_errors=True,
    )
    rows: list[YahooRow] = []
    for ts, rec in frame.iterrows():
        rows.append(
            YahooRow(
                date=ts.date(),
                open=float(rec["Open"]),
                high=float(rec["High"]),
                low=float(rec["Low"]),
                close=float(rec["Close"]),
                volume=float(rec["Volume"]),
                dividends=float(rec.get("Dividends", 0.0)),
                splits=float(rec.get("Stock Splits", 0.0)),
            )
        )
    return rows


def _finite_positive(*values: float) -> bool:
    return all(math.isfinite(v) and v > 0 for v in values)


def _dec(value: float) -> Decimal:
    return Decimal(repr(value))


def _q(value: Decimal) -> Decimal:
    return value.quantize(_SIX_DP, rounding=ROUND_HALF_EVEN)


def parse_rows(ticker: str, rows: Sequence[YahooRow], source: str = "yahoo") -> PriceHistory:
    """Turn Yahoo rows into an as-traded PriceHistory (see module docstring)."""
    ordered = sorted(rows, key=lambda r: r.date)
    splits = tuple(
        Split(ex_date=r.date, ratio=_dec(r.splits))
        for r in ordered
        if math.isfinite(r.splits) and r.splits > 0 and r.splits != 1
    )

    def later_splits(d: date) -> Decimal:
        factor = Decimal(1)
        for s in splits:
            if s.ex_date > d:
                factor *= s.ratio
        return factor

    bars: list[SourceBar] = []
    dividends: list[CashDividend] = []
    for r in ordered:
        k = later_splits(r.date)
        if math.isfinite(r.dividends) and r.dividends > 0:
            dividends.append(CashDividend(ex_date=r.date, amount=_q(_dec(r.dividends) * k)))
        if not _finite_positive(r.open, r.high, r.low, r.close):
            continue
        volume = r.volume if math.isfinite(r.volume) and r.volume > 0 else 0.0
        bars.append(
            SourceBar(
                date=r.date,
                open=_q(_dec(r.open) * k),
                high=_q(_dec(r.high) * k),
                low=_q(_dec(r.low) * k),
                close=_q(_dec(r.close) * k),
                volume=int((_dec(volume) / k).to_integral_value(ROUND_HALF_EVEN)),
            )
        )
    return PriceHistory(
        ticker=ticker,
        source=source,
        bars=tuple(bars),
        splits=splits,
        dividends=tuple(dividends),
    )


class YahooPriceSource:
    """PriceSource backed by Yahoo Finance, with a Parquet cache, throttle and retries."""

    def __init__(
        self,
        *,
        cache_dir: Path | None = None,
        min_interval_seconds: float | None = None,
        max_retries: int | None = None,
        backoff_seconds: float = 2.0,
        downloader: Downloader = _download_yfinance,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        settings = get_settings()
        self._cache_dir = cache_dir if cache_dir is not None else settings.yahoo_cache_dir
        self._min_interval = (
            settings.yahoo_min_interval_seconds
            if min_interval_seconds is None
            else min_interval_seconds
        )
        self._max_retries = settings.yahoo_max_retries if max_retries is None else max_retries
        self._backoff = backoff_seconds
        self._downloader = downloader
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None

    @property
    def name(self) -> str:
        return "yahoo"

    def fetch(self, ticker: str, start: date, end: date) -> PriceHistory:
        if start > end:
            raise ValueError(f"start ({start}) is after end ({end})")
        path = self._cache_path(ticker, start, end)
        rows = self._read_cache(path)
        if rows is None:
            rows = self._download(yahoo_symbol(ticker), start, end)
            if rows:
                self._write_cache(path, rows)
        if not rows:
            raise SourceError(f"yahoo: no data for {ticker} between {start} and {end}")
        return parse_rows(ticker, [r for r in rows if start <= r.date <= end], self.name)

    # ------------------------------------------------------------ network

    def _throttle(self) -> None:
        if self._last_request is not None:
            wait = self._min_interval - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def _download(self, symbol: str, start: date, end: date) -> list[YahooRow]:
        attempts = self._max_retries + 1
        for attempt in range(attempts):
            self._throttle()
            try:
                return list(self._downloader(symbol, start, end))
            except Exception as exc:  # yfinance raises a variety of error types
                if attempt == attempts - 1:
                    raise SourceError(f"yahoo: {symbol} failed after {attempts} attempts") from exc
                delay = self._backoff * 2**attempt
                log.warning(
                    "yahoo_retry", symbol=symbol, attempt=attempt + 1, delay=delay, error=str(exc)
                )
                self._sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    # ------------------------------------------------------------ cache

    def _cache_path(self, ticker: str, start: date, end: date) -> Path:
        return self._cache_dir / ticker / f"{start.isoformat()}_{end.isoformat()}.parquet"

    def _read_cache(self, path: Path) -> list[YahooRow] | None:
        if not path.exists():
            return None
        with duckdb.connect() as conn:
            records = conn.execute(
                "SELECT date, open, high, low, close, volume, dividends, splits "
                "FROM read_parquet(?) ORDER BY date",
                [str(path)],
            ).fetchall()
        return [YahooRow(*r) for r in records]

    def _write_cache(self, path: Path, rows: Sequence[YahooRow]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".parquet.tmp")
        with duckdb.connect() as conn:
            conn.execute(
                "CREATE TABLE r (date DATE, open DOUBLE, high DOUBLE, low DOUBLE, "
                "close DOUBLE, volume DOUBLE, dividends DOUBLE, splits DOUBLE)"
            )
            conn.executemany(
                "INSERT INTO r VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (r.date, r.open, r.high, r.low, r.close, r.volume, r.dividends, r.splits)
                    for r in rows
                ],
            )
            target = tmp.as_posix().replace("'", "''")
            conn.execute(f"COPY r TO '{target}' (FORMAT parquet)")
        tmp.replace(path)
