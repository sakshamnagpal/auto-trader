"""Price ingestion with corporate-action adjustment (issue #9, FR-DATA-1, FR-DATA-3, FR-DATA-7)."""

from __future__ import annotations

import math
from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import pytest

from config.settings import Settings, get_settings
from trader.data import backfill
from trader.data.adjust import AdjustmentError, adjust
from trader.data.ingest_prices import ingest_prices
from trader.data.sources import (
    CashDividend,
    FakePriceSource,
    PriceHistory,
    PriceSource,
    SourceBar,
    SourceError,
    Split,
)
from trader.data.sources.yahoo import YahooPriceSource, YahooRow, parse_rows, yahoo_symbol
from trader.data.store import connect, migrate

SYDNEY = ZoneInfo("Australia/Sydney")
NOW = datetime(2026, 12, 13, 8, tzinfo=UTC)
D = Decimal


def bar(d: date, close: str, volume: int = 1000, *, o: str | None = None) -> SourceBar:
    c = D(close)
    return SourceBar(date=d, open=D(o) if o else c, high=c, low=c, close=c, volume=volume)


# Known split: Apple's 4-for-1 split, ex-date 31 August 2020. As-traded closes were
# 499.23 on 28 August and 129.04 on 31 August.
AAPL_SPLIT = Split(ex_date=date(2020, 8, 31), ratio=D(4))
AAPL_BARS = (
    SourceBar(
        date=date(2020, 8, 27),
        open=D("508.57"),
        high=D("509.94"),
        low=D("495.33"),
        close=D("500.04"),
        volume=38_888_096,
    ),
    SourceBar(
        date=date(2020, 8, 28),
        open=D("504.05"),
        high=D("505.77"),
        low=D("498.31"),
        close=D("499.23"),
        volume=46_907_479,
    ),
    SourceBar(
        date=date(2020, 8, 31),
        open=D("127.58"),
        high=D("131.00"),
        low=D("126.00"),
        close=D("129.04"),
        volume=225_702_700,
    ),
)


@pytest.fixture(autouse=True)
def _fresh_settings() -> Iterator[None]:
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = connect(Path(":memory:"))
    migrate(c)
    yield c
    c.close()


def table(conn: duckdb.DuckDBPyConnection, name: str) -> list[tuple[object, ...]]:
    return conn.execute(f"SELECT * FROM {name} ORDER BY ALL").fetchall()


# ---------------------------------------------------------------- adjustment


def test_known_split_is_adjusted() -> None:
    adj = adjust(AAPL_BARS, [AAPL_SPLIT])
    by_date = {a.date: a for a in adj}
    assert by_date[date(2020, 8, 28)].close == D("124.807500")
    assert by_date[date(2020, 8, 28)].open == D("126.012500")
    assert by_date[date(2020, 8, 28)].volume == 46_907_479 * 4
    assert by_date[date(2020, 8, 28)].adj_factor == 0.25
    assert by_date[date(2020, 8, 27)].close == D("125.010000")
    # The ex-date bar and later are unchanged.
    assert by_date[date(2020, 8, 31)].close == D("129.04")
    assert by_date[date(2020, 8, 31)].adj_factor == 1.0
    # The split no longer shows as a -74% return.
    ret = by_date[date(2020, 8, 31)].close / by_date[date(2020, 8, 28)].close - 1
    assert abs(ret - D("0.0339")) < D("0.0001")


def test_dividend_adjustment_uses_prior_close() -> None:
    bars = [bar(date(2024, 3, 1), "10.00"), bar(date(2024, 3, 4), "9.60")]
    adj = adjust(bars, dividends=[CashDividend(ex_date=date(2024, 3, 4), amount=D("0.50"))])
    assert adj[0].close == D("9.500000")  # 10 * (1 - 0.5 / 10)
    assert adj[0].adj_factor == pytest.approx(0.95)
    assert adj[0].volume == 1000  # dividends do not change volume
    assert adj[1].close == D("9.60")


