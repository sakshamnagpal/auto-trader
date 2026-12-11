"""Shared contracts. See specs/01-architecture/design.md section 3."""

from trader.schemas.core import (
    EventSignal,
    Fill,
    FundamentalSignal,
    Materiality,
    Order,
    OrderProposal,
    OrderStatus,
    PortfolioSnapshot,
    Position,
    QuantSignal,
    Review,
    RiskReasonCode,
    RiskVerdict,
    RunState,
    Side,
    TraceEvent,
)

__all__ = [
    "EventSignal",
    "Fill",
    "FundamentalSignal",
    "Materiality",
    "Order",
    "OrderProposal",
    "OrderStatus",
    "PortfolioSnapshot",
    "Position",
    "QuantSignal",
    "Review",
    "RiskReasonCode",
    "RiskVerdict",
    "RunState",
    "Side",
    "TraceEvent",
]
