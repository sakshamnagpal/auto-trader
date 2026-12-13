"""Price-based signals (FR-SIG-1, design section 10.1). Pure functions, no I/O.

Inputs are adjusted close prices: a DataFrame indexed by trading date (ascending,
`datetime.date`), one column per ticker, NaN where a ticker has no bar. Positions
in the index are trading days. `t` is the last row. Callers truncate to `as_of`
first (see `trader.signals.compute.compute_quant_signals`).

Each function returns a Series indexed by ticker; NaN means "no value".
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd

from trader.signals.params import SignalParams

TRADING_DAYS = 252

Frame = Any  # pandas.DataFrame (pandas ships no type information)
Series = Any  # pandas.Series


def _empty(prices: Frame) -> Series:
    return pd.Series(np.nan, index=prices.columns, dtype=float)


def mom_12_1(prices: Frame, p: SignalParams) -> Series:
    """Cumulative return from `t - lookback` to `t - skip` trading days."""
    t = len(prices) - 1
    start, end = t - p.mom_lookback_days, t - p.mom_skip_days
    if start < 0:
        return _empty(prices)
    return prices.iloc[end] / prices.iloc[start] - 1


def rev_5d(prices: Frame, p: SignalParams) -> Series:
    """Negative of the return over the last `reversal_days` trading days."""
    t = len(prices) - 1
    start = t - p.reversal_days
    if start < 0:
        return _empty(prices)
    return -(prices.iloc[t] / prices.iloc[start] - 1)


def daily_returns(prices: Frame) -> Frame:
    """Simple daily returns; NaN across a missing bar."""
    return prices.pct_change(fill_method=None).iloc[1:]


def low_vol(prices: Frame, p: SignalParams) -> Series:
    """Negative annualised realised volatility over the last `low_vol_days` returns.
    Needs at least `min_coverage` of those returns."""
    returns = daily_returns(prices)
    if len(returns) < p.low_vol_days:
        return _empty(prices)
    window = returns.iloc[-p.low_vol_days :]
    enough = window.count() >= math.ceil(p.min_coverage * p.low_vol_days)
    vol = window.std(ddof=1) * math.sqrt(TRADING_DAYS)
    return (-vol).where(enough)


def ewma_vol(returns: np.ndarray[Any, np.dtype[np.float64]], lam: float) -> float:
    """EWMA volatility (daily) of a return sequence: var_0 = r_0^2,
    var_k = lam * var_{k-1} + (1 - lam) * r_k^2."""
    var = float(returns[0] ** 2)
    for r in returns[1:]:
        var = lam * var + (1 - lam) * float(r) ** 2
    return math.sqrt(var)


def vol_fcst(prices: Frame, p: SignalParams) -> Series:
    """EWMA volatility forecast, annualised and clipped to [vol_floor, vol_cap].
    Uses every return in the frame; needs `min_coverage * low_vol_days` returns, by
    which point the seed's weight is negligible."""
    returns = daily_returns(prices)
    need = math.ceil(p.min_coverage * p.low_vol_days)
    out = _empty(prices)
    for ticker in prices.columns:
        r = returns[ticker].dropna().to_numpy(dtype=float)
        if len(r) < need:
            continue
        annual = ewma_vol(r, p.ewma_lambda) * math.sqrt(TRADING_DAYS)
        out[ticker] = min(max(annual, p.vol_floor), p.vol_cap)
    return out


# ---------------------------------------------------------------- residual momentum


def last_weekday(year: int, month: int) -> date:
    """The last Monday-to-Friday date of a calendar month."""
    d = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def monthly_returns(prices: Frame) -> Frame:
    """Returns between month-end closes, for completed calendar months only.

    The month containing `t` (the last row) counts as complete only when `t` is
    the month's last weekday, so a month-end run uses that month as standard
    implementations do. This uses calendar knowledge, not later data. If the last
    weekday is a holiday, the month waits until the next month starts. Without an
    exchange holiday calendar this can only be late, never early.
    """
    keys = np.array([d.year * 12 + d.month - 1 for d in prices.index])
    closes = prices.groupby(keys, sort=True).last()  # last non-NaN close per month
    t = prices.index[-1]
    if t != last_weekday(t.year, t.month):
        closes = closes[closes.index != keys[-1]]
    closes.index = [(int(k) // 12, int(k) % 12 + 1) for k in closes.index]
    return closes.pct_change(fill_method=None).iloc[1:]


def _ols_residuals(
    y: np.ndarray[Any, np.dtype[np.float64]], x: np.ndarray[Any, np.dtype[np.float64]]
) -> np.ndarray[Any, np.dtype[np.float64]]:
    """Residuals of y on [1, x] by least squares."""
    design = np.column_stack([np.ones(len(y)), x])
    beta, *_ = np.linalg.lstsq(design, y, rcond=None)
    resid: np.ndarray[Any, np.dtype[np.float64]] = y - design @ beta
    return resid


def resid_mom_12_1(
    prices: Frame,
    market: Series,
    sectors: Mapping[str, str],
    p: SignalParams,
) -> Series:
    """Residual 12-1 momentum (Blitz, Huij and Martens, 2011; design 10.1).

    With L the last completed month:
    1. Over months L-(window-1)..L, sector return r_S is the equal-weighted return of
       the stock's sector peers (excluding the stock), orthogonalised against r_M.
       A sector with fewer than `min_sector_peers` peers is not used.
    2. Regress r_i = a + b_M r_M (+ b_S r_S_orth) + e; needs `resid_min_months`.
    3. Value = sum(e) / std(e) over months L-11..L-1 (the 12-1 window).
    """
    out = _empty(prices)
    monthly = monthly_returns(prices).iloc[-p.resid_window_months :]
    if len(monthly) < p.resid_min_months:
        return out
    m_market = monthly_returns(market.to_frame("m"))["m"].reindex(monthly.index)
    mom_months = monthly.index[-12:-1]
    need_mom = max(2, math.ceil(p.min_coverage * len(mom_months)))

    for ticker in monthly.columns:
        sector = sectors.get(ticker)
        peers = [
            c
            for c in monthly.columns
            if c != ticker and sector is not None and sectors.get(c) == sector
        ]
        frame = pd.DataFrame({"y": monthly[ticker], "m": m_market})
        if len(peers) >= p.min_sector_peers:
            frame["s"] = monthly[peers].mean(axis=1, skipna=True)
        frame = frame.dropna()
        if len(frame) < p.resid_min_months:
            continue
        regressors = frame[["m"]].to_numpy(dtype=float)
        if "s" in frame:
            s_orth = _ols_residuals(
                frame["s"].to_numpy(dtype=float), frame["m"].to_numpy(dtype=float)
            )
            regressors = np.column_stack([regressors, s_orth])
        resid = pd.Series(
            _ols_residuals(frame["y"].to_numpy(dtype=float), regressors), index=frame.index
        )
        e = resid[[k in set(mom_months) for k in resid.index]]
        if len(e) < need_mom:
            continue
        sd = float(e.std(ddof=1))
        if sd > 0:
            out[ticker] = float(e.sum()) / sd
    return out