def test_split_and_dividend_compound() -> None:
    bars = [bar(date(2024, 1, 2), "40"), bar(date(2024, 1, 3), "10"), bar(date(2024, 1, 4), "9")]
    adj = adjust(
        bars,
        splits=[Split(ex_date=date(2024, 1, 3), ratio=D(4))],
        dividends=[CashDividend(ex_date=date(2024, 1, 4), amount=D("1"))],
    )
    assert [a.close for a in adj] == [D("9.000000"), D("9.000000"), D("9")]
    assert adj[0].adj_factor == pytest.approx(0.25 * 0.9)


def test_consolidation_ratio_below_one() -> None:
    bars = [bar(date(2024, 1, 2), "0.10", volume=10_000), bar(date(2024, 1, 3), "1.00")]
    adj = adjust(bars, splits=[Split(ex_date=date(2024, 1, 3), ratio=D("0.1"))])
    assert adj[0].close == D("1.000000")
    assert adj[0].volume == 1000


def test_events_without_a_prior_bar_are_ignored() -> None:
    bars = [bar(date(2024, 1, 3), "10")]
    adj = adjust(
        bars,
        splits=[Split(ex_date=date(2024, 1, 2), ratio=D(2))],
        dividends=[CashDividend(ex_date=date(2024, 1, 2), amount=D("1"))],
    )
    assert adj[0].close == D("10") and adj[0].adj_factor == 1.0


def test_dividend_not_below_prior_close_is_an_error() -> None:
    bars = [bar(date(2024, 1, 2), "1.00"), bar(date(2024, 1, 3), "1.00")]
    with pytest.raises(AdjustmentError, match="dividend"):
        adjust(bars, dividends=[CashDividend(ex_date=date(2024, 1, 3), amount=D("1.00"))])


def test_duplicate_dates_are_an_error() -> None:
    with pytest.raises(AdjustmentError, match="duplicate"):
        adjust([bar(date(2024, 1, 2), "1"), bar(date(2024, 1, 2), "2")])


# ---------------------------------------------------------------- Yahoo parsing


def yrow(
    d: date, close: float, volume: float = 1000, div: float = 0.0, split: float = 0.0
) -> YahooRow:
    return YahooRow(d, close, close, close, close, volume, div, split)


def test_yahoo_symbol() -> None:
    assert yahoo_symbol("BHP") == "BHP.AX"


def test_parse_rows_undoes_yahoo_split_adjustment() -> None:
    # Yahoo reports pre-split rows already divided by 4, with volume times 4.
    rows = [
        yrow(date(2020, 8, 28), 124.8075, 46_907_479 * 4, div=0.205),
        yrow(date(2020, 8, 31), 129.04, 225_702_700, split=4.0),
    ]
    h = parse_rows("AAPL", rows)
    assert h.ticker == "AAPL" and h.source == "yahoo"
    assert h.splits == (Split(ex_date=date(2020, 8, 31), ratio=D("4.0")),)
    assert h.bars[0].close == D("499.230000")
    assert h.bars[0].volume == 46_907_479
    assert h.bars[1].close == D("129.040000")
    assert h.dividends == (CashDividend(ex_date=date(2020, 8, 28), amount=D("0.820000")),)
    # Adjusting the reconstructed raw series gives back Yahoo's split-adjusted close.
    assert adjust(h.bars, h.splits)[0].close == D("124.807500")


def test_parse_rows_skips_rows_without_prices() -> None:
    rows = [
        yrow(date(2024, 1, 2), 10.0),
        YahooRow(date(2024, 1, 3), math.nan, math.nan, math.nan, math.nan, math.nan, 0.5, 0.0),
        yrow(date(2024, 1, 4), 10.0, volume=math.nan),
    ]
    h = parse_rows("BHP", rows)
    assert [b.date for b in h.bars] == [date(2024, 1, 2), date(2024, 1, 4)]
    assert h.bars[1].volume == 0
    assert h.dividends == (CashDividend(ex_date=date(2024, 1, 3), amount=D("0.5")),)


