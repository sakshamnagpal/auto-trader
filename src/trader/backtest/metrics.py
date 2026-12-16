"""Strategy metrics for backtests (FR-EVAL-7, 9, 10; design 12.3, 12.5). Pure.

- Benchmark regression: OLS of daily strategy returns on benchmark returns gives
  beta, alpha (daily intercept x 252) and its t-statistic. Tracking error and the
  information ratio use the active return (strategy minus benchmark).
- Sharpe, information ratio and alpha carry stationary block bootstrap intervals.
  The same resampled days are used for all three, and strategy and benchmark are
  resampled together. The seed makes them reproducible.
- Turnover is one-way: half of all traded notional, per year, over average equity.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

import numpy as np

from trader.backtest.result import (
    SENT_TO_MARKET,
    FillBucket,
    Interval,
    OrderOutcome,
    OrderRecord,
    RoundTrip,
)
from trader.research.stats import (
    UniformSource,
    percentile_interval,
    stationary_bootstrap_indices,
)

TRADING_DAYS = 252
_FILLED = frozenset({OrderOutcome.FILLED, OrderOutcome.PARTIALLY_FILLED})


def daily_returns(values: Sequence[float]) -> list[float]:
    return [values[i] / values[i - 1] - 1 for i in range(1, len(values))]


def max_drawdown(values: Sequence[float]) -> float:
    """Largest fall from a running peak, as a positive fraction."""
    peak = -math.inf
    worst = 0.0
    for v in values:
        peak = max(peak, v)
        worst = max(worst, 1 - v / peak)
    return worst


def annual_sharpe(returns: np.ndarray) -> float | None:
    sd = float(returns.std(ddof=1)) if len(returns) > 1 else 0.0
    if sd == 0:
        return None
    return float(returns.mean()) / sd * math.sqrt(TRADING_DAYS)


@dataclass(frozen=True)
class Regression:
    beta: float
    alpha: float  # annualised
    alpha_tstat: float | None


def regress(strategy: np.ndarray, benchmark: np.ndarray) -> Regression | None:
    """OLS of strategy on benchmark returns. None if the benchmark does not vary."""
    n = len(strategy)
    if n < 3:
        return None
    x_bar = float(benchmark.mean())
    y_bar = float(strategy.mean())
    sxx = float(((benchmark - x_bar) ** 2).sum())
    if sxx == 0:
        return None
    beta = float(((benchmark - x_bar) * (strategy - y_bar)).sum()) / sxx
    intercept = y_bar - beta * x_bar
    resid = strategy - intercept - beta * benchmark
    s2 = float((resid**2).sum()) / (n - 2)
    se = math.sqrt(s2 * (1 / n + x_bar**2 / sxx))
    tstat = intercept / se if se > 0 else None
    return Regression(beta=beta, alpha=intercept * TRADING_DAYS, alpha_tstat=tstat)


def information_ratio(strategy: np.ndarray, benchmark: np.ndarray) -> float | None:
    return annual_sharpe(strategy - benchmark)


def tracking_error(strategy: np.ndarray, benchmark: np.ndarray) -> float | None:
    if len(strategy) < 2:
        return None
    return float((strategy - benchmark).std(ddof=1)) * math.sqrt(TRADING_DAYS)


@dataclass(frozen=True)
class Intervals:
    sharpe: Interval | None
    information_ratio: Interval | None
    alpha: Interval | None


def bootstrap_intervals(
    strategy: Sequence[float],
    benchmark: Sequence[float],
    *,
    n_samples: int,
    mean_block: float,
    confidence: float,
    seed: int,
) -> Intervals:
    """Paired stationary block bootstrap intervals for Sharpe, IR and alpha."""
    n = len(strategy)
    if n < 3:
        return Intervals(None, None, None)
    y = np.asarray(strategy, dtype=float)
    x = np.asarray(benchmark, dtype=float)
    source = UniformSource(random.Random(seed))
    sharpes: list[float] = []
    irs: list[float] = []
    alphas: list[float] = []
    for _ in range(n_samples):
        idx = np.asarray(stationary_bootstrap_indices(n, mean_block, source))
        ys, xs = y[idx], x[idx]
        if (s := annual_sharpe(ys)) is not None:
            sharpes.append(s)
        if (ir := information_ratio(ys, xs)) is not None:
            irs.append(ir)
        if (reg := regress(ys, xs)) is not None:
            alphas.append(reg.alpha)

    def interval(values: list[float]) -> Interval | None:
        if not values:
            return None
        low, high = percentile_interval(values, confidence)
        return Interval(low=low, high=high)

    return Intervals(interval(sharpes), interval(irs), interval(alphas))


@dataclass(frozen=True)
class TradeStats:
    round_trips: int
    hit_rate: float | None
    win_loss_ratio: float | None


def trade_stats(trips: Sequence[RoundTrip]) -> TradeStats:
    """Hit rate and average win over average loss across closed round trips."""
    if not trips:
        return TradeStats(0, None, None)
    wins = [float(t.pnl) for t in trips if t.pnl > 0]
    losses = [float(t.pnl) for t in trips if t.pnl < 0]
    ratio = None
    if wins and losses:
        ratio = (sum(wins) / len(wins)) / abs(sum(losses) / len(losses))
    return TradeStats(len(trips), len(wins) / len(trips), ratio)


def turnover(traded_notional: Decimal, average_equity: float, years: float) -> float:
    if average_equity <= 0 or years <= 0:
        return 0.0
    return float(traded_notional) / 2 / average_equity / years


def cost_drag(total_costs: Decimal, average_equity: float, years: float) -> float:
    if average_equity <= 0 or years <= 0:
        return 0.0
    return float(total_costs) / average_equity / years


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def fill_analysis(
    orders: Sequence[OrderRecord],
) -> tuple[int, int, float | None, dict[str, FillBucket]]:
    """(sent, filled, fill rate, by bucket) over orders sent to the market. An order
    counts as filled when the fill rule was met and at least one share traded."""
    sent = [o for o in orders if o.outcome in SENT_TO_MARKET]
    by_bucket: dict[str, list[OrderRecord]] = {}
    for o in sent:
        by_bucket.setdefault(o.bucket, []).append(o)
    buckets: dict[str, FillBucket] = {}
    for name, group in sorted(by_bucket.items()):
        filled = [o for o in group if o.outcome in _FILLED]
        unfilled = [o for o in group if o.outcome not in _FILLED]
        buckets[name] = FillBucket(
            orders=len(group),
            filled=len(filled),
            fill_rate=len(filled) / len(group),
            fwd_5d_filled=_mean([o.fwd_ret_5d for o in filled if o.fwd_ret_5d is not None]),
            fwd_5d_unfilled=_mean([o.fwd_ret_5d for o in unfilled if o.fwd_ret_5d is not None]),
            fwd_21d_filled=_mean([o.fwd_ret_21d for o in filled if o.fwd_ret_21d is not None]),
            fwd_21d_unfilled=_mean([o.fwd_ret_21d for o in unfilled if o.fwd_ret_21d is not None]),
        )
    n_filled = sum(b.filled for b in buckets.values())
    rate = n_filled / len(sent) if sent else None
    return len(sent), n_filled, rate, buckets
