"""The PriceSource protocol and the records a source returns.

A source returns prices as traded (not adjusted), plus the splits and cash
dividends needed to adjust them. Values are quantized to 6 decimal places to
match the DECIMAL(18,6) columns they are stored in.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Protocol

from pydantic import Field

from trader.schemas.core import CalendarDate, Contract, Ticker


class SourceError(RuntimeError):
    """A source could not return data for a request."""


class SourceBar(Contract):
    """One daily bar as traded, before any adjustment."""

    date: CalendarDate
    open: Decimal = Field(gt=0)
    high: Decimal = Field(gt=0)
    low: Decimal = Field(gt=0)
    close: Decimal = Field(gt=0)
    volume: int = Field(ge=0)


class Split(Contract):
    """A share split effective on `ex_date`. `ratio` is new shares per old share
    (4 for a 4-for-1 split, 0.5 for a 1-for-2 consolidation)."""

    ex_date: CalendarDate
    ratio: Decimal = Field(gt=0)


class CashDividend(Contract):
    """A cash dividend per share as traded on `ex_date` (not split-adjusted)."""

    ex_date: CalendarDate
    amount: Decimal = Field(gt=0)
    currency: str = "AUD"


class PriceHistory(Contract):
    ticker: Ticker
    source: str = Field(min_length=1)
    bars: tuple[SourceBar, ...] = ()
    splits: tuple[Split, ...] = ()
    dividends: tuple[CashDividend, ...] = ()


class PriceSource(Protocol):
    """Anything that returns daily price history for an ASX ticker."""

    @property
    def name(self) -> str: ...

    def fetch(self, ticker: str, start: date, end: date) -> PriceHistory:
        """Bars dated `start`..`end` inclusive, with splits and dividends in that range.

        Raises SourceError when the source cannot answer.
        """
        ...