def test_parse_rows_ignores_split_ratio_of_one() -> None:
    assert parse_rows("BHP", [yrow(date(2024, 1, 2), 1.0, split=1.0)]).splits == ()


# ---------------------------------------------------------------- Yahoo client


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


class ScriptedDownloader:
    """Raises the queued errors, then returns rows."""

    def __init__(self, rows: Sequence[YahooRow], errors: Sequence[Exception] = ()) -> None:
        self.rows = list(rows)
        self.errors = list(errors)
        self.calls: list[tuple[str, date, date]] = []

    def __call__(self, symbol: str, start: date, end: date) -> list[YahooRow]:
        self.calls.append((symbol, start, end))
        if self.errors:
            raise self.errors.pop(0)
        return self.rows


ROWS = [yrow(date(2024, 1, 2), 10.0), yrow(date(2024, 1, 3), 10.5)]


def yahoo(tmp_path: Path, dl: ScriptedDownloader, clk: FakeClock, **kw: object) -> YahooPriceSource:
    return YahooPriceSource(
        cache_dir=tmp_path / "cache",
        min_interval_seconds=kw.get("min_interval", 1.0),  # type: ignore[arg-type]
        max_retries=kw.get("max_retries", 3),  # type: ignore[arg-type]
        backoff_seconds=2.0,
        downloader=dl,
        sleep=clk.sleep,
        clock=clk.clock,
    )


def test_yahoo_fetch_requests_ax_symbol(tmp_path: Path) -> None:
    dl, clk = ScriptedDownloader(ROWS), FakeClock()
    h = yahoo(tmp_path, dl, clk).fetch("BHP", date(2024, 1, 1), date(2024, 1, 31))
    assert dl.calls == [("BHP.AX", date(2024, 1, 1), date(2024, 1, 31))]
    assert [b.close for b in h.bars] == [D("10.0"), D("10.5")]


def test_yahoo_throttles_between_requests(tmp_path: Path) -> None:
    dl, clk = ScriptedDownloader(ROWS), FakeClock()
    src = yahoo(tmp_path, dl, clk, min_interval=1.5)
    src.fetch("BHP", date(2024, 1, 1), date(2024, 1, 31))
    clk.t += 0.5
    src.fetch("CBA", date(2024, 1, 1), date(2024, 1, 31))
    assert clk.sleeps == [pytest.approx(1.0)]


def test_yahoo_retries_with_backoff(tmp_path: Path) -> None:
    dl = ScriptedDownloader(ROWS, errors=[RuntimeError("429"), RuntimeError("429")])
    clk = FakeClock()
    h = yahoo(tmp_path, dl, clk, min_interval=0.0).fetch("BHP", date(2024, 1, 1), date(2024, 1, 31))
    assert len(dl.calls) == 3
    assert clk.sleeps == [2.0, 4.0]
    assert len(h.bars) == 2


def test_yahoo_gives_up_after_max_retries(tmp_path: Path) -> None:
    dl = ScriptedDownloader(ROWS, errors=[RuntimeError("429")] * 3)
    src = yahoo(tmp_path, dl, FakeClock(), min_interval=0.0, max_retries=2)
    with pytest.raises(SourceError, match="3 attempts"):
        src.fetch("BHP", date(2024, 1, 1), date(2024, 1, 31))
    assert len(dl.calls) == 3


def test_yahoo_uses_parquet_cache(tmp_path: Path) -> None:
    clk = FakeClock()
    first = ScriptedDownloader(ROWS)
    h1 = yahoo(tmp_path, first, clk).fetch("BHP", date(2024, 1, 1), date(2024, 1, 31))
    assert list((tmp_path / "cache" / "BHP").glob("*.parquet"))
    second = ScriptedDownloader([], errors=[AssertionError("network used")])
    h2 = yahoo(tmp_path, second, clk).fetch("BHP", date(2024, 1, 1), date(2024, 1, 31))
    assert second.calls == []
    assert h1 == h2


