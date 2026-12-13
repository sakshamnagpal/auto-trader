"""Delistings, dividends and point-in-time sectors (issue #17, FR-DATA-3, 8, 9)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import pytest

from trader.data import reference
from trader.data.accessors import get_delistings, get_dividends, get_sectors
from trader.data.ingest_prices import ingest_prices
from trader.data.reference import (
    ingest_delistings,
    ingest_sectors,
    record_delisting_return,
    record_franking,
)
from trader.data.sources import CashDividend, FakePriceSource, PriceHistory, SourceBar, SourceError
from trader.data.sources.asx import (
    GICS_SECTOR_BY_INDUSTRY_GROUP,
    AsxReferenceSource,
    DelistingNotice,
    ListedCompany,
    parse_company_list,
    parse_delisted,
)
from trader.data.store import connect, migrate

SYDNEY = ZoneInfo("Australia/Sydney")
D = Decimal
T0 = datetime(2026, 12, 13, 9, tzinfo=UTC)

DELISTED_JSON = json.dumps(
    [
        {
            "code": "OML",
            "name_full": "OOH!MEDIA LIMITED",
            "reason_delisted": "As from the close of trading on Friday, 11 December 2026 "
            "the abovementioned company will be removed",
            "delisting_date": "2026-12-10",
        },
        {
            "code": "NOU",
            "name_full": "NOUMI LIMITED",
            "reason_delisted": "Removed under Listing Rule 17.14",
            "delisting_date": "2026-11-30",
        },
    ]
)

COMPANY_CSV = (
    "ASX listed companies as at Sun Dec 13 20:41:52 AEDT 2026\n"
    "\n"
    "Company name,ASX code,GICS industry group\n"
    '"BHP GROUP LIMITED","BHP","Materials"\n'
    '"COMMONWEALTH BANK OF AUSTRALIA.","CBA","Banks"\n'
    '"WESFARMERS LIMITED","WES","Consumer Discretionary Distribution & Retail"\n'
    '"360 CAPITAL MORTGAGE REIT","TCF","Not Applic"\n'
    '"SOME NEW CO","NEW","Class Pend"\n'
)


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = connect(Path(":memory:"))
    migrate(c)
    yield c
    c.close()


# ---------------------------------------------------------------- ASX parsing


def test_parse_delisted() -> None:
    notices = parse_delisted(DELISTED_JSON)
    assert notices[0] == DelistingNotice(
        code="OML",
        name="OOH!MEDIA LIMITED",
        delisted_on=date(2026, 12, 10),
        reason=notices[0].reason,
    )
    assert notices[0].reason is not None and notices[0].reason.startswith("As from the close")
    assert notices[1].delisted_on == date(2026, 11, 30)


@pytest.mark.parametrize(
    "text", ["not json", '{"code": "X"}', '[{"code": "X", "delisting_date": "soon"}]']
)
def test_parse_delisted_rejects_bad_input(text: str) -> None:
    with pytest.raises(SourceError):
        parse_delisted(text)


def test_parse_company_list() -> None:
    companies = parse_company_list(COMPANY_CSV)
    assert [c.code for c in companies] == ["BHP", "CBA", "WES", "TCF", "NEW"]
    assert companies[1] == ListedCompany(
        code="CBA", name="COMMONWEALTH BANK OF AUSTRALIA.", industry_group="Banks"
    )


def test_parse_company_list_without_header_fails() -> None:
    with pytest.raises(SourceError, match="header"):
        parse_company_list("just,some,text\n")


def test_every_mapping_target_is_one_of_the_11_gics_sectors() -> None:
    assert set(GICS_SECTOR_BY_INDUSTRY_GROUP.values()) == {
        "Energy",
        "Materials",
        "Industrials",
        "Consumer Discretionary",
        "Consumer Staples",
        "Health Care",
        "Financials",
        "Information Technology",
        "Communication Services",
        "Utilities",
        "Real Estate",
    }


def test_source_uses_configured_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    from config.settings import get_settings

    monkeypatch.setenv("ASX_DELISTED_URL", "https://example.test/delisted")
    get_settings.cache_clear()
    seen: list[str] = []

    def fetch(url: str) -> str:
        seen.append(url)
        return DELISTED_JSON if "delisted" in url else COMPANY_CSV

    try:
        src = AsxReferenceSource(fetch)
        assert len(src.delistings()) == 2
        assert len(src.listed_companies()) == 5
    finally:
        get_settings.cache_clear()
    assert seen[0] == "https://example.test/delisted"
    assert seen[1].endswith("ASXListedCompanies.csv")


# ---------------------------------------------------------------- delistings


def test_delisting_fixture_is_stored_and_returned(conn: duckdb.DuckDBPyConnection) -> None:
    report = ingest_delistings(conn, parse_delisted(DELISTED_JSON), now=T0)
    assert report.inserted == 2
    got = get_delistings(conn, T0)
    assert [(d.ticker, d.delisted_on) for d in got] == [
        ("NOU", date(2026, 11, 30)),
        ("OML", date(2026, 12, 10)),
    ]
    assert got[0].final_return is None
    assert got[0].published_at == T0
    assert get_delistings(conn, T0, ["OML"])[0].ticker == "OML"
    assert get_delistings(conn, T0, []) == []


def test_delistings_are_point_in_time(conn: duckdb.DuckDBPyConnection) -> None:
    ingest_delistings(conn, parse_delisted(DELISTED_JSON), now=T0)
    # First seen at T0, so not known before, even though the delisting date is earlier.
    assert get_delistings(conn, T0 - timedelta(seconds=1)) == []


def test_reingesting_delistings_is_idempotent(conn: duckdb.DuckDBPyConnection) -> None:
    notices = parse_delisted(DELISTED_JSON)
    ingest_delistings(conn, notices, now=T0)
    before = conn.execute("SELECT * FROM delistings ORDER BY ALL").fetchall()
    report = ingest_delistings(conn, notices, now=T0 + timedelta(days=1))
    assert (report.inserted, report.updated, report.unchanged) == (0, 0, 2)
    assert conn.execute("SELECT * FROM delistings ORDER BY ALL").fetchall() == before


def test_invalid_codes_are_skipped(conn: duckdb.DuckDBPyConnection) -> None:
    bad = DelistingNotice(code="AB-C", name="x", delisted_on=date(2026, 1, 1))
    report = ingest_delistings(conn, [bad], now=T0)
    assert report.skipped == {"AB-C": "not a valid ticker"}


def test_delisting_return_where_recorded(conn: duckdb.DuckDBPyConnection) -> None:
    ingest_delistings(conn, parse_delisted(DELISTED_JSON), now=T0)
    recorded = T0 + timedelta(days=5)
    record_delisting_return(conn, "OML", date(2026, 12, 10), D("0.215"), now=recorded)
    oml = {d.ticker: d for d in get_delistings(conn, recorded)}
    assert oml["OML"].final_return == D("0.215")
    assert oml["NOU"].final_return is None  # not recorded
    # Before it was recorded, the return is hidden.
    before = {d.ticker: d for d in get_delistings(conn, recorded - timedelta(seconds=1))}
    assert before["OML"].final_return is None


def test_delisting_return_validation(conn: duckdb.DuckDBPyConnection) -> None:
    ingest_delistings(conn, parse_delisted(DELISTED_JSON), now=T0)
    with pytest.raises(KeyError):
        record_delisting_return(conn, "XXX", date(2026, 12, 10), D("0.1"), now=T0)
    with pytest.raises(ValueError, match="below"):
        record_delisting_return(conn, "OML", date(2026, 12, 10), D("-1.5"), now=T0)


# ---------------------------------------------------------------- dividends


def _cba_with_dividend(conn: duckdb.DuckDBPyConnection) -> None:
    bars = tuple(
        SourceBar(date=d, open=D(c), high=D(c), low=D(c), close=D(c), volume=1000)
        for d, c in [(date(2025, 2, 18), "158.00"), (date(2025, 2, 19), "154.00")]
    )
    div = CashDividend(ex_date=date(2025, 2, 19), amount=D("2.25"))
    src = FakePriceSource([PriceHistory(ticker="CBA", source="fake", bars=bars, dividends=(div,))])
    ingest_prices(conn, src, ["CBA"], date(2025, 1, 1), date(2025, 3, 31), now=T0)


def test_franked_dividend_fixture(conn: duckdb.DuckDBPyConnection) -> None:
    _cba_with_dividend(conn)
    recorded = T0 + timedelta(hours=1)
    record_franking(conn, "CBA", date(2025, 2, 19), D("1"), now=recorded)
    [div] = get_dividends(conn, ["CBA"], date(2025, 1, 1), date(2025, 12, 31), recorded)
    assert div.amount == D("2.25")
    assert div.franking_pct == D("1")
    assert div.currency == "AUD"
    assert div.published_at == datetime(2025, 2, 19, tzinfo=SYDNEY)


def test_franking_hidden_until_recorded(conn: duckdb.DuckDBPyConnection) -> None:
    _cba_with_dividend(conn)
    recorded = T0 + timedelta(hours=1)
    record_franking(conn, "CBA", date(2025, 2, 19), D("0.7"), now=recorded)
    [div] = get_dividends(
        conn, ["CBA"], date(2025, 1, 1), date(2025, 12, 31), recorded - timedelta(seconds=1)
    )
    assert div.amount == D("2.25")
    assert div.franking_pct is None


def test_dividend_not_published_is_hidden(conn: duckdb.DuckDBPyConnection) -> None:
    _cba_with_dividend(conn)
    before_ex = datetime(2025, 2, 18, 20, tzinfo=SYDNEY)
    assert get_dividends(conn, ["CBA"], date(2025, 1, 1), date(2025, 12, 31), before_ex) == []


def test_price_reingestion_keeps_recorded_franking(conn: duckdb.DuckDBPyConnection) -> None:
    _cba_with_dividend(conn)
    record_franking(conn, "CBA", date(2025, 2, 19), D("1"), now=T0)
    _cba_with_dividend(conn)
    [div] = get_dividends(conn, ["CBA"], date(2025, 1, 1), date(2025, 12, 31), T0)
    assert div.franking_pct == D("1")


def test_record_franking_validation(conn: duckdb.DuckDBPyConnection) -> None:
    _cba_with_dividend(conn)
    with pytest.raises(ValueError, match="between 0 and 1"):
        record_franking(conn, "CBA", date(2025, 2, 19), D("1.2"), now=T0)
    with pytest.raises(KeyError):
        record_franking(conn, "CBA", date(2025, 2, 20), D("1"), now=T0)


def test_get_dividends_argument_checks(conn: duckdb.DuckDBPyConnection) -> None:
    assert get_dividends(conn, [], date(2025, 1, 1), date(2025, 2, 1), T0) == []
    with pytest.raises(ValueError, match="start"):
        get_dividends(conn, ["CBA"], date(2025, 2, 1), date(2025, 1, 1), T0)
    with pytest.raises(ValueError, match="timezone-aware"):
        get_dividends(conn, ["CBA"], date(2025, 1, 1), date(2025, 2, 1), datetime(2025, 1, 1))  # noqa: DTZ001


# ---------------------------------------------------------------- sectors


def test_sector_snapshot(conn: duckdb.DuckDBPyConnection) -> None:
    report = ingest_sectors(conn, parse_company_list(COMPANY_CSV), now=T0)
    assert report.inserted == 3
    assert set(report.skipped) == {"TCF", "NEW"}
    got = get_sectors(conn, ["BHP", "CBA", "WES", "TCF"], T0)
    assert {t: s.sector for t, s in got.items()} == {
        "BHP": "Materials",
        "CBA": "Financials",
        "WES": "Consumer Discretionary",
    }
    assert got["CBA"].industry_group == "Banks"
    assert got["CBA"].effective_from == date(2026, 12, 13)  # T0 in Sydney
    assert got["CBA"].source == "asx"


def test_sector_change_fixture(conn: duckdb.DuckDBPyConnection) -> None:
    """A ticker reclassified from Consumer Staples to Consumer Discretionary."""
    t1 = datetime(2024, 1, 2, 9, tzinfo=UTC)
    t2 = datetime(2025, 7, 1, 9, tzinfo=UTC)
    ingest_sectors(
        conn,
        [ListedCompany(code="WES", name="W", industry_group="Food & Staples Retailing")],
        now=t1,
    )
    report = ingest_sectors(
        conn,
        [
            ListedCompany(
                code="WES", name="W", industry_group="Consumer Discretionary Distribution & Retail"
            )
        ],
        now=t2,
    )
    assert report.updated == 1

    def sector_at(at: datetime) -> str | None:
        s = get_sectors(conn, ["WES"], at).get("WES")
        return s.sector if s else None

    assert sector_at(t1 - timedelta(days=1)) is None  # before the first snapshot
    assert sector_at(datetime(2024, 6, 30, tzinfo=UTC)) == "Consumer Staples"
    assert sector_at(datetime(2025, 6, 30, 9, tzinfo=UTC)) == "Consumer Staples"
    assert sector_at(t2) == "Consumer Discretionary"
    rows = conn.execute(
        "SELECT sector, effective_from, effective_to FROM sectors ORDER BY effective_from"
    ).fetchall()
    assert rows == [
        ("Consumer Staples", date(2024, 1, 2), date(2025, 6, 30)),
        ("Consumer Discretionary", date(2025, 7, 1), None),
    ]


def test_sector_change_is_not_visible_before_it_was_recorded(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    t1 = datetime(2024, 1, 2, 9, tzinfo=UTC)
    ingest_sectors(conn, [ListedCompany(code="X", name="X", industry_group="Banks")], now=t1)
    # Recorded late (on 1 March) but backdated to take effect on 1 February.
    late = datetime(2024, 3, 1, 9, tzinfo=UTC)
    ingest_sectors(
        conn,
        [ListedCompany(code="X", name="X", industry_group="Insurance")],
        now=late,
        effective_from=date(2024, 2, 1),
    )
    mid_feb = datetime(2024, 2, 15, tzinfo=UTC)
    assert get_sectors(conn, ["X"], mid_feb)["X"].industry_group == "Banks"
    assert get_sectors(conn, ["X"], late)["X"].industry_group == "Insurance"


def test_resnapshot_is_idempotent(conn: duckdb.DuckDBPyConnection) -> None:
    companies = parse_company_list(COMPANY_CSV)
    ingest_sectors(conn, companies, now=T0)
    before = conn.execute("SELECT * FROM sectors ORDER BY ALL").fetchall()
    report = ingest_sectors(conn, companies, now=T0 + timedelta(days=30))
    assert (report.inserted, report.updated, report.unchanged) == (0, 0, 3)
    assert conn.execute("SELECT * FROM sectors ORDER BY ALL").fetchall() == before


def test_same_day_change_updates_in_place(conn: duckdb.DuckDBPyConnection) -> None:
    ingest_sectors(conn, [ListedCompany(code="X", name="X", industry_group="Banks")], now=T0)
    later = T0 + timedelta(hours=1)
    ingest_sectors(conn, [ListedCompany(code="X", name="X", industry_group="Insurance")], now=later)
    rows = conn.execute("SELECT industry_group, recorded_at FROM sectors").fetchall()
    assert rows == [("Insurance", later)]


def test_get_sectors_argument_checks(conn: duckdb.DuckDBPyConnection) -> None:
    assert get_sectors(conn, [], T0) == {}
    with pytest.raises(ValueError, match="timezone-aware"):
        get_sectors(conn, ["X"], datetime(2025, 1, 1))  # noqa: DTZ001


# ---------------------------------------------------------------- command


def test_reference_command(tmp_path: Path) -> None:
    src = AsxReferenceSource(lambda url: DELISTED_JSON if "delisted" in url else COMPANY_CSV)
    db = tmp_path / "t.duckdb"
    assert reference.main(["--db", str(db)], source=src) == 0
    with duckdb.connect(str(db)) as c:
        assert c.execute("SELECT count(*) FROM delistings").fetchone() == (2,)
        assert c.execute("SELECT count(*) FROM sectors").fetchone() == (3,)
    assert reference.main(["--db", str(db), "--only", "sectors"], source=src) == 0


def test_reference_command_reports_source_failure(tmp_path: Path) -> None:
    def broken(url: str) -> str:
        raise SourceError("down")

    code = reference.main(["--db", str(tmp_path / "t.duckdb")], source=AsxReferenceSource(broken))
    assert code == 1
