"""Backward adjustment of raw prices for splits and cash dividends (FR-DATA-3).

For every bar dated before an event's ex-date:
- a split with ratio r divides prices by r and multiplies volume by r;
- a cash dividend D multiplies prices by (1 - D / C), where C is the raw close on
  the last bar before the ex-date.

The latest bar is unchanged (factor 1), so adjusted returns are total returns
(franking credits excluded) and adjusted levels match raw levels today.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal

from trader.data.sources.base import CashDividend, SourceBar, Split

_SIX_DP = Decimal("0.000001")


class AdjustmentError(ValueError):
    """Corporate actions cannot be applied consistently to the price history."""


@dataclass(frozen=True)
class AdjustedBar:
    date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    adj_factor: float


def _q(value: Decimal) -> Decimal:
    return value.quantize(_SIX_DP, rounding=ROUND_HALF_EVEN)


def adjust(
    bars: Sequence[SourceBar],
    splits: Sequence[Split] = (),
    dividends: Sequence[CashDividend] = (),
) -> list[AdjustedBar]:
    """Adjusted bars in date order. Events with no earlier bar have no effect."""
    ordered = sorted(bars, key=lambda b: b.date)
    if len({b.date for b in ordered}) != len(ordered):
        raise AdjustmentError("duplicate bar dates")

    # (ex_date, price multiplier, volume multiplier) for each event.
    events: list[tuple[date, Decimal, Decimal]] = [
        (s.ex_date, 1 / s.ratio, s.ratio) for s in splits
    ]
    for div in dividends:
        prior = [b for b in ordered if b.date < div.ex_date]
        if not prior:
            continue
        prev_close = prior[-1].close
        if div.amount >= prev_close:
            raise AdjustmentError(
                f"dividend {div.amount} on {div.ex_date} is not below the prior close {prev_close}"
            )
        events.append((div.ex_date, 1 - div.amount / prev_close, Decimal(1)))
    events.sort(key=lambda e: e[0], reverse=True)

    price_factor, volume_factor = Decimal(1), Decimal(1)
    pending = 0
    out: list[AdjustedBar] = []
    for bar in reversed(ordered):
        while pending < len(events) and events[pending][0] > bar.date:
            price_factor *= events[pending][1]
            volume_factor *= events[pending][2]
            pending += 1
        out.append(
            AdjustedBar(
                date=bar.date,
                open=_q(bar.open * price_factor),
                high=_q(bar.high * price_factor),
                low=_q(bar.low * price_factor),
                close=_q(bar.close * price_factor),
                volume=int((bar.volume * volume_factor).to_integral_value(ROUND_HALF_EVEN)),
                adj_factor=float(price_factor),
            )
        )
    out.reverse()
    return out
