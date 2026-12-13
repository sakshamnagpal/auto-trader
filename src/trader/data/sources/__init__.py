"""Market data source clients behind protocols (ADR 0004)."""

from trader.data.sources.base import (
    CashDividend,
    PriceHistory,
    PriceSource,
    SourceBar,
    SourceError,
    Split,
)
from trader.data.sources.fake import FakePriceSource

__all__ = [
    "CashDividend",
    "FakePriceSource",
    "PriceHistory",
    "PriceSource",
    "SourceBar",
    "SourceError",
    "Split",
]
