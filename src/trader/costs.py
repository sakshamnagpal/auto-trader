"""Transaction cost model (issue #13; design section 5).

    cost = estimate_cost(order, market_context)            # A$, rounded to cents
    parts = cost_breakdown(order, market_context, price=fill_price)

Three components, all in Decimal:

- **Brokerage:** `max(COST_BROKERAGE_MIN_AUD, COST_BROKERAGE_PCT x notional) x
  (1 + COST_GST_RATE)`. Defaults are IBKR's fixed ASX pricing (0.08%, A$6.00
  minimum, excluding GST). ASX shares carry no stamp duty, so buys and sells cost
  the same.
- **Half-spread:** a fixed number of basis points by liquidity tier, where liquidity
  is daily traded value `adv_20d x last_close`. Charged on every fill, including
  passive limit fills: deliberately conservative, like the simulator's trade-through
  rule.
- **Market impact:** `COST_IMPACT_COEF_BPS x sqrt(quantity / adv_20d)` basis points
  (the square-root law), so 10 bps at 1% of ADV with the default coefficient.

Notional uses `price` when given (the simulator passes the fill price), otherwise
the order's limit price. Each component is rounded to cents and the total is their
sum. Shared by the execution simulator and the backtester, so both charge the same.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol

from config.settings import Settings, get_settings
from trader.schemas import CostBreakdown, MarketContext

_CENT = Decimal("0.01")
_BPS = Decimal("10000")


class CostedOrder(Protocol):
    """What the cost model needs from an order: `OrderProposal` and `Order` both fit."""

    @property
    def ticker(self) -> str: ...

    @property
    def quantity(self) -> int: ...

    @property
    def limit_price(self) -> Decimal: ...


def _cents(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def half_spread_bps(daily_traded_value: Decimal, settings: Settings | None = None) -> Decimal:
    """Half-spread in basis points for a stock trading `daily_traded_value` A$ a day."""
    s = settings or get_settings()
    if daily_traded_value >= s.cost_spread_tier1_min_adv_aud:
        return s.cost_spread_tier1_bps
    if daily_traded_value >= s.cost_spread_tier2_min_adv_aud:
        return s.cost_spread_tier2_bps
    return s.cost_spread_tier3_bps


def cost_breakdown(
    order: CostedOrder,
    market_context: MarketContext,
    *,
    price: Decimal | None = None,
    settings: Settings | None = None,
) -> CostBreakdown:
    """Brokerage, half-spread and impact for `order`, in A$.

    Raises KeyError if the ticker is not in `market_context`, and ValueError if its
    ADV is zero (impact cannot be estimated without volume) or `price` is not positive.
    """
    s = settings or get_settings()
    market = market_context.get(order.ticker)
    if market.adv_20d <= 0:
        raise ValueError(f"{order.ticker}: adv_20d is {market.adv_20d}; cannot estimate impact")
    px = order.limit_price if price is None else price
    if px <= 0:
        raise ValueError(f"price must be positive, got {px}")
    quantity = Decimal(order.quantity)
    notional = px * quantity

    brokerage = max(s.cost_brokerage_min_aud, s.cost_brokerage_pct * notional) * (
        1 + s.cost_gst_rate
    )
    spread_bps = half_spread_bps(market.adv_20d * market.last_close, s)
    participation = quantity / market.adv_20d
    impact_bps = s.cost_impact_coef_bps * participation.sqrt()

    parts = {
        "brokerage": _cents(brokerage),
        "spread": _cents(notional * spread_bps / _BPS),
        "impact": _cents(notional * impact_bps / _BPS),
    }
    return CostBreakdown(
        notional=notional,
        total=sum(parts.values(), Decimal(0)),
        half_spread_bps=spread_bps,
        impact_bps=impact_bps,
        participation=participation,
        **parts,
    )


def estimate_cost(
    order: CostedOrder,
    market_context: MarketContext,
    *,
    price: Decimal | None = None,
    settings: Settings | None = None,
) -> Decimal:
    """Total estimated cost of `order` in A$, rounded to cents."""
    return cost_breakdown(order, market_context, price=price, settings=settings).total
