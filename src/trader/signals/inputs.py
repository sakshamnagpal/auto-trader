"""Load signal inputs from the store through point-in-time accessors.

This module and `alpha_inputs` are the only ones in `trader.signals` that do I/O.
The maths in `price_signals`, `standardise`, `compute`, `covariance`, `alpha` and
`rank` is pure.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import duckdb
import pandas as pd

from config.settings import Settings, get_settings
from trader.data.accessors import MARKET_TZ, get_prices, get_sectors
from trader.schemas import CovarianceEstimate, QuantSignal
from trader.signals.compute import compute_quant_signals
from trader.signals.covariance import CovarianceParams, covariance
from trader.signals.params import SignalParams


@dataclass(frozen=True)
class SignalInputs:
    prices: Any  # pandas.DataFrame of adjusted closes, date index, ticker columns
    market: Any  # pandas.Series of the market proxy's adjusted closes
    sectors: dict[str, str]
    data_version: str
    backfilled_sectors: tuple[str, ...]  # tickers whose sector came from ADR 0008 fill


def _months_back(d: date, months: int) -> date:
    index = d.year * 12 + (d.month - 1) - months
    return date(index // 12, index % 12 + 1, 1)


def history_start(as_of: datetime, p: SignalParams) -> date:
    """Earliest date needed: the residual-momentum window plus two months, or the
    longest daily lookback with room for holidays, whichever is earlier."""
    on = as_of.astimezone(MARKET_TZ).date()
    by_months = _months_back(on, p.resid_window_months + 2)
    days = max(p.mom_lookback_days, p.low_vol_days) + 1
    by_days = on - timedelta(days=int(days * 7 / 5) + 30)
    return min(by_months, by_days)


def load_signal_inputs(
    conn: duckdb.DuckDBPyConnection,
    tickers: Sequence[str],
    as_of: datetime,
    *,
    backfill_sectors: bool = False,
    settings: Settings | None = None,
) -> SignalInputs:
    """Adjusted closes for `tickers` and the market proxy, plus sectors, at `as_of`.

    `backfill_sectors` is for backtests and research only (ADR 0008).
    """
    s = settings or get_settings()
    p = SignalParams.from_settings(s)
    proxy = s.market_proxy_ticker
    start = history_start(as_of, p)
    end = as_of.astimezone(MARKET_TZ).date()
    bars = get_prices(conn, [*tickers, proxy], start, end, as_of, adjusted=True)
    frame = pd.DataFrame(
        [(b.ticker, b.date, float(b.close)) for b in bars], columns=["ticker", "date", "close"]
    )
    if frame.empty or proxy not in set(frame["ticker"]):
        raise ValueError(
            f"market proxy {proxy} has no adjusted prices by {as_of.isoformat()}; "
            "add it to the price backfill"
        )
    panel = frame.pivot(index="date", columns="ticker", values="close").sort_index()
    market = panel[proxy]
    prices = panel.reindex(columns=[t for t in tickers if t != proxy])

    version_row = conn.execute(
        "SELECT max(computed_at) FROM prices_adj WHERE list_contains(?, ticker) "
        "AND date BETWEEN ? AND ? AND available_at <= ?",
        [[*tickers, proxy], start, end, as_of],
    ).fetchone()
    computed = version_row[0] if version_row else None
    data_version = f"prices_adj@{computed.isoformat() if computed else 'none'}"

    classified = get_sectors(conn, list(tickers), as_of, backfill=backfill_sectors)
    return SignalInputs(
        prices=prices,
        market=market,
        sectors={t: c.sector for t, c in classified.items()},
        data_version=data_version,
        backfilled_sectors=tuple(sorted(t for t, c in classified.items() if c.backfilled)),
    )


def quant_signals_at(
    conn: duckdb.DuckDBPyConnection,
    tickers: Sequence[str],
    as_of: datetime,
    *,
    backfill_sectors: bool = False,
) -> list[QuantSignal]:
    """Load inputs and compute every price-based signal for `tickers` at `as_of`."""
    inputs = load_signal_inputs(conn, tickers, as_of, backfill_sectors=backfill_sectors)
    return compute_quant_signals(
        inputs.prices, inputs.market, inputs.sectors, as_of, inputs.data_version
    )


def covariance_at(
    conn: duckdb.DuckDBPyConnection,
    tickers: Sequence[str],
    as_of: datetime,
    *,
    settings: Settings | None = None,
) -> CovarianceEstimate:
    """Load adjusted closes known at `as_of` and estimate the covariance (issue #19).
    Loads the covariance window plus a margin for holidays. A ticker short of
    COV_MIN_HISTORY_DAYS in the window has little older history, so its EWMA
    volatility loses almost nothing from the cut."""
    s = settings or get_settings()
    p = CovarianceParams.from_settings(s)
    end = as_of.astimezone(MARKET_TZ).date()
    start = end - timedelta(days=int(max(p.window_days, 252) * 7 / 5) + 30)
    bars = get_prices(conn, list(tickers), start, end, as_of, adjusted=True)
    frame = pd.DataFrame(
        [(b.ticker, b.date, float(b.close)) for b in bars], columns=["ticker", "date", "close"]
    )
    if frame.empty:
        prices = pd.DataFrame(columns=list(tickers), dtype=float)
    else:
        prices = frame.pivot(index="date", columns="ticker", values="close").sort_index()
    return covariance(prices, as_of, p, tickers=list(tickers))
