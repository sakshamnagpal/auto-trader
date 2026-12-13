"""Announcement ingestion (issue #10, FR-DATA-2)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import duckdb
import pytest

from trader.data import ingest_announcements as cli
from trader.data.accessors import get_announcements
from trader.data.ingest_announcements import ingest_announcements
from trader.data.sources import SourceError
from trader.data.sources.announcements import (
    AnnouncementSource,
    FakeAnnouncementSource,
    MarkitAnnouncementSource,
    parse_markit,
    parse_published,
)
from trader.data.store import connect, migrate
from trader.schemas import Announcement

NOW = datetime(2026, 12, 13, 8, tzinfo=UTC)
AEDT = timezone(timedelta(hours=11))


def ann(source_id: str, ticker: str = "BHP", published: datetime | None = None) -> Announcement:
    return Announcement(
        source_id=source_id,
        ticker=ticker,
        published_at=published or datetime(2026, 12, 3, 13, 27, tzinfo=AEDT),
        title=f"headline {source_id}",
        document_type="PROGRESS REPORT",
        market_sensitive=False,
    )


def markit_json(*items: dict[str, Any]) -> str:
    return json.dumps({"data": {"displayName": "BHP GROUP LIMITED", "items": list(items)}})


ITEM = {
    "announcementType": "PROGRESS REPORT",
    "date": "2026-12-03T02:27:48.000Z",
    "documentKey": "2924-03170541-3A708206",
    "fileSize": "116KB",
    "headline": "BHP approves Vicuna Stage 1 copper project and investment",
    "isPriceSensitive": True,
    "url": "",
}


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = connect(Path(":memory:"))
    migrate(c)
    yield c
    c.close()


# ---------------------------------------------------------------- parsing


def test_parse_published_is_utc_aware() -> None:
    got = parse_published("2026-12-03T02:27:48.000Z")
    assert got == datetime(2026, 12, 3, 2, 27, 48, tzinfo=UTC)
    assert got.utcoffset() == timedelta(0)
    assert parse_published("2026-12-03T13:27:48+11:00") == got


def test_parse_published_rejects_naive() -> None:
    with pytest.raises(ValueError, match="time zone"):
        parse_published("2026-12-03T02:27:48")


def test_parse_markit() -> None:
    [a] = parse_markit("BHP", markit_json(ITEM))
    assert a.source_id == "2924-03170541-3A708206"
    assert a.ticker == "BHP"
    assert a.published_at == datetime(2026, 12, 3, 2, 27, 48, tzinfo=UTC)
    assert a.title.startswith("BHP approves Vicuna")
    assert a.document_type == "PROGRESS REPORT"
    assert a.market_sensitive is True
    assert a.url is None and a.body_text is None


@pytest.mark.parametrize(
    "text",
    [
        "<html>",
        json.dumps({"data": {}}),
        markit_json({"headline": "no key or date"}),
        markit_json({**ITEM, "date": "2026-12-03T02:27:48"}),
    ],
)
def test_parse_markit_rejects_bad_responses(text: str) -> None:
    with pytest.raises(SourceError):
        parse_markit("BHP", text)


# ---------------------------------------------------------------- Markit client


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def test_markit_url_and_throttle() -> None:
    urls: list[str] = []
    clk = FakeClock()

    def fetch(url: str) -> str:
        urls.append(url)
        return markit_json(ITEM)

    src = MarkitAnnouncementSource(
        fetch_text=fetch, min_interval_seconds=0.5, sleep=clk.sleep, clock=clk.clock
    )
    src.fetch("BHP")
    clk.t += 0.2
    src.fetch("CBA")
    assert urls == [
        "https://asx.api.markitdigital.com/asx-research/1.0/companies/bhp/announcements",
        "https://asx.api.markitdigital.com/asx-research/1.0/companies/cba/announcements",
    ]
    assert clk.sleeps == [pytest.approx(0.3)]
    assert src.name == "markit"


def test_fake_source_satisfies_protocol() -> None:
    src: AnnouncementSource = FakeAnnouncementSource([ann("1"), ann("2", "CBA")], failing=["X"])
    assert [a.source_id for a in src.fetch("BHP")] == ["1"]
    with pytest.raises(SourceError):
        src.fetch("X")


# ---------------------------------------------------------------- ingestion


def test_ingest_stores_announcements(conn: duckdb.DuckDBPyConnection) -> None:
    src = FakeAnnouncementSource([ann("1"), ann("2"), ann("3", "CBA")])
    report = ingest_announcements(conn, src, ["BHP", "CBA"], now=NOW)
    assert report.ok
    assert (report.tickers, report.fetched, report.inserted, report.duplicates) == (2, 3, 3, 0)
    row = conn.execute(
        "SELECT ticker, title, document_type, market_sensitive, ingested_at "
        "FROM announcements WHERE source_id = '1'"
    ).fetchone()
    assert row == ("BHP", "headline 1", "PROGRESS REPORT", False, NOW)


def test_publish_timestamps_stored_in_utc(conn: duckdb.DuckDBPyConnection) -> None:
    published = datetime(2026, 12, 3, 13, 27, 48, tzinfo=AEDT)
    ingest_announcements(conn, FakeAnnouncementSource([ann("1", published=published)]), ["BHP"])
    # The column is TIMESTAMPTZ; the session reads it back in UTC.
    assert conn.execute("SELECT typeof(published_at) FROM announcements").fetchone() == (
        "TIMESTAMP WITH TIME ZONE",
    )
    (stored,) = conn.execute("SELECT published_at FROM announcements").fetchone()  # type: ignore[misc]
    assert stored == datetime(2026, 12, 3, 2, 27, 48, tzinfo=UTC)
    assert stored.utcoffset() == timedelta(0)
    [back] = get_announcements(conn, ["BHP"], published - timedelta(days=1), NOW)
    assert back.published_at == published
    assert back.published_at.tzinfo is not None


def test_deduplicated_by_source_id(conn: duckdb.DuckDBPyConnection) -> None:
    src = FakeAnnouncementSource([ann("1"), ann("2")])
    ingest_announcements(conn, src, ["BHP"], now=NOW)
    before = conn.execute("SELECT * FROM announcements ORDER BY ALL").fetchall()
    report = ingest_announcements(conn, src, ["BHP"], now=NOW + timedelta(days=1))
    assert (report.inserted, report.duplicates) == (0, 2)
    assert conn.execute("SELECT * FROM announcements ORDER BY ALL").fetchall() == before


def test_duplicates_within_one_response(conn: duckdb.DuckDBPyConnection) -> None:
    src = FakeAnnouncementSource([ann("1"), ann("1")])
    report = ingest_announcements(conn, src, ["BHP"], now=NOW)
    assert (report.inserted, report.duplicates) == (1, 1)


def test_existing_row_is_not_overwritten(conn: duckdb.DuckDBPyConnection) -> None:
    ingest_announcements(conn, FakeAnnouncementSource([ann("1")]), ["BHP"], now=NOW)
    edited = ann("1").model_copy(update={"title": "changed"})
    ingest_announcements(conn, FakeAnnouncementSource([edited]), ["BHP"], now=NOW)
    assert conn.execute("SELECT title FROM announcements").fetchone() == ("headline 1",)


def test_new_announcements_are_added_on_later_runs(conn: duckdb.DuckDBPyConnection) -> None:
    src = FakeAnnouncementSource([ann("1"), ann("2")])
    ingest_announcements(conn, src, ["BHP"], now=NOW)
    src.add(ann("3"))
    report = ingest_announcements(conn, src, ["BHP"], now=NOW)
    assert (report.inserted, report.duplicates, report.possible_gaps) == (1, 2, [])


def test_possible_gap_is_flagged(conn: duckdb.DuckDBPyConnection) -> None:
    ingest_announcements(conn, FakeAnnouncementSource([ann("1")]), ["BHP"], now=NOW)
    # The next response has no overlap with what is stored.
    report = ingest_announcements(
        conn, FakeAnnouncementSource([ann("7"), ann("8")]), ["BHP"], now=NOW
    )
    assert report.possible_gaps == ["BHP"]


def test_first_run_is_not_a_gap(conn: duckdb.DuckDBPyConnection) -> None:
    report = ingest_announcements(conn, FakeAnnouncementSource([ann("1")]), ["BHP"], now=NOW)
    assert report.possible_gaps == []


def test_one_failing_ticker_does_not_stop_the_rest(conn: duckdb.DuckDBPyConnection) -> None:
    src = FakeAnnouncementSource([ann("1", "CBA")], failing=["BHP"])
    report = ingest_announcements(conn, src, ["BHP", "CBA"], now=NOW)
    assert set(report.failures) == {"BHP"} and not report.ok
    assert report.inserted == 1


def test_naive_now_rejected(conn: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        ingest_announcements(conn, FakeAnnouncementSource(), ["BHP"], now=datetime(2026, 1, 1))  # noqa: DTZ001


# ---------------------------------------------------------------- command


def test_command_with_tickers(tmp_path: Path) -> None:
    db = tmp_path / "t.duckdb"
    src = FakeAnnouncementSource([ann("1"), ann("2", "CBA")])
    assert cli.main(["--tickers", "bhp", "CBA", "--db", str(db)], source=src) == 0
    assert src.calls == ["BHP", "CBA"]
    with duckdb.connect(str(db)) as c:
        assert c.execute("SELECT count(*) FROM announcements").fetchone() == (2,)


def test_command_needs_tickers_and_reports_failures(tmp_path: Path) -> None:
    db = str(tmp_path / "t.duckdb")
    assert cli.main(["--db", db], source=FakeAnnouncementSource()) == 2
    # An empty database has an empty universe, so --universe alone has no tickers.
    assert cli.main(["--universe", "--db", db], source=FakeAnnouncementSource()) == 2
    src = FakeAnnouncementSource(failing=["BHP"])
    assert cli.main(["--tickers", "BHP", "--db", db], source=src) == 1
