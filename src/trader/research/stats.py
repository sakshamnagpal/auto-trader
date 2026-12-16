"""Research statistics (FR-EVAL-8, FR-EVAL-9; design 12.3 and 12.4). Pure functions.

- Deflated Sharpe ratio (Bailey and López de Prado, 2014), from per-period Sharpe,
  skew, kurtosis (not excess: a normal distribution has 3) and the Sharpe ratios of
  all trials in the family.
- Stationary block bootstrap (Politis and Romano, 1994) percentile intervals, which
  allow for autocorrelation and fat tails.
- Sharpe standard error and minimum detectable Sharpe (Lo, 2002).

Normal quantiles come from `statistics.NormalDist`, so there is no SciPy dependency.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence
from statistics import NormalDist

EULER_GAMMA = 0.5772156649015329
_N = NormalDist()


# ---------------------------------------------------------------- moments


def sharpe(returns: Sequence[float]) -> float:
    """Per-period Sharpe ratio: mean / sample standard deviation (no risk-free rate)."""
    n = len(returns)
    if n < 2:
        raise ValueError("need at least 2 returns")
    mean = sum(returns) / n
    var = sum((r - mean) ** 2 for r in returns) / (n - 1)
    if var == 0:
        raise ValueError("returns have zero variance")
    return mean / math.sqrt(var)


def skew_kurtosis(returns: Sequence[float]) -> tuple[float, float]:
    """Population skewness g3 = m3 / m2^1.5 and kurtosis g4 = m4 / m2^2 (normal: 0, 3)."""
    n = len(returns)
    if n < 2:
        raise ValueError("need at least 2 returns")
    mean = sum(returns) / n
    m2 = sum((r - mean) ** 2 for r in returns) / n
    if m2 == 0:
        raise ValueError("returns have zero variance")
    m3 = sum((r - mean) ** 3 for r in returns) / n
    m4 = sum((r - mean) ** 4 for r in returns) / n
    return m3 / m2**1.5, m4 / m2**2


def sample_variance(values: Sequence[float]) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    return sum((v - mean) ** 2 for v in values) / (n - 1)


# ---------------------------------------------------------------- deflated Sharpe


def expected_max_sharpe(trial_sharpe_variance: float, n_trials: int) -> float:
    """SR0: the expected maximum Sharpe of `n_trials` unskilled trials,
    sqrt(V) * ((1 - gamma) * Phi_inv(1 - 1/N) + gamma * Phi_inv(1 - 1/(N e))).
    With one trial there is nothing to deflate, so SR0 = 0."""
    if n_trials < 1:
        raise ValueError("n_trials must be at least 1")
    if trial_sharpe_variance < 0:
        raise ValueError("variance cannot be negative")
    if n_trials == 1 or trial_sharpe_variance == 0:
        return 0.0
    a = _N.inv_cdf(1 - 1 / n_trials)
    b = _N.inv_cdf(1 - 1 / (n_trials * math.e))
    return math.sqrt(trial_sharpe_variance) * ((1 - EULER_GAMMA) * a + EULER_GAMMA * b)


def deflated_sharpe(
    sr: float,
    n_obs: int,
    skew: float,
    kurtosis: float,
    trial_sharpe_variance: float,
    n_trials: int,
) -> float:
    """DSR = Phi((SR - SR0) sqrt(T - 1) / sqrt(1 - g3 SR + (g4 - 1) / 4 SR^2)).

    `sr` is per-period (not annualised) over `n_obs` periods; `kurtosis` is not excess.
    Returns the probability that the true Sharpe exceeds SR0.
    """
    if n_obs < 2:
        raise ValueError("n_obs must be at least 2")
    denom = 1 - skew * sr + (kurtosis - 1) / 4 * sr**2
    if denom <= 0:
        raise ValueError("non-positive variance term; check skew and kurtosis")
    sr0 = expected_max_sharpe(trial_sharpe_variance, n_trials)
    return _N.cdf((sr - sr0) * math.sqrt(n_obs - 1) / math.sqrt(denom))


def deflated_sharpe_from_returns(returns: Sequence[float], trial_sharpes: Sequence[float]) -> float:
    """DSR of `returns` given the per-period Sharpe ratios of every trial in its family
    (including this one)."""
    g3, g4 = skew_kurtosis(returns)
    return deflated_sharpe(
        sharpe(returns),
        len(returns),
        g3,
        g4,
        sample_variance(trial_sharpes),
        max(1, len(trial_sharpes)),
    )


# ---------------------------------------------------------------- Lo (2002)


def sharpe_standard_error(sr_annual: float, years: float) -> float:
    """Approximate standard error of an annualised Sharpe: sqrt((1 + SR^2 / 2) / T)."""
    if years <= 0:
        raise ValueError("years must be positive")
    return math.sqrt((1 + sr_annual**2 / 2) / years)


def minimum_detectable_sharpe(years: float, confidence: float = 0.95) -> float:
    """Smallest annualised Sharpe distinguishable from 0 (two-sided) over `years`,
    assuming a true Sharpe of 0: z * sqrt(1 / T)."""
    z = _N.inv_cdf(1 - (1 - confidence) / 2)
    return z * sharpe_standard_error(0.0, years)


# ---------------------------------------------------------------- stationary bootstrap


class UniformSource:
    """What the bootstrap needs from a random generator (lets tests script it)."""

    def __init__(self, rng: random.Random) -> None:
        self._rng = rng

    def uniform(self) -> float:
        return self._rng.random()

    def index(self, n: int) -> int:
        return self._rng.randrange(n)


def stationary_bootstrap_indices(n: int, mean_block: float, source: UniformSource) -> list[int]:
    """One resample of positions 0..n-1. Start at a random position; at each later
    step, with probability 1 / mean_block start a new block at a random position,
    otherwise take the next position (wrapping from n - 1 to 0)."""
    if n < 1:
        raise ValueError("n must be at least 1")
    if mean_block < 1:
        raise ValueError("mean_block must be at least 1")
    p = 1 / mean_block
    out = [source.index(n)]
    for _ in range(n - 1):
        if source.uniform() < p:
            out.append(source.index(n))
        else:
            out.append((out[-1] + 1) % n)
    return out


def percentile_interval(values: Sequence[float], confidence: float) -> tuple[float, float]:
    """Equal-tailed percentile interval with linear interpolation between order
    statistics (the same rule as numpy's default)."""
    if not values:
        raise ValueError("no values")
    xs = sorted(values)
    tail = (1 - confidence) / 2

    def q(prob: float) -> float:
        pos = prob * (len(xs) - 1)
        lo = math.floor(pos)
        hi = min(lo + 1, len(xs) - 1)
        return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)

    return q(tail), q(1 - tail)


