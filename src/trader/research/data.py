"""Research accessors with the holdout excluded (FR-EVAL-12, design 12.6).

    data = ResearchData(conn)                        # holdout closed
    bars = data.prices(["BHP"], start, end, as_of)   # as_of must be before the holdout

    data = ResearchData.open_holdout(conn, config, reason="final evaluation of v3")
    # writes a holdout_log row; data.holdout_log_id goes on the trial

Research code reads data only through this class. With the holdout closed, any
`as_of` or `end` on or after RESEARCH_HOLDOUT_START raises HoldoutError rather
than being silently clipped, so a backtest cannot believe it ran further than it
did. The point-in-time rules of `trader.data.accessors` still apply underneath.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time
from typing import Any

import duckdb

from config.settings import Settings, get_settings
from trader.data import accessors
from trader.data.accessors import MARKET_TZ
from trader.research.registry import HoldoutError, holdout_window, log_holdout_opening
from trader.schemas import (
    Announcement,
    Delisting,
    Dividend,
    NewsItem,
    PriceBar,
    SectorClassification,
    SplitEvent,
    Universe,
)


class ResearchData:
    """Point-in-time accessors for research, with the holdout closed by default."""

    def __init__(
        self,
        conn: duckdb.DuckDBPyConnection,
        *,
        settings: Settings | None = None,
        _holdout_log_id: str | None = None,
    ) -> None:
        self._conn = conn
        self._settings = settings or get_settings()
        self.holdout_start, self.holdout_end = holdout_window(self._settings)
        self.holdout_log_id = _holdout_log_id
        # First instant of the holdout: 00:00 Sydney on its first day.
        self.boundary = datetime.combine(self.holdout_start, time(0), tzinfo=MARKET_TZ)

    @classmethod
    def open_holdout(
        cls,
        conn: duckdb.DuckDBPyConnection,
        config: Mapping[str, Any],
        reason: str,
        *,
        code_commit: str | None = None,
        now: datetime | None = None,
        settings: Settings | None = None,
    ) -> ResearchData:
        """The explicit flag: log the opening for `config`, then allow holdout data."""
        entry = log_holdout_opening(
            conn, config, reason, code_commit=code_commit, now=now, settings=settings
        )
        return cls(conn, settings=settings, _holdout_log_id=entry.log_id)

    @property
    def holdout_open(self) -> bool:
        return self.holdout_log_id is not None

    def _check(self, as_of: datetime, end: date | None = None) -> None:
        if self.holdout_open:
            return
        if as_of.tzinfo is not None and as_of >= self.boundary:
            raise HoldoutError(
                f"as_of {as_of.isoformat()} is inside the holdout (from {self.holdout_start})"
            )
        if end is not None and end >= self.holdout_start:
            raise HoldoutError(f"end {end} is inside the holdout (from {self.holdout_start})")

    def prices(
        self,
        tickers: Sequence[str],
        start: date,
        end: date,
        as_of: datetime,
        *,
        adjusted: bool = False,
    ) -> list[PriceBar]:
        self._check(as_of, end)
        return accessors.get_prices(self._conn, tickers, start, end, as_of, adjusted=adjusted)

    def announcements(
        self, tickers: Sequence[str], since: datetime, as_of: datetime
    ) -> list[Announcement]:
        self._check(as_of)
        return accessors.get_announcements(self._conn, tickers, since, as_of)

    def news(self, tickers: Sequence[str], since: datetime, as_of: datetime) -> list[NewsItem]:
        self._check(as_of)
        return accessors.get_news(self._conn, tickers, since, as_of)

    def universe(self, as_of: datetime) -> Universe:
        self._check(as_of)
        s = self._settings
        return accessors.get_universe(
            self._conn,
            as_of,
            size=s.universe_size,
            lookback_months=s.universe_lookback_months,
            min_observations=s.universe_min_observations,
        )

    def sectors(
        self, tickers: Sequence[str], as_of: datetime, *, backfill: bool = False
    ) -> dict[str, SectorClassification]:
        self._check(as_of)
        return accessors.get_sectors(self._conn, tickers, as_of, backfill=backfill)

    def dividends(
        self, tickers: Sequence[str], start: date, end: date, as_of: datetime
    ) -> list[Dividend]:
        self._check(as_of, end)
        return accessors.get_dividends(self._conn, tickers, start, end, as_of)

    def splits(
        self, tickers: Sequence[str], start: date, end: date, as_of: datetime
    ) -> list[SplitEvent]:
        self._check(as_of, end)
        return accessors.get_splits(self._conn, tickers, start, end, as_of)

    def delistings(self, as_of: datetime, tickers: Sequence[str] | None = None) -> list[Delisting]:
        self._check(as_of)
        return accessors.get_delistings(self._conn, as_of, tickers)
