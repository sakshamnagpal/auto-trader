"""Simulator fill rule and ASX price steps (design section 5, issue #14).

    price = limit_fill_price(Side.BUY, limit, bar_open, bar_low, bar_high)  # or None

A day limit order with limit `L` is checked against the next session's bar
(open `O`, low `Lo`, high `Hi`):

- Buy: if `O <= L`, fill at `O`. Else if `Lo` is at least one price step below `L`,
  fill at `L`. Else the order expires unfilled.
- Sell: the mirror image. If `O >= L`, fill at `O`. Else if `Hi` is at least one
  price step above `L`, fill at `L`. Else it expires.

Requiring the price to trade through by one step, not just touch `L`, is a
deliberately conservative assumption about queue position. The whole order fills or
none of it does.

This module is pure and shared: the backtester uses it now, and the execution
simulator (`trader.execution`) will import the same function, so both fill alike.
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from trader.schemas import Side

# ASX equity price steps: (price below, step). At or above the last bound: A$0.01.
_STEPS: tuple[tuple[Decimal, Decimal], ...] = (
    (Decimal("0.10"), Decimal("0.001")),
    (Decimal("2.00"), Decimal("0.005")),
)
_TOP_STEP = Decimal("0.01")


def price_step(price: Decimal) -> Decimal:
    """The ASX minimum price step for an order at `price`."""
    if price <= 0:
        raise ValueError(f"price must be positive, got {price}")
    for bound, step in _STEPS:
        if price < bound:
            return step
    return _TOP_STEP


def round_to_step(price: Decimal, side: Side) -> Decimal:
    """Round a limit price onto the ASX price grid: down for buys and up for sells, so
    the order is never more aggressive than intended."""
    step = price_step(price)
    rounding = ROUND_FLOOR if side is Side.BUY else ROUND_CEILING
    # Band edges (0.10, 2.00) are multiples of the next band's step, so a price
    # rounded up across an edge is still on the grid.
    rounded = (price / step).to_integral_value(rounding=rounding) * step
    return max(rounded, step)


def limit_fill_price(
    side: Side,
    limit: Decimal,
    bar_open: Decimal,
    bar_low: Decimal,
    bar_high: Decimal,
) -> Decimal | None:
    """Fill price of a day limit order on the next session's bar, or None if it expires."""
    if limit <= 0:
        raise ValueError(f"limit must be positive, got {limit}")
    step = price_step(limit)
    if side is Side.BUY:
        if bar_open <= limit:
            return bar_open
        if bar_low <= limit - step:
            return limit
        return None
    if bar_open >= limit:
        return bar_open
    if bar_high >= limit + step:
        return limit
    return None