def bootstrap_ci(
    series: Sequence[float],
    statistic: Callable[[Sequence[float]], float],
    *,
    mean_block: float,
    n_samples: int,
    confidence: float = 0.95,
    seed: int = 0,
    source: UniformSource | None = None,
) -> tuple[float, float]:
    """Stationary block bootstrap percentile interval for `statistic(series)`.
    Resamples whose statistic cannot be computed (e.g. zero variance) are skipped."""
    src = source or UniformSource(random.Random(seed))
    stats: list[float] = []
    for _ in range(n_samples):
        idx = stationary_bootstrap_indices(len(series), mean_block, src)
        try:
            stats.append(statistic([series[i] for i in idx]))
        except (ValueError, ZeroDivisionError):
            continue
    return percentile_interval(stats, confidence)


# ---------------------------------------------------------------- IC statistics


def newey_west_tstat(series: Sequence[float], lags: int) -> float | None:
    """t-statistic of the mean of `series` with a Newey-West (Bartlett kernel)
    standard error over `lags` lags, for overlapping observations (design 12.1).
    None with fewer than 2 values, or when the variance estimate is not positive."""
    n = len(series)
    if n < 2:
        return None
    if lags < 0:
        raise ValueError("lags must be non-negative")
    mean = sum(series) / n
    d = [x - mean for x in series]
    lrv = sum(v * v for v in d) / n
    for lag in range(1, min(lags, n - 1) + 1):
        gamma = sum(d[t] * d[t - lag] for t in range(lag, n)) / n
        lrv += 2 * (1 - lag / (lags + 1)) * gamma
    if lrv <= 0:
        return None
    return mean / math.sqrt(lrv / n)


def _ranks(values: Sequence[float]) -> list[float]:
    """1-based ranks, ties given their average rank."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def spearman(x: Sequence[float], y: Sequence[float]) -> float | None:
    """Spearman rank correlation (Pearson on average ranks). None if either side is
    constant or there are fewer than 2 pairs."""
    if len(x) != len(y):
        raise ValueError("x and y differ in length")
    if len(x) < 2:
        return None
    rx, ry = _ranks(x), _ranks(y)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    sxy = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    sxx = sum((a - mx) ** 2 for a in rx)
    syy = sum((b - my) ** 2 for b in ry)
    if sxx == 0 or syy == 0:
        return None
    return sxy / math.sqrt(sxx * syy)
