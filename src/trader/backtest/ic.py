"""Rank information coefficient analysis (FR-EVAL-5, design 12.1; issue #21). Pure.

For one signal, each sample date `t` gives a cross-section: the signal's z-scores
and the forward return from the open on `t+1` to the close on `t+h`. The rank IC
is their Spearman correlation. Over dates it is summarised as a mean with a
Newey-West t-statistic, whose lag count allows for overlapping horizons:
`ceil(h / step) - 1` when dates are `step` trading days apart (`h - 1` daily).

Also reported: the IC by calendar year and within each sector, and signal
turnover, which is one minus the mean rank correlation of the signal between
consecutive sample dates.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date

from pydantic import BaseModel, ConfigDict

from trader.research.stats import newey_west_tstat, spearman


@dataclass(frozen=True)
class CrossSection:
    """Everything known about one sample date. `forward[h]` maps ticker to the
    forward return over `h` days; a horizon is missing when it runs past the window."""

    day: date
    signals: Mapping[str, Mapping[str, float]]  # signal -> ticker -> z-score
    forward: Mapping[int, Mapping[str, float]]  # horizon -> ticker -> return
    sectors: Mapping[str, str] = field(default_factory=dict)


class IcStat(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mean_ic: float | None
    tstat: float | None
    n_dates: int


class IcPoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    day: date
    horizon: int
    ic: float


class SignalIc(BaseModel):
    """IC results for one signal. Dict keys are horizons in trading days."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    signal: str
    by_horizon: dict[int, IcStat]
    by_year: dict[int, dict[int, IcStat]]
    by_sector: dict[str, dict[int, IcStat]]
    turnover: float | None
    series: tuple[IcPoint, ...]


def nw_lags(horizon: int, step: int) -> int:
    if horizon < 1 or step < 1:
        raise ValueError("horizon and step must be positive")
    return max(0, math.ceil(horizon / step) - 1)


def rank_ic(
    signal: Mapping[str, float],
    forward: Mapping[str, float],
    min_names: int,
    names: Sequence[str] | None = None,
) -> float | None:
    """Spearman IC over tickers with both values (optionally only `names`), or None
    with fewer than `min_names` such tickers."""
    pool = names if names is not None else signal.keys()
    common = sorted(t for t in pool if t in signal and t in forward)
    if len(common) < min_names:
        return None
    return spearman([signal[t] for t in common], [forward[t] for t in common])


def summarise(values: Sequence[float], lags: int) -> IcStat:
    if not values:
        return IcStat(mean_ic=None, tstat=None, n_dates=0)
    return IcStat(
        mean_ic=sum(values) / len(values),
        tstat=newey_west_tstat(values, lags),
        n_dates=len(values),
    )


def half_window_ics(points: Sequence[IcPoint], horizon: int) -> tuple[float | None, float | None]:
    """Mean IC at `horizon` in each half of the evaluated dates, in date order (ADR
    0011). With an odd count the extra date is in the second half. An empty half is
    None."""
    ordered = sorted((p for p in points if p.horizon == horizon), key=lambda p: p.day)
    values = [p.ic for p in ordered]
    mid = len(values) // 2
    first, second = values[:mid], values[mid:]
    return (
        sum(first) / len(first) if first else None,
        sum(second) / len(second) if second else None,
    )


def signal_turnover(sections: Sequence[CrossSection], signal: str) -> float | None:
    """1 - mean rank correlation of the signal between consecutive sample dates."""
    corrs: list[float] = []
    for prev, cur in itertools.pairwise(sections):
        a, b = prev.signals.get(signal, {}), cur.signals.get(signal, {})
        common = sorted(set(a) & set(b))
        if len(common) < 2:
            continue
        c = spearman([a[t] for t in common], [b[t] for t in common])
        if c is not None:
            corrs.append(c)
    return 1 - sum(corrs) / len(corrs) if corrs else None


def analyse(
    sections: Sequence[CrossSection],
    signal: str,
    horizons: Sequence[int],
    *,
    step: int,
    min_names: int,
    min_sector_names: int,
) -> SignalIc:
    """IC by horizon, by year and by sector, plus turnover, for one signal."""
    series: list[IcPoint] = []
    sector_values: dict[str, dict[int, list[float]]] = {}
    for cs in sections:
        values = cs.signals.get(signal, {})
        groups: dict[str, list[str]] = {}
        for ticker, sector in cs.sectors.items():
            groups.setdefault(sector, []).append(ticker)
        for h in horizons:
            fwd = cs.forward.get(h)
            if fwd is None:
                continue
            ic = rank_ic(values, fwd, min_names)
            if ic is not None:
                series.append(IcPoint(day=cs.day, horizon=h, ic=ic))
            for sector, members in groups.items():
                sic = rank_ic(values, fwd, min_sector_names, members)
                if sic is not None:
                    sector_values.setdefault(sector, {}).setdefault(h, []).append(sic)

    def stats(points: Sequence[IcPoint], h: int) -> IcStat:
        return summarise([p.ic for p in points if p.horizon == h], nw_lags(h, step))

    years = sorted({p.day.year for p in series})
    return SignalIc(
        signal=signal,
        by_horizon={h: stats(series, h) for h in horizons},
        by_year={
            y: {h: stats([p for p in series if p.day.year == y], h) for h in horizons}
            for y in years
        },
        by_sector={
            sector: {h: summarise(v, nw_lags(h, step)) for h, v in sorted(by_h.items())}
            for sector, by_h in sorted(sector_values.items())
        },
        turnover=signal_turnover(sections, signal),
        series=tuple(series),
    )