def test_yahoo_empty_response_is_an_error_and_not_cached(tmp_path: Path) -> None:
    dl = ScriptedDownloader([])
    with pytest.raises(SourceError, match="no data"):
        yahoo(tmp_path, dl, FakeClock()).fetch("XXX", date(2024, 1, 1), date(2024, 1, 31))
    assert not (tmp_path / "cache" / "XXX").exists()


def test_yahoo_rejects_inverted_range(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="start"):
        yahoo(tmp_path, ScriptedDownloader(ROWS), FakeClock()).fetch(
            "BHP", date(2024, 2, 1), date(2024, 1, 1)
        )


# ---------------------------------------------------------------- fake source


def test_fake_source_satisfies_protocol_and_filters_range() -> None:
    src: PriceSource = FakePriceSource(
        [PriceHistory(ticker="AAPL", source="x", bars=AAPL_BARS, splits=(AAPL_SPLIT,))]
    )
    h = src.fetch("AAPL", date(2020, 8, 28), date(2020, 8, 28))
    assert [b.date for b in h.bars] == [date(2020, 8, 28)]
    assert h.splits == ()
    with pytest.raises(SourceError):
        src.fetch("NOPE", date(2020, 1, 1), date(2020, 12, 31))


# ---------------------------------------------------------------- ingestion


def aapl_source() -> FakePriceSource:
    return FakePriceSource(
        [PriceHistory(ticker="AAPL", source="fake", bars=AAPL_BARS, splits=(AAPL_SPLIT,))]
    )


START, END = date(2020, 8, 1), date(2020, 9, 30)


def test_ingest_writes_raw_actions_and_adjusted(conn: duckdb.DuckDBPyConnection) -> None:
    report = ingest_prices(conn, aapl_source(), ["AAPL"], START, END, now=NOW)
    assert report.ok
    assert report.bars_inserted == 3 and report.actions_inserted == 1
    assert report.adjusted_tickers == ["AAPL"]

    raw = conn.execute(
        "SELECT close, source, available_at, ingested_at FROM prices_raw WHERE date = '2020-08-28'"
    ).fetchone()
    assert raw is not None
    assert raw[0] == D("499.23") and raw[1] == "fake" and raw[3] == NOW
    assert raw[2] == datetime(2020, 8, 28, 17, tzinfo=SYDNEY)

    split = conn.execute(
        "SELECT action_type, ratio, published_at FROM corporate_actions"
    ).fetchone()
    assert split == ("split", D(4), datetime(2020, 8, 31, tzinfo=SYDNEY))

    adj = conn.execute(
        "SELECT date, close, volume, adj_factor, available_at FROM prices_adj ORDER BY date"
    ).fetchall()
    assert [(r[0], r[1], r[2], r[3]) for r in adj] == [
        (date(2020, 8, 27), D("125.010000"), 38_888_096 * 4, 0.25),
        (date(2020, 8, 28), D("124.807500"), 46_907_479 * 4, 0.25),
        (date(2020, 8, 31), D("129.040000"), 225_702_700, 1.0),
    ]
    assert adj[1][4] == raw[2]  # adjusted rows inherit raw availability


