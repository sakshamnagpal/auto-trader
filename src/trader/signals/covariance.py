"""Shrunk return covariance for portfolio construction (design 11.1; issue #19). Pure.

    estimate = covariance(prices, as_of)        # CovarianceEstimate, annualised

Steps, on adjusted closes truncated to `as_of` (Sydney date):

1. Daily returns over the last COV_WINDOW_DAYS trading days.
2. Tickers with at least COV_MIN_HISTORY_DAYS returns in that window form the full
   set. A missing return is set to the ticker's mean, so it adds nothing to the
   covariance. Their covariance is the Ledoit-Wolf (2004, "Honey, I shrunk the
   sample covariance matrix") estimate with the constant-correlation target and
   the optimal shrinkage intensity, clipped to [0, 1].
3. Other tickers with at least COV_MIN_VOL_DAYS returns (over all history up to
   `as_of`) are fallback tickers. Their volatility is the EWMA forecast (lambda and
   the [floor, cap] clip of `vol_fcst`). Their covariance with any other ticker is
   `vol_i x vol_j x rho_bar`, where `rho_bar` is the target's average correlation
   (COV_DEFAULT_CORRELATION when fewer than two tickers have full history).
4. Tickers with fewer returns are excluded.
5. Everything is annualised by 252. If the result is not positive semi-definite,
   negative eigenvalues are clipped to 0 and the estimate is marked `repaired`.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from config.settings import Settings, get_settings
from trader.schemas import CovarianceEstimate
from trader.signals.price_signals import TRADING_DAYS, daily_returns, ewma_vol

MARKET_TZ = ZoneInfo("Australia/Sydney")
Array = np.ndarray[Any, np.dtype[np.float64]]
_PSD_TOLERANCE = 1e-12


@dataclass(frozen=True)
class CovarianceParams:
    window_days: int = 252
    min_history_days: int = 126
    min_vol_days: int = 20
    default_correlation: float = 0.3
    ewma_lambda: float = 0.94
    vol_floor: float = 0.10
    vol_cap: float = 0.80

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> CovarianceParams:
        s = settings or get_settings()
        return cls(
            window_days=s.cov_window_days,
            min_history_days=s.cov_min_history_days,
            min_vol_days=s.cov_min_vol_days,
            default_correlation=s.cov_default_correlation,
            ewma_lambda=s.signal_ewma_lambda,
            vol_floor=s.signal_vol_floor,
            vol_cap=s.signal_vol_cap,
        )


@dataclass(frozen=True)
class Shrunk:
    sigma: Array  # daily covariance
    shrinkage: float
    average_correlation: float


def ledoit_wolf_constant_correlation(returns: Array) -> Shrunk:
    """Ledoit-Wolf shrinkage of the sample covariance of `returns` (T x N, no NaN)
    towards the constant-correlation matrix. Follows the authors' `covCor` code:
    the sample covariance divides by T."""
    t, n = returns.shape
    if n < 2:
        raise ValueError("need at least 2 assets")
    x = returns - returns.mean(axis=0)
    sample = x.T @ x / t
    var = np.diag(sample).copy()
    if np.any(var <= 0):
        raise ValueError("every asset needs a positive variance")
    sd = np.sqrt(var)
    corr = sample / np.outer(sd, sd)
    r_bar = float((corr.sum() - n) / (n * (n - 1)))
    prior = r_bar * np.outer(sd, sd)
    np.fill_diagonal(prior, var)

    y = x**2
    phi_mat = y.T @ y / t - 2 * (x.T @ x) * sample / t + sample**2
    phi = float(phi_mat.sum())
    term1 = (x**3).T @ x / t
    help_ = x.T @ x / t
    term2 = np.diag(help_)[:, None] * sample
    term3 = help_ * var[:, None]
    term4 = var[:, None] * sample
    theta = term1 - term2 - term3 + term4
    np.fill_diagonal(theta, 0)
    rho = float(np.trace(phi_mat) + r_bar * (np.outer(1 / sd, sd) * theta).sum())
    gamma = float(np.linalg.norm(sample - prior, "fro") ** 2)
    shrinkage = 1.0 if gamma == 0 else max(0.0, min(1.0, (phi - rho) / gamma / t))
    sigma = shrinkage * prior + (1 - shrinkage) * sample
    return Shrunk(sigma=sigma, shrinkage=shrinkage, average_correlation=r_bar)


def make_psd(matrix: Array) -> tuple[Array, bool]:
    """Clip negative eigenvalues to 0 if any are below a small tolerance; returns the
    (symmetrised) matrix and whether it was changed."""
    sym = (matrix + matrix.T) / 2
    values, vectors = np.linalg.eigh(sym)
    scale = max(float(np.abs(values).max()), 1e-300)
    if values.min() >= -_PSD_TOLERANCE * scale:
        return sym, False
    fixed = (vectors * np.clip(values, 0, None)) @ vectors.T
    return (fixed + fixed.T) / 2, True


def covariance(
    prices: Any,
    as_of: datetime,
    params: CovarianceParams | None = None,
    tickers: Sequence[str] | None = None,
) -> CovarianceEstimate:
    """Annualised covariance of the tickers in `prices` (or `tickers`) at `as_of`.

    `prices`: adjusted closes, date index (ascending), one column per ticker.
    """
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    p = params or CovarianceParams.from_settings()
    cutoff = as_of.astimezone(MARKET_TZ).date()
    prices = prices[[d <= cutoff for d in prices.index]]
    names = sorted(tickers if tickers is not None else prices.columns)
    prices = prices.reindex(columns=names)
    returns = daily_returns(prices) if len(prices) > 1 else prices.iloc[0:0]
    window = returns.iloc[-p.window_days :]
    t_obs = len(window)

    # Full history needs enough returns in the window and some variation in them.
    full = [
        n
        for n in names
        if window[n].count() >= p.min_history_days and float(window[n].std(ddof=0)) > 0
    ]
    rest = [n for n in names if n not in full]
    fallback_vol: dict[str, float] = {}
    for n in rest:
        r = returns[n].dropna().to_numpy(dtype=float)
        if len(r) >= p.min_vol_days:
            annual = ewma_vol(r, p.ewma_lambda) * math.sqrt(TRADING_DAYS)
            fallback_vol[n] = min(max(annual, p.vol_floor), p.vol_cap)
    excluded = tuple(n for n in rest if n not in fallback_vol)

    shrinkage: float | None = None
    rho_bar = p.default_correlation
    full_cov = np.zeros((0, 0))
    if len(full) >= 2:
        block = window[full].to_numpy(dtype=float)
        means = np.nanmean(block, axis=0)
        block = np.where(np.isnan(block), means, block)
        shrunk = ledoit_wolf_constant_correlation(block)
        full_cov = shrunk.sigma * TRADING_DAYS
        shrinkage, rho_bar = shrunk.shrinkage, shrunk.average_correlation
    elif len(full) == 1:
        series = window[full[0]].dropna().to_numpy(dtype=float)
        full_cov = np.array([[float(series.var()) * TRADING_DAYS]])

    order = [*full, *fallback_vol]
    n_all = len(order)
    matrix = np.zeros((n_all, n_all))
    k = len(full)
    matrix[:k, :k] = full_cov
    vols = np.concatenate([np.sqrt(np.diag(full_cov)), list(fallback_vol.values())])
    for i in range(k, n_all):
        for j in range(n_all):
            if i == j:
                matrix[i, j] = vols[i] ** 2
            else:
                matrix[i, j] = matrix[j, i] = vols[i] * vols[j] * rho_bar
    repaired = False
    if n_all:
        matrix, repaired = make_psd(matrix)

    ranks = sorted(range(n_all), key=lambda i: order[i])
    matrix = matrix[np.ix_(ranks, ranks)]
    return CovarianceEstimate(
        as_of=as_of,
        tickers=tuple(order[i] for i in ranks),
        matrix=tuple(tuple(float(v) for v in row) for row in matrix),
        vols=tuple(float(math.sqrt(max(matrix[i, i], 0.0))) for i in range(n_all)),
        shrinkage=shrinkage,
        average_correlation=max(-1.0, min(1.0, rho_bar)),
        fallback=tuple(sorted(fallback_vol)),
        excluded=excluded,
        window_days=max(t_obs, 1),
        repaired=repaired,
    )
