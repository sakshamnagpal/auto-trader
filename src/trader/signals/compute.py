"""Compute all price-based signals for one date as `QuantSignal`s (FR-SIG-1, 4, 5).

    signals = compute_quant_signals(prices, market, sectors, as_of, data_version)

Pure: no I/O. Rows dated after `as_of` (Sydney date) are dropped first, so the
result depends only on data at or before `as_of`.

Output, per ticker:
- raw values for `mom_12_1`, `resid_mom_12_1`, `vol_fcst`, `low_vol`, `rev_5d`
  (only where a value exists);
- standardised z-scores named `<signal>.z` for the ranking signals (every ticker,
  0 where missing). `vol_fcst` is used for sizing and has no z-score.

`rev_5d` is a research signal until it passes the signal gate (FR-SIG-8).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from trader.schemas import QuantSignal
from trader.signals.params import SignalParams
from trader.signals.price_signals import low_vol, mom_12_1, resid_mom_12_1, rev_5d, vol_fcst
from trader.signals.standardise import standardise

MARKET_TZ = ZoneInfo("Australia/Sydney")

# Ranking signal -> sector-neutralised in standardisation (design 10.1 table).
# resid_mom_12_1 is sector-neutral by construction, so it is not neutralised again.
RANKING_SIGNALS: dict[str, bool] = {
    "mom_12_1": False,
    "resid_mom_12_1": False,
    "low_vol": True,
    "rev_5d": True,
}
Z_SUFFIX = ".z"


def _until(frame: Any, as_of: datetime) -> Any:
    cutoff = as_of.astimezone(MARKET_TZ).date()
    return frame[[d <= cutoff for d in frame.index]]


def compute_quant_signals(
    prices: Any,
    market: Any,
    sectors: Mapping[str, str],
    as_of: datetime,
    data_version: str,
    params: SignalParams | None = None,
) -> list[QuantSignal]:
    """All signals for the tickers in `prices.columns` at `as_of`.

    `prices`: adjusted closes (date index, ticker columns). `market`: adjusted
    closes of the market proxy (date index). `data_version` identifies the price
    data used and goes into every signal's `source_ids` with `as_of`.
    """
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    p = params or SignalParams.from_settings()
    prices = _until(prices, as_of)
    market = _until(market, as_of)
    source_ids = (data_version, f"as_of:{as_of.isoformat()}")

    raw: dict[str, Any] = {
        "mom_12_1": mom_12_1(prices, p),
        "resid_mom_12_1": resid_mom_12_1(prices, market, sectors, p),
        "vol_fcst": vol_fcst(prices, p),
        "low_vol": low_vol(prices, p),
        "rev_5d": rev_5d(prices, p),
    }

    def signal(name: str, ticker: str, value: float) -> QuantSignal:
        return QuantSignal(
            signal_id=f"{name}:{ticker}:{as_of.isoformat()}",
            ticker=ticker,
            as_of=as_of,
            name=name,
            value=value,
            source_ids=source_ids,
        )

    out: list[QuantSignal] = []
    for name, series in raw.items():
        for ticker, value in series.items():
            if value is not None and math.isfinite(float(value)):
                out.append(signal(name, str(ticker), float(value)))
    for name, neutral in RANKING_SIGNALS.items():
        z = standardise(raw[name], sectors, sector_neutral=neutral, p=p)
        for ticker, value in z.items():
            out.append(signal(name + Z_SUFFIX, str(ticker), float(value)))
    return out