def test_available_time_comes_from_settings(
    conn: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRICE_AVAILABLE_TIME", "16:30")
    ingest_prices(conn, aapl_source(), ["AAPL"], START, END, now=NOW)
    got = conn.execute("SELECT available_at FROM prices_raw WHERE date = '2020-08-28'").fetchone()
    assert got == (datetime(2020, 8, 28, 16, 30, tzinfo=SYDNEY),)


def test_rerunning_is_idempotent(conn: duckdb.DuckDBPyConnection) -> None:
    ingest_prices(conn, aapl_source(), ["AAPL"], START, END, now=NOW)
    before = {t: table(conn, t) for t in ("prices_raw", "prices_adj", "corporate_actions")}
    later = NOW + timedelta(days=1)
    report = ingest_prices(conn, aapl_source(), ["AAPL"], START, END, now=later)
    assert report.ok
    assert (report.bars_inserted, report.bars_updated) == (0, 0)
    assert (report.actions_inserted, report.actions_updated) == (0, 0)
    assert report.adjusted_tickers == []
    assert {t: table(conn, t) for t in before} == before


def test_rerunning_a_single_day_is_idempotent(conn: duckdb.DuckDBPyConnection) -> None:
    ingest_prices(conn, aapl_source(), ["AAPL"], START, END, now=NOW)
    before = table(conn, "prices_raw"), table(conn, "prices_adj")
    day = date(2020, 8, 28)
    report = ingest_prices(conn, aapl_source(), ["AAPL"], day, day, now=NOW + timedelta(hours=1))
    assert report.bars_inserted == report.bars_updated == 0
    assert (table(conn, "prices_raw"), table(conn, "prices_adj")) == before


def test_new_day_extends_series_without_touching_old_rows(conn: duckdb.DuckDBPyConnection) -> None:
    src = aapl_source()
    ingest_prices(conn, src, ["AAPL"], START, date(2020, 8, 28), now=NOW)
    old = conn.execute("SELECT * FROM prices_raw ORDER BY date").fetchall()
    later = NOW + timedelta(days=1)
    report = ingest_prices(conn, src, ["AAPL"], date(2020, 8, 31), date(2020, 8, 31), now=later)
    assert report.bars_inserted == 1 and report.actions_inserted == 1
    assert conn.execute("SELECT * FROM prices_raw ORDER BY date").fetchall()[:2] == old
    # The new split rescales the history in prices_adj.
    got = conn.execute("SELECT close FROM prices_adj WHERE date = '2020-08-28'").fetchone()
    assert got == (D("124.807500"),)


def test_correction_is_restamped_with_ingestion_time(conn: duckdb.DuckDBPyConnection) -> None:
    src = aapl_source()
    ingest_prices(conn, src, ["AAPL"], START, END, now=NOW)
    corrected = (AAPL_BARS[0], bar(date(2020, 8, 28), "499.50"), AAPL_BARS[2])
    src.set_history(
        PriceHistory(ticker="AAPL", source="fake", bars=corrected, splits=(AAPL_SPLIT,))
    )
    later = NOW + timedelta(days=3)
    report = ingest_prices(conn, src, ["AAPL"], START, END, now=later)
    assert report.bars_updated == 1 and report.bars_inserted == 0
    row = conn.execute(
        "SELECT close, available_at, ingested_at FROM prices_raw WHERE date = '2020-08-28'"
    ).fetchone()
    assert row == (D("499.50"), later, later)
    adj = conn.execute(
        "SELECT close, available_at FROM prices_adj WHERE date = '2020-08-28'"
    ).fetchone()
    assert adj == (D("124.875000"), later)


def test_dividend_upsert_keeps_franking(conn: duckdb.DuckDBPyConnection) -> None:
    bars = (bar(date(2024, 3, 1), "10.00"), bar(date(2024, 3, 4), "9.60"))
    div = CashDividend(ex_date=date(2024, 3, 4), amount=D("0.50"))
    src = FakePriceSource([PriceHistory(ticker="CBA", source="fake", bars=bars, dividends=(div,))])
    ingest_prices(conn, src, ["CBA"], date(2024, 1, 1), date(2024, 3, 31), now=NOW)
    conn.execute("UPDATE dividends SET franking_pct = 1.0")
    report = ingest_prices(conn, src, ["CBA"], date(2024, 1, 1), date(2024, 3, 31), now=NOW)
    assert report.actions_updated == 0
    assert conn.execute("SELECT amount, currency, franking_pct FROM dividends").fetchone() == (
        D("0.50"),
        "AUD",
        D("1.0"),
    )
    assert conn.execute("SELECT close FROM prices_adj WHERE date = '2024-03-01'").fetchone() == (
        D("9.500000"),
    )


def test_one_failing_ticker_does_not_stop_the_rest(conn: duckdb.DuckDBPyConnection) -> None:
    src = FakePriceSource(
        [PriceHistory(ticker="AAPL", source="fake", bars=AAPL_BARS)], failing=["BAD"]
    )
    report = ingest_prices(conn, src, ["BAD", "AAPL", "MISSING"], START, END, now=NOW)
    assert set(report.failures) == {"BAD", "MISSING"}
    assert not report.ok
    assert report.tickers == 3
    assert conn.execute("SELECT count(*) FROM prices_raw").fetchone() == (3,)


def test_store_failure_rolls_back_that_ticker(conn: duckdb.DuckDBPyConnection) -> None:
    bars = (bar(date(2024, 3, 1), "1.00"), bar(date(2024, 3, 4), "1.00"))
    bad_div = CashDividend(ex_date=date(2024, 3, 4), amount=D("2.00"))  # above prior close
    src = FakePriceSource(
        [
            PriceHistory(ticker="BAD", source="fake", bars=bars, dividends=(bad_div,)),
            PriceHistory(ticker="AAPL", source="fake", bars=AAPL_BARS),
        ]
    )
    report = ingest_prices(
        conn, src, ["BAD", "AAPL"], date(2020, 1, 1), date(2024, 12, 31), now=NOW
    )
    assert "dividend" in report.failures["BAD"]
    assert conn.execute("SELECT DISTINCT ticker FROM prices_raw").fetchall() == [("AAPL",)]
    assert conn.execute("SELECT count(*) FROM dividends").fetchone() == (0,)


def test_ingest_rejects_naive_now_and_inverted_range(conn: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        ingest_prices(conn, aapl_source(), ["AAPL"], START, END, now=datetime(2026, 1, 1))  # noqa: DTZ001
    with pytest.raises(ValueError, match="start"):
        ingest_prices(conn, aapl_source(), ["AAPL"], END, START, now=NOW)


# ---------------------------------------------------------------- backfill command


def test_history_years_default_and_minimum(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings().price_history_years == 15
    monkeypatch.setenv("PRICE_HISTORY_YEARS", "9")
    with pytest.raises(ValueError, match="greater than or equal to 10"):
        Settings()


def test_backfill_start() -> None:
    assert backfill.backfill_start(date(2026, 12, 12), 15) == date(2011, 12, 12)
    assert backfill.backfill_start(date(2024, 2, 29), 10) == date(2014, 2, 28)


def test_read_tickers(tmp_path: Path) -> None:
    f = tmp_path / "t.txt"
    f.write_text("# ASX\nbhp\nCBA  # bank\n\nBHP\n")
    assert backfill.read_tickers(["csl", "BHP"], f) == ["CSL", "BHP", "CBA"]


def test_backfill_loads_configured_years(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRICE_HISTORY_YEARS", "12")
    src = FakePriceSource([PriceHistory(ticker="AAPL", source="fake", bars=AAPL_BARS)])
    db = tmp_path / "t.duckdb"
    code = backfill.main(["--tickers", "aapl", "--end", "2026-12-12", "--db", str(db)], source=src)
    assert code == 0
    assert src.calls == [("AAPL", date(2014, 12, 12), date(2026, 12, 12))]
    with duckdb.connect(str(db)) as c:
        assert c.execute("SELECT count(*) FROM prices_raw").fetchone() == (3,)


def test_backfill_years_flag_and_minimum(tmp_path: Path) -> None:
    src = FakePriceSource([PriceHistory(ticker="AAPL", source="fake", bars=AAPL_BARS)])
    db = str(tmp_path / "t.duckdb")
    args = ["--tickers", "AAPL", "--end", "2026-12-12", "--db", db]
    assert backfill.main([*args, "--years", "9"], source=src) == 2
    assert backfill.main([*args, "--years", "10"], source=src) == 0
    assert src.calls[-1][1] == date(2016, 12, 12)


def test_backfill_without_tickers_or_with_failures(tmp_path: Path) -> None:
    db = str(tmp_path / "t.duckdb")
    assert backfill.main(["--db", db], source=FakePriceSource()) == 2
    assert backfill.main(["--tickers", "NOPE", "--db", db], source=FakePriceSource()) == 1
