"""ASX company announcements (FR-DATA-2, ADR 0004).

`MarkitAnnouncementSource` reads the unofficial Markit Digital endpoint behind
asx.com.au (no key). It returns only each company's most recent announcements
(5 at the time of writing) with no paging, so collection must run at least daily;
`ingest_announcements` flags tickers where a gap is possible.

Headlines are untrusted text (CLAUDE.md rule 8). They are stored as data and never
interpreted here.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from typing import Protocol

from config.settings import get_settings
from trader.data.sources.asx import http_get
from trader.data.sources.base import SourceError
from trader.schemas import Announcement

Fetcher = Callable[[str], str]


class AnnouncementSource(Protocol):
    """Anything that returns recent announcements for an ASX ticker."""

    @property
    def name(self) -> str: ...

    def fetch(self, ticker: str) -> Sequence[Announcement]:
        """Recent announcements for `ticker`, newest first or in any order.

        Raises SourceError when the source cannot answer.
        """
        ...


class FakeAnnouncementSource:
    """Serves fixed announcements. Tickers in `failing` raise SourceError."""

    def __init__(
        self,
        announcements: Iterable[Announcement] = (),
        *,
        name: str = "fake",
        failing: Iterable[str] = (),
    ) -> None:
        self._name = name
        self._items = list(announcements)
        self._failing = set(failing)
        self.calls: list[str] = []

    @property
    def name(self) -> str:
        return self._name

    def add(self, *items: Announcement) -> None:
        self._items.extend(items)

    def fetch(self, ticker: str) -> Sequence[Announcement]:
        self.calls.append(ticker)
        if ticker in self._failing:
            raise SourceError(f"{self._name}: failed for {ticker}")
        return [a for a in self._items if a.ticker == ticker]


def parse_published(value: str) -> datetime:
    """Parse an ISO 8601 timestamp with an offset or Z, returned in UTC."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp {value!r} has no time zone")
    return parsed.astimezone(UTC)


def parse_markit(ticker: str, text: str) -> list[Announcement]:
    """Parse a Markit Digital announcements response (`data.items[]` with
    `documentKey`, `date`, `headline`, `announcementType`, `isPriceSensitive`, `url`)."""
    try:
        items = json.loads(text)["data"]["items"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise SourceError(f"markit: unexpected response for {ticker}") from exc
    out: list[Announcement] = []
    for item in items:
        try:
            out.append(
                Announcement(
                    source_id=str(item["documentKey"]),
                    ticker=ticker,
                    published_at=parse_published(str(item["date"])),
                    title=str(item.get("headline") or "").strip(),
                    url=(str(item.get("url") or "").strip() or None),
                    document_type=(str(item.get("announcementType") or "").strip() or None),
                    market_sensitive=bool(item.get("isPriceSensitive", False)),
                    body_text=None,
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SourceError(f"markit: bad item for {ticker}: {item!r}") from exc
    return out


class MarkitAnnouncementSource:
    """AnnouncementSource for the Markit Digital endpoint, throttled per request."""

    def __init__(
        self,
        *,
        fetch_text: Fetcher | None = None,
        min_interval_seconds: float | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        settings = get_settings()
        self._fetch = fetch_text or http_get
        self._template = settings.announcements_url_template
        self._min_interval = (
            settings.announcements_min_interval_seconds
            if min_interval_seconds is None
            else min_interval_seconds
        )
        self._sleep = sleep
        self._clock = clock
        self._last: float | None = None

    @property
    def name(self) -> str:
        return "markit"

    def fetch(self, ticker: str) -> Sequence[Announcement]:
        if self._last is not None:
            wait = self._min_interval - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)
        self._last = self._clock()
        text = self._fetch(self._template.format(code=ticker.lower()))
        return parse_markit(ticker, text)
