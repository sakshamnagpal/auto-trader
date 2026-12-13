"""In-memory PriceSource for tests and offline runs."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from trader.data.sources.base import CashDividend, PriceHistory, SourceBar, SourceError, Split


class FakePriceSource:
    """Serves fixed histories. Unknown tickers raise SourceError, like a real source."""

    def __init__(
        self,
        histories: Iterable[PriceHistory] = (),
        *,
        name: str = "fake",
        failing: Iterable[str] = (),
    ) -> None:
        self._name = name
        self._histories = {h.ticker: h for h in histories}
        self._failing = set(failing)
        self.calls: list[tuple[str, date, date]] = []

    @property
    def name(self) -> str:
        return self._name

    def set_history(self, history: PriceHistory) -> None:
        self._histories[history.ticker] = history

    def fetch(self, ticker: str, start: date, end: date) -> PriceHistory:
        self.calls.append((ticker, start, end))
        if ticker in self._failing or ticker not in self._histories:
            raise SourceError(f"{self._name}: no data for {ticker}")
        h = self._histories[ticker]

        def within(d: date) -> bool:
            return start <= d <= end

        bars: tuple[SourceBar, ...] = tuple(b for b in h.bars if within(b.date))
        splits: tuple[Split, ...] = tuple(s for s in h.splits if within(s.ex_date))
        divs: tuple[CashDividend, ...] = tuple(d for d in h.dividends if within(d.ex_date))
        return PriceHistory(
            ticker=ticker, source=self._name, bars=bars, splits=splits, dividends=divs
        )
