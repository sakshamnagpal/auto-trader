"""Cross-sectional standardisation (FR-SIG-5, design section 10.2). Pure functions.

For one signal on one date: winsorise at `winsor_pct` and `1 - winsor_pct`
(linear percentiles of the non-missing values), z-score with the population
standard deviation, then optionally subtract the sector mean of the z-scores.
A stock whose sector has fewer than `min_sector_peers` other stocks with a value,
or that has no sector, keeps its plain z-score. Missing values become 0.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import numpy as np
import pandas as pd

from trader.signals.params import SignalParams

Series = Any  # pandas.Series


def standardise(
    values: Series,
    sectors: Mapping[str, str],
    *,
    sector_neutral: bool,
    p: SignalParams,
) -> Series:
    """z-scores for every ticker in `values.index` (0 where the value is missing)."""
    out = pd.Series(0.0, index=values.index, dtype=float)
    x = values.dropna().astype(float)
    if len(x) < 2:
        return out
    lo, hi = np.percentile(x.to_numpy(), [100 * p.winsor_pct, 100 * (1 - p.winsor_pct)])
    clipped = x.clip(lower=lo, upper=hi)
    sd = float(clipped.std(ddof=0))
    if sd == 0:
        return out
    z = (clipped - clipped.mean()) / sd
    if sector_neutral:
        groups: dict[str, list[str]] = {}
        for ticker in z.index:
            sector = sectors.get(ticker)
            if sector is not None:
                groups.setdefault(sector, []).append(ticker)
        for members in groups.values():
            if len(members) - 1 >= p.min_sector_peers:
                z[members] = z[members] - z[members].mean()
    out[z.index] = z
    return out
