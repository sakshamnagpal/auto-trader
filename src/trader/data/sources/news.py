"""News sources (FR-DATA-2, ADR 0007).

`YahooNewsSource` reads `yfinance.Ticker("<code>.AX").news`: the latest ~10 items
per ticker, no history or paging, so collection runs daily and forward only.

Ticker links (ADR 0007): the queried ticker, plus other tags ending in `.AX` with
the suffix stripped. Yahoo mixes exchanges in its tags (e.g. `BHP` is the NYSE
listing and `RIO` is Rio Tinto plc in New York), so tags without `.AX` are ignored.
When `known` codes are given, `.AX` tags outside that set are dropped too.

Titles and summaries are untrusted text (CLAUDE.md rule 8).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection, Iterable, Sequence
from typing import Any, Protocol

from pydantic import TypeAdapter, ValidationError

from config.settings import get_settings
from trader.data.sources.announcements import parse_published
from trader.data.sources.base import SourceError
from trader.observability.logging import get_logger
from trader.schemas import NewsItem
from trader.schemas.core import Ticker

log = get_logger(__name__)

_TICKER = TypeAdapter(Ticker)
ASX_SUFFIX = ".AX"

NewsDownloader = Callable[[str], Sequence[dict[str, Any]]]


class NewsSource(Protocol):
    """Anything that returns recent news for an ASX ticker."""

    @property
    def name(self) -> str: ...

    def fetch(self, ticker: str) -> Sequence[NewsItem]:
        """Recent news linked to `ticker` (and possibly other tickers).

        Raises SourceError when the source cannot answer.
        """
        ...


class FakeNewsSource:
    """Serves fixed items; `fetch(t)` returns items whose tickers include t."""

    def __init__(
        self,
        items: Iterable[NewsItem] = (),
        *,
        name: str = "fake",
        failing: Iterable[str] = (),
    ) -> None:
        self._name = name
        self._items = list(items)
        self._failing = set(failing)
        self.calls: list[str] = []

    @property
    def name(self) -> str:
        return self._name

    def add(self, *items: NewsItem) -> None:
        self._items.extend(items)

    def fetch(self, ticker: str) -> Sequence[NewsItem]:
        self.calls.append(ticker)
        if ticker in self._failing:
            raise SourceError(f"{self._name}: failed for {ticker}")
        return [i for i in self._items if ticker in i.tickers]


def _valid(code: str) -> bool:
    try:
        _TICKER.validate_python(code)
    except ValidationError:
        return False
    return True


def link_tickers(
    queried: str, symbols: Iterable[str], known: Collection[str] | None = None
) -> tuple[str, ...]:
    """The ADR 0007 linking rule. The queried ticker always comes first."""
    links = [queried]
    for symbol in symbols:
        s = symbol.strip().upper()
        if not s.endswith(ASX_SUFFIX):
            continue
        code = s[: -len(ASX_SUFFIX)]
        if not _valid(code) or (known is not None and code not in known):
            continue
        if code not in links:
            links.append(code)
    return tuple(links)


def _text(value: Any) -> str | None:
    return (str(value).strip() or None) if value is not None else None


def parse_yahoo_news(
    queried: str, items: Sequence[dict[str, Any]], known: Collection[str] | None = None
) -> list[NewsItem]:
    """Parse yfinance `.news` items (`{"id", "content": {...}}`)."""
    out: list[NewsItem] = []
    for item in items:
        try:
            content = item.get("content") or item
            uid = item.get("id") or content["id"]
            finance = content.get("finance") or {}
            symbols = [t.get("symbol", "") for t in finance.get("stockTickers") or []]
            url = (content.get("canonicalUrl") or {}).get("url") or (
                content.get("clickThroughUrl") or {}
            ).get("url")
            out.append(
                NewsItem(
                    source_id=f"yahoo:{uid}",
                    published_at=parse_published(str(content["pubDate"])),
                    title=str(content.get("title") or "").strip(),
                    summary=_text(content.get("summary")),
                    url=_text(url),
                    publisher=_text((content.get("provider") or {}).get("displayName")),
                    tickers=link_tickers(queried, symbols, known),
                )
            )
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise SourceError(f"yahoo news: bad item for {queried}: {item!r:.200}") from exc
    return out


def _download_yfinance_news(symbol: str) -> list[dict[str, Any]]:
    import yfinance as yf

    news: Any = yf.Ticker(symbol).news
    return list(news or [])


class YahooNewsSource:
    """NewsSource backed by yfinance, throttled with retries (YAHOO_* settings)."""

    def __init__(
        self,
        *,
        known: Collection[str] | None = None,
        min_interval_seconds: float | None = None,
        max_retries: int | None = None,
        backoff_seconds: float = 2.0,
        downloader: NewsDownloader = _download_yfinance_news,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        settings = get_settings()
        self._known = known
        self._min_interval = (
            settings.yahoo_min_interval_seconds
            if min_interval_seconds is None
            else min_interval_seconds
        )
        self._max_retries = settings.yahoo_max_retries if max_retries is None else max_retries
        self._backoff = backoff_seconds
        self._download = downloader
        self._sleep = sleep
        self._clock = clock
        self._last: float | None = None

    @property
    def name(self) -> str:
        return "yahoo"

    def _throttle(self) -> None:
        if self._last is not None:
            wait = self._min_interval - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)
        self._last = self._clock()

    def fetch(self, ticker: str) -> Sequence[NewsItem]:
        symbol = f"{ticker}{ASX_SUFFIX}"
        attempts = self._max_retries + 1
        for attempt in range(attempts):
            self._throttle()
            try:
                raw = self._download(symbol)
                break
            except Exception as exc:  # yfinance raises a variety of error types
                if attempt == attempts - 1:
                    raise SourceError(
                        f"yahoo news: {symbol} failed after {attempts} attempts"
                    ) from exc
                delay = self._backoff * 2**attempt
                log.warning("yahoo_news_retry", symbol=symbol, attempt=attempt + 1, delay=delay)
                self._sleep(delay)
        return parse_yahoo_news(ticker, raw, self._known)
