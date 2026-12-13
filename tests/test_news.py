"""News ingestion (issue #34, FR-DATA-2, ADR 0007)."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import duckdb
import pytest

from trader.data import ingest_news as cli
from trader.data.accessors import get_news
from trader.data.ingest_news import ingest_news, known_asx_codes
from trader.data.sources import SourceError
from trader.data.sources.news import (
    FakeNewsSource,
    NewsSource,
    YahooNewsSource,
    link_tickers,
    parse_yahoo_news,
)
from trader.data.store import connect, migrate
from trader.schemas import NewsItem

NOW = datetime(2026, 12, 13, 8, tzinfo=UTC)
AEDT = timezone(timedelta(hours=11))


def yahoo_item(uid: str, symbols: Sequence[str], **content: Any) -> dict[str, Any]:
    """Shaped like yfinance `.news` output (checked live on 2026-12-13)."""
    base: dict[str, Any] = {
        "id": uid,
        "contentType": "STORY",
        "title": f"Story {uid}",
        "summary": "A short summary.",
        "pubDate": "2026-12-12T09:09:10Z",
        "provider": {"displayName": "Mining Technology", "url": "https://example.test/"},
        "canonicalUrl": {"url": f"https://example.test/{uid}"},
        "finance": {"stockTickers": [{"symbol": s} for s in symbols]},
    }
    base.update(content)
    return {"id": uid, "content": base}


# A BHP story tagged with the NYSE listing, copper futures, NYSE Rio Tinto plc and
# the ASX Rio Tinto line.
MIXED = yahoo_item("u-mixed", ["BHP", "HG=F", "RIO", "RIO.AX", "BHP"])


def item(uid: str, *tickers: str, published: datetime | None = None) -> NewsItem:
    return NewsItem(
        source_id=f"yahoo:{uid}",
        published_at=published or datetime(2026, 12, 12, 20, 9, tzinfo=AEDT),
        title=f"Story {uid}",
        summary="s",
        url=f"https://example.test/{uid}",
        publisher="P",
        tickers=tickers,
    )


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = connect(Path(":memory:"))
    migrate(c)
    yield c
    c.close()


# ---------------------------------------------------------------- ticker linking


def test_mixed_exchange_item_links_only_asx_codes() -> None:
    [n] = parse_yahoo_news("BHP", [MIXED])
    assert n.tickers == ("BHP", "RIO")  # queried ticker + RIO.AX; BHP, HG=F, RIO ignored


def test_bare_tag_that_looks_like_an_asx_code_is_ignored() -> None:
    assert link_tickers("CBA", ["RIO", "WES", "NAB"]) == ("CBA",)


def test_ax_tags_are_case_insensitive_and_deduplicated() -> None:
    assert link_tickers("BHP", ["bhp.ax", "RIO.AX", "rio.ax"]) == ("BHP", "RIO")


def test_known_codes_filter_ax_tags() -> None:
    assert link_tickers("BHP", ["RIO.AX", "ZZZ.AX"], known={"BHP", "RIO"}) == ("BHP", "RIO")
    # The queried ticker is always linked.
    assert link_tickers("NEW", ["RIO.AX"], known={"RIO"}) == ("NEW", "RIO")


def test_invalid_codes_are_dropped() -> None:
    assert link_tickers("BHP", ["A-B.AX", ".AX"]) == ("BHP",)


# ---------------------------------------------------------------- parsing


def test_parse_yahoo_news_fields() -> None:
    [n] = parse_yahoo_news("BHP", [MIXED])
    assert n.source_id == "yahoo:u-mixed"
    assert n.published_at == datetime(2026, 12, 12, 9, 9, 10, tzinfo=UTC)
    assert n.title == "Story u-mixed"
    assert n.summary == "A short summary."
    assert n.publisher == "Mining Technology"
    assert n.url == "https://example.test/u-mixed"


def test_parse_falls_back_to_click_through_url_and_allows_missing_summary() -> None:
    raw = yahoo_item(
        "u2",
        [],
        canonicalUrl=None,
        clickThroughUrl={"url": "https://x.test/2"},
        summary="",
        provider=None,
    )
    [n] = parse_yahoo_news("CBA", [raw])
    assert (n.url, n.summary, n.publisher, n.tickers) == ("https://x.test/2", None, None, ("CBA",))


@pytest.mark.parametrize(
    "raw",
    [
        {"content": {"title": "no id or date"}},
        yahoo_item("u3", [], pubDate="2026-12-12T09:09:10"),  # naive
        "not a dict",
    ],
)
def test_parse_rejects_bad_items(raw: Any) -> None:
    with pytest.raises(SourceError):
        parse_yahoo_news("BHP", [raw])


# ---------------------------------------------------------------- Yahoo client


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def test_yahoo_news_requests_ax_symbol_and_throttles() -> None:
    calls: list[str] = []
    clk = FakeClock()

    def download(symbol: str) -> list[dict[str, Any]]:
        calls.append(symbol)
        return [MIXED]

    src = YahooNewsSource(
        min_interval_seconds=1.0, downloader=download, sleep=clk.sleep, clock=clk.clock
    )
    assert src.fetch("BHP")[0].tickers == ("BHP", "RIO")
    clk.t += 0.25
    src.fetch("CBA")
    assert calls == ["BHP.AX", "CBA.AX"]
    assert clk.sleeps == [pytest.approx(0.75)]
    assert src.name == "yahoo"


def test_yahoo_news_retries_then_gives_up() -> None:
    clk = FakeClock()
    errors = [RuntimeError("429"), RuntimeError("429")]

    def flaky(symbol: str) -> list[dict[str, Any]]:
        if errors:
            raise errors.pop(0)
        return [MIXED]

    src = YahooNewsSource(
        min_interval_seconds=0, max_retries=2, downloader=flaky, sleep=clk.sleep, clock=clk.clock
    )
    assert len(src.fetch("BHP")) == 1
    assert clk.sleeps == [2.0, 4.0]

    def down(symbol: str) -> list[dict[str, Any]]:
        raise RuntimeError("down")

    broken = YahooNewsSource(
        min_interval_seconds=0, max_retries=1, downloader=down, sleep=clk.sleep, clock=clk.clock
    )
    with pytest.raises(SourceError, match="2 attempts"):
        broken.fetch("BHP")


def test_yahoo_news_uses_known_codes() -> None:
    src = YahooNewsSource(known={"BHP"}, min_interval_seconds=0, downloader=lambda s: [MIXED])
    assert src.fetch("BHP")[0].tickers == ("BHP",)


def test_fake_source_satisfies_protocol() -> None:
    src: NewsSource = FakeNewsSource([item("1", "BHP", "RIO")], failing=["X"])
    assert [n.source_id for n in src.fetch("RIO")] == ["yahoo:1"]
    with pytest.raises(SourceError):
        src.fetch("X")


# ---------------------------------------------------------------- ingestion


def test_ingest_stores_news(conn: duckdb.DuckDBPyConnection) -> None:
    report = ingest_news(
        conn, FakeNewsSource([item("1", "BHP"), item("2", "BHP")]), ["BHP"], now=NOW
    )
    assert report.ok
    assert (report.fetched, report.inserted, report.duplicates) == (2, 2, 0)
    row = conn.execute(
        "SELECT title, summary, url, publisher, tickers, ingested_at FROM news "
        "WHERE source_id = 'yahoo:1'"
    ).fetchone()
    assert row == ("Story 1", "s", "https://example.test/1", "P", ["BHP"], NOW)


def test_publish_timestamps_stored_in_utc(conn: duckdb.DuckDBPyConnection) -> None:
    published = datetime(2026, 12, 12, 20, 9, 10, tzinfo=AEDT)
    ingest_news(conn, FakeNewsSource([item("1", "BHP", published=published)]), ["BHP"], now=NOW)
    assert conn.execute("SELECT typeof(published_at) FROM news").fetchone() == (
        "TIMESTAMP WITH TIME ZONE",
    )
    (stored,) = conn.execute("SELECT published_at FROM news").fetchone()  # type: ignore[misc]
    assert stored == datetime(2026, 12, 12, 9, 9, 10, tzinfo=UTC)
    assert stored.utcoffset() == timedelta(0)


def test_deduplicated_by_item_id(conn: duckdb.DuckDBPyConnection) -> None:
    src = FakeNewsSource([item("1", "BHP"), item("2", "BHP")])
    ingest_news(conn, src, ["BHP"], now=NOW)
    before = conn.execute("SELECT * FROM news ORDER BY ALL").fetchall()
    report = ingest_news(conn, src, ["BHP"], now=NOW + timedelta(days=1))
    assert (report.inserted, report.linked, report.duplicates) == (0, 0, 2)
    assert conn.execute("SELECT * FROM news ORDER BY ALL").fetchall() == before


def test_same_item_for_two_tickers_is_stored_once_with_both(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    # Fetched for BHP the item links BHP only; fetched for RIO it links RIO and BHP.
    src = FakeNewsSource()
    src.add(item("1", "BHP"))
    ingest_news(conn, src, ["BHP"], now=NOW)
    rio_view = FakeNewsSource([item("1", "RIO", "BHP")])
    report = ingest_news(conn, rio_view, ["RIO"], now=NOW)
    assert (report.inserted, report.linked) == (0, 1)
    assert conn.execute("SELECT source_id, tickers FROM news").fetchall() == [
        ("yahoo:1", ["BHP", "RIO"])
    ]


def test_linked_row_keeps_other_fields(conn: duckdb.DuckDBPyConnection) -> None:
    ingest_news(conn, FakeNewsSource([item("1", "BHP")]), ["BHP"], now=NOW)
    changed = item("1", "RIO").model_copy(update={"title": "edited"})
    ingest_news(conn, FakeNewsSource([changed]), ["RIO"], now=NOW + timedelta(days=1))
    assert conn.execute("SELECT title, ingested_at FROM news").fetchone() == ("Story 1", NOW)


def test_duplicates_within_one_response(conn: duckdb.DuckDBPyConnection) -> None:
    report = ingest_news(conn, FakeNewsSource([item("1", "BHP"), item("1", "BHP")]), ["BHP"])
    assert (report.inserted, report.duplicates) == (1, 1)


def test_possible_gap_is_flagged(conn: duckdb.DuckDBPyConnection) -> None:
    ingest_news(conn, FakeNewsSource([item("1", "BHP")]), ["BHP"], now=NOW)
    report = ingest_news(conn, FakeNewsSource([item("8", "BHP"), item("9", "BHP")]), ["BHP"])
    assert report.possible_gaps == ["BHP"]


def test_overlap_or_first_run_is_not_a_gap(conn: duckdb.DuckDBPyConnection) -> None:
    src = FakeNewsSource([item("1", "BHP")])
    assert ingest_news(conn, src, ["BHP"], now=NOW).possible_gaps == []
    src.add(item("2", "BHP"))
    assert ingest_news(conn, src, ["BHP"], now=NOW).possible_gaps == []


def test_failure_is_reported_not_raised(conn: duckdb.DuckDBPyConnection) -> None:
    src = FakeNewsSource([item("1", "CBA")], failing=["BHP"])
    report = ingest_news(conn, src, ["BHP", "CBA"], now=NOW)
    assert set(report.failures) == {"BHP"} and not report.ok
    assert report.inserted == 1


def test_naive_now_rejected(conn: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        ingest_news(conn, FakeNewsSource(), ["BHP"], now=datetime(2026, 1, 1))  # noqa: DTZ001


# ---------------------------------------------------------------- accessor


def test_get_news_is_point_in_time_and_matches_any_ticker(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    t = datetime(2026, 12, 10, tzinfo=UTC)
    items = [
        item("old", "BHP", published=t - timedelta(days=5)),
        item("a", "BHP", "RIO", published=t),
        item("b", "CBA", published=t + timedelta(hours=1)),
        item("future", "RIO", published=t + timedelta(days=2)),
    ]
    src = FakeNewsSource(items)
    ingest_news(conn, src, ["BHP", "CBA", "RIO"], now=NOW)
    as_of = t + timedelta(days=1)
    got = get_news(conn, ["RIO", "CBA"], t - timedelta(days=1), as_of)
    assert [n.source_id for n in got] == ["yahoo:a", "yahoo:b"]
    assert got[0].tickers == ("BHP", "RIO")
    assert got[0].summary == "s"
    assert all(n.published_at <= as_of for n in got)


def test_get_news_argument_checks(conn: duckdb.DuckDBPyConnection) -> None:
    assert get_news(conn, [], NOW - timedelta(days=1), NOW) == []
    with pytest.raises(ValueError, match="timezone-aware"):
        get_news(conn, ["BHP"], datetime(2026, 1, 1), NOW)  # noqa: DTZ001


# ---------------------------------------------------------------- command


def test_known_codes_come_from_sectors(conn: duckdb.DuckDBPyConnection) -> None:
    assert known_asx_codes(conn) is None
    conn.execute(
        "INSERT INTO sectors (ticker, sector, effective_from, source, recorded_at) "
        "VALUES ('BHP', 'Materials', DATE '2026-12-13', 'asx', now())"
    )
    assert known_asx_codes(conn) == {"BHP"}


def test_command(tmp_path: Path) -> None:
    db = tmp_path / "t.duckdb"
    src = FakeNewsSource([item("1", "BHP"), item("2", "CBA")])
    assert cli.main(["--tickers", "bhp", "CBA", "--db", str(db)], source=src) == 0
    assert src.calls == ["BHP", "CBA"]
    with duckdb.connect(str(db)) as c:
        assert c.execute("SELECT count(*) FROM news").fetchone() == (2,)
    assert cli.main(["--db", str(db)], source=src) == 2
    assert cli.main(["--universe", "--db", str(db)], source=src) == 2
    failing = FakeNewsSource(failing=["BHP"])
    assert cli.main(["--tickers", "BHP", "--db", str(db)], source=failing) == 1
