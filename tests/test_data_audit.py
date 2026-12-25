"""History-wide data audit and manual price corrections (issue #46)."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import pytest
from pydantic import ValidationError

from config.settings import Settings
from trader.data import audit
from trader.data.accessors import get_dividends, get_prices
from trader.data.audit import explains_move, on_grid, run_audit
from trader.data.correct import main as correct_main
from trader.data.corrections import correction_note, in_force, record_correction
from trader.data.ingest_prices import apply_corrections, ingest_prices
from trader.data.sources import FakePriceSource, PriceHistory, SourceBar, Split
from trader.data.sources.base import CashDividend
from trader.data.store import connect, migrate
from trader.schemas import CorrectionTarget, PriceCorrection

D = Decimal
SYDNEY = ZoneInfo("Australia/Sydney")
INGEST = datetime(2026, 12, 1, tzinfo=UTC)
LATER = datetime(2026, 12, 16, tzinfo=UTC)
S = Settings()


def weekdays(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = weekdays(date(2025, 2, 10), 8)  # Mon 10 Feb .. Wed 19 Feb 2025


def bar(d: date, close: str, volume: int = 1_000_000) -> SourceBar:
    c = D(close)
    return SourceBar(date=d, open=c, high=c, low=c, close=c, volume=volume)


def sun_history() -> PriceHistory:
    """The SUN pattern from the dry run: a 0.8511 consolidation reported on 17 Feb with
    a zero-volume phantom bar, then the real post-event price, and the A$3 capital
    return missing."""
    closes = ["20.62", "19.68", "19.96", "20.10", "20.00", "23.452", "18.91", "19.24"]
    vols = [1_000_000] * 8
    vols[5] = 0
    return PriceHistory(
        ticker="SUN",
        source="fake",
        bars=tuple(bar(d, c, v) for d, c, v in zip(DAYS, closes, vols, strict=True)),
        splits=(Split(ex_date=DAYS[5], ratio=D("0.8511")),),
    )


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = connect(Path(":memory:"))
    migrate(c)
    yield c
    c.close()


def correction(
    target: str,
    d: date,
    *,
    field: str | None = None,
    value: str | None = None,
    delete: bool = False,
    vendor: bool = True,
    at: datetime = LATER,
    ticker: str = "SUN",
    cid: str | None = None,
) -> PriceCorrection:
    return PriceCorrection(
        correction_id=cid or f"{ticker}-{target}-{d}-{field}-{at.isoformat()}",
        ticker=ticker,
        date=d,
        target=CorrectionTarget(target),
        field=field,
        value=D(value) if value is not None else None,
        is_delete=delete,
        reason="Vendor error found by the data audit.",
        vendor_error=vendor,
        author="test",
        recorded_at=at,
    )


def available(d: date) -> datetime:
    return datetime.combine(d, time(17), tzinfo=SYDNEY)


def ingest(conn: duckdb.DuckDBPyConnection, history: PriceHistory | None = None):  # type: ignore[no-untyped-def]
    src = FakePriceSource([history or sun_history()])
    return ingest_prices(conn, src, ["SUN"], DAYS[0], DAYS[-1], now=INGEST)


# ---------------------------------------------------------------- correction contract


def test_correction_shape_is_validated() -> None:
    with pytest.raises(ValidationError):
        correction("bar", DAYS[0], field="ratio", value="1")  # wrong field for a bar
    with pytest.raises(ValidationError):
        correction("bar", DAYS[0], field="close")  # no value
    with pytest.raises(ValidationError):
        correction("bar", DAYS[0], field="close", value="1", delete=True)
    with pytest.raises(ValidationError):
        correction("bar", DAYS[0], field="close", value="0")
    with pytest.raises(ValidationError):
        correction("bar", DAYS[0], field="volume", value="1.5")
    assert correction("bar", DAYS[0], field="volume", value="0").value == 0
    assert correction("split", DAYS[0], delete=True).is_delete


def test_latest_correction_wins_and_delete_supersedes_older_values() -> None:
    t1, t2, t3 = (LATER + timedelta(hours=h) for h in (1, 2, 3))
    items = [
        correction("bar", DAYS[0], field="close", value="10", at=t1),
        correction("bar", DAYS[0], field="close", value="11", at=t2),
        correction("bar", DAYS[0], field="volume", value="5", at=t1),
    ]
    chosen = in_force(items)
    assert [(c.field, c.value) for c in chosen] == [("close", D(11)), ("volume", D(5))]
    deleted = in_force([*items, correction("bar", DAYS[0], delete=True, at=t3)])
    assert [c.is_delete for c in deleted] == [True]
    revived = in_force(
        [
            *items,
            correction("bar", DAYS[0], delete=True, at=t2),
            correction("bar", DAYS[0], field="close", value="12", at=t3),
        ]
    )
    assert [(c.field, c.value) for c in revived] == [("close", D(12))]


# ---------------------------------------------------------------- applying corrections


def test_vendor_error_correction_keeps_original_availability(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    ingest(conn)
    record_correction(conn, correction("bar", DAYS[5], delete=True))
    record_correction(conn, correction("dividend", DAYS[5], field="amount", value="3.00"))
    report = apply_corrections(conn, now=LATER)
    assert report.ok and report.adjusted_tickers == ["SUN"] and report.rows_deleted == 1
    # Option (a): a backtest dated before the correction sees the corrected history.
    as_of = available(DAYS[-1])
    bars = get_prices(conn, ["SUN"], DAYS[0], DAYS[-1], as_of)
    assert DAYS[5] not in [b.date for b in bars]
    (div,) = get_dividends(conn, ["SUN"], DAYS[0], DAYS[-1], as_of)
    assert div.amount == D("3.00") and div.published_at <= as_of
    adj = {
        b.date: b.close for b in get_prices(conn, ["SUN"], DAYS[0], DAYS[-1], as_of, adjusted=True)
    }
    # The false -19% move is gone once the capital return is a dividend.
    move = adj[DAYS[6]] / adj[DAYS[4]] - 1
    # 20.00 -> 18.91 is about -5% after the consolidation and the capital return,
    # instead of -19.5% with the split alone.
    assert abs(move) < D("0.06")


def test_corrections_survive_reingestion_without_churn(conn: duckdb.DuckDBPyConnection) -> None:
    ingest(conn)
    record_correction(conn, correction("bar", DAYS[5], delete=True))
    record_correction(conn, correction("bar", DAYS[2], field="close", value="19.95"))
    apply_corrections(conn, now=LATER)
    again = ingest(conn)
    assert (again.bars_inserted, again.bars_updated, again.rows_deleted) == (0, 0, 0)
    assert again.adjusted_tickers == []
    rows = dict(conn.execute("SELECT date, close FROM prices_raw WHERE ticker = 'SUN'").fetchall())
    assert DAYS[5] not in rows and rows[DAYS[2]] == D("19.95")
    assert apply_corrections(conn, now=LATER).adjusted_tickers == []  # idempotent


def test_corrections_apply_on_first_ingestion(conn: duckdb.DuckDBPyConnection) -> None:
    record_correction(conn, correction("bar", DAYS[2], field="close", value="19.95"))
    ingest(conn)
    (row,) = conn.execute(
        "SELECT close, available_at FROM prices_raw WHERE ticker = 'SUN' AND date = ?", [DAYS[2]]
    ).fetchall()
    assert row[0] == D("19.95") and row[1] == available(DAYS[2])


def test_non_vendor_correction_is_known_from_recorded_at(conn: duckdb.DuckDBPyConnection) -> None:
    ingest(conn)
    record_correction(conn, correction("bar", DAYS[2], field="close", value="19.95", vendor=False))
    apply_corrections(conn, now=LATER)
    before = get_prices(conn, ["SUN"], DAYS[0], DAYS[-1], LATER - timedelta(seconds=1))
    assert DAYS[2] not in [b.date for b in before]
    after = get_prices(conn, ["SUN"], DAYS[2], DAYS[2], LATER)
    assert after[0].close == D("19.95")


def test_split_correction_changes_ratio(conn: duckdb.DuckDBPyConnection) -> None:
    ingest(conn)
    record_correction(conn, correction("split", DAYS[5], delete=True))
    apply_corrections(conn, now=LATER)
    assert conn.execute("SELECT count(*) FROM corporate_actions").fetchone() == (0,)
    again = ingest(conn)
    assert again.actions_inserted == 0  # the vendor's split stays deleted
    record_correction(
        conn, correction("split", DAYS[5], field="ratio", value="0.85", at=LATER + timedelta(1))
    )
    apply_corrections(conn, now=LATER)
    assert conn.execute("SELECT ratio, published_at FROM corporate_actions").fetchone() == (
        D("0.85"),
        datetime.combine(DAYS[5], time(0), tzinfo=SYDNEY),
    )


def test_correction_note() -> None:
    c = connect(Path(":memory:"))
    migrate(c)
    assert correction_note(c, ["SUN"], DAYS[0], DAYS[-1]) is None
    record_correction(c, correction("bar", DAYS[5], delete=True))
    note = correction_note(c, ["SUN", "BHP"], DAYS[0], DAYS[-1])
    assert note is not None and "1 manual price corrections" in note and "SUN" in note
    assert correction_note(c, ["SUN"], DAYS[6], DAYS[-1]) is None


def test_correction_command(tmp_path: Path) -> None:
    db = tmp_path / "t.duckdb"
    c = connect(db)
    migrate(c)
    ingest(c)
    c.close()
    code = correct_main(
        [
            "SUN",
            DAYS[5].isoformat(),
            "bar",
            "--delete",
            "--reason",
            "Zero-volume phantom bar on the ex-date",
            "--author",
            "test",
            "--db",
            str(db),
        ]
    )
    assert code == 0
    c = connect(db)
    assert c.execute("SELECT count(*) FROM price_corrections").fetchone() == (1,)
    assert c.execute("SELECT count(*) FROM prices_raw WHERE date = ?", [DAYS[5]]).fetchone() == (0,)
    c.close()
    bad = correct_main(
        [
            "SUN",
            DAYS[5].isoformat(),
            "bar",
            "--reason",
            "too short",
            "--author",
            "t",
            "--db",
            str(db),
        ]
    )
    assert bad == 2


# ---------------------------------------------------------------- audit checks


def test_explains_move_and_grid() -> None:
    assert explains_move(D("10"), D("2.5"), D(4), 0.05)
    assert explains_move(D("20.00"), D("23.452"), D("0.8511"), 0.05)  # consolidation
    assert not explains_move(D("20.00"), D("18.91"), D("0.8511"), 0.05)  # -19% after
    assert on_grid(D("31.96")) and on_grid(D("31.959999")) and on_grid(D("1.995"))
    assert not on_grid(D("32.836586")) and not on_grid(D("1.993"))


def checks(conn: duckdb.DuckDBPyConnection) -> dict[str, list[audit.Finding]]:
    out: dict[str, list[audit.Finding]] = {}
    for f in run_audit(conn, settings=S):
        out.setdefault(f.check, []).append(f)
    return out


def test_audit_finds_the_sun_pattern(conn: duckdb.DuckDBPyConnection) -> None:
    ingest(conn)
    found = checks(conn)
    (zero,) = found["zero_volume_action_bar"]
    assert zero.start == DAYS[5] and zero.severity is audit.Severity.HIGH
    # The placeholder (23.452) matches the ratio; the first traded bar (18.91) does not.
    (mismatch,) = found["action_mismatch"]
    assert mismatch.start == DAYS[5] and "-5.4%" in mismatch.detail  # 18.91 / 20.00
    # 0.8511 is inside (0.8, 1.0); SUN did pair it with a capital return
    assert [f.start for f in found["fractional_split"]] == [DAYS[5]]
    # -19.4% adjusted is under the 25% default, so only a lower threshold flags it
    strict = run_audit(conn, settings=Settings(audit_max_adj_move=0.15))
    (adj,) = [f for f in strict if f.check == "adjusted_move"]
    assert adj.start == DAYS[6] and "-19.4%" in adj.detail


def test_audit_off_grid_fractional_mismatch_sub_cent_and_stale(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    days = weekdays(date(2013, 11, 4), 12)
    wes = [
        bar(d, c)
        for d, c in zip(
            days[:6], ["30.8012", "30.9435", "30.9578", "31.2353", "31.43", "31.29"], strict=True
        )
    ]
    pls = [bar(d, "0.0074", 0) for d in days]
    histories = [
        PriceHistory(
            ticker="WES",
            source="fake",
            bars=tuple(wes),
            splits=(Split(ex_date=days[3], ratio=D("0.9876")),),
        ),
        PriceHistory(ticker="PLS", source="fake", bars=tuple(pls)),
        PriceHistory(
            ticker="MQG",
            source="fake",
            bars=(bar(days[0], "48.45"), bar(days[1], "40.00")),
            splits=(Split(ex_date=days[1], ratio=D("0.9438")),),
        ),
    ]
    ingest_prices(
        conn, FakePriceSource(histories), ["WES", "PLS", "MQG"], days[0], days[-1], now=INGEST
    )
    found = checks(conn)
    (grid,) = [f for f in found["off_grid"] if f.ticker == "WES"]
    assert (grid.start, grid.end) == (days[0], days[3]) and "4 closes" in grid.detail
    assert {f.ticker for f in found["fractional_split"]} == {"WES", "MQG"}
    assert [f.ticker for f in found["action_mismatch"]] == ["MQG"]  # -17% vs +6% expected
    (sub,) = found["sub_cent"]
    assert sub.ticker == "PLS" and "12 closes" in sub.detail
    (stale,) = found["stale_run"]
    assert stale.ticker == "PLS"
    assert run_audit(conn, ["WES"], settings=S) == [
        f for f in run_audit(conn, settings=S) if f.ticker == "WES"
    ]


def _digest(conn: duckdb.DuckDBPyConnection) -> str:
    h = hashlib.sha256()
    for table in ("prices_raw", "prices_adj", "corporate_actions", "dividends"):
        h.update(repr(conn.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall()).encode())
    return h.hexdigest()


def test_audit_only_reads(conn: duckdb.DuckDBPyConnection) -> None:
    ingest(conn)
    before = _digest(conn)
    run_audit(conn, settings=S)
    assert _digest(conn) == before


def test_audit_command_writes_report(tmp_path: Path) -> None:
    db = tmp_path / "t.duckdb"
    c = connect(db)
    migrate(c)
    ingest(c)
    c.close()
    out = tmp_path / "audit"
    code = audit.main(["--db", str(db), "--out", str(out)])
    assert code == 1  # high-severity findings
    md = (out / "report.md").read_text()
    assert "zero_volume_action_bar" in md and "trader-price-correction" in md
    lines = (out / "findings.csv").read_text().splitlines()
    assert lines[0] == "ticker,start,end,check,severity,detail" and len(lines) > 1


def test_dividend_correction_needs_no_vendor_row(conn: duckdb.DuckDBPyConnection) -> None:
    ingest(conn)
    record_correction(conn, correction("dividend", DAYS[5], field="amount", value="3.00"))
    apply_corrections(conn, now=LATER)
    assert conn.execute("SELECT amount FROM dividends").fetchone() == (D("3.000000"),)


# ---------------------------------------------------------------- dividends after a demerger


def rescaled_history(factor: str, amounts: list[str]) -> PriceHistory:
    """Prices of A$30.00 to A$30.19 times `factor` (a vendor rescale), then one bar as
    traded, with a dividend every 10 bars."""
    days = weekdays(date(2024, 1, 1), 10 * len(amounts) + 11)
    closes = [(D("30") + D(k % 20) / 100) * D(factor) for k in range(len(days) - 1)]
    return PriceHistory(
        ticker="SUN",
        source="fake",
        bars=(
            *(bar(d, str(c.quantize(D("0.000001")))) for d, c in zip(days, closes, strict=False)),
            bar(days[-1], "21.40"),
        ),
        dividends=tuple(
            CashDividend(ex_date=days[10 * (k + 1)], amount=D(a)) for k, a in enumerate(amounts)
        ),
    )


def dividend_findings(conn: duckdb.DuckDBPyConnection, h: PriceHistory) -> list[audit.Finding]:
    ingest_prices(conn, FakePriceSource([h]), ["SUN"], h.bars[0].date, h.bars[-1].date, now=INGEST)
    return [f for f in run_audit(conn, settings=S) if f.check == "unscaled_dividends"]


def test_dividends_left_as_paid_after_a_demerger_are_flagged(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    h = rescaled_history("0.711673", ["0.95", "0.77", "1.03", "0.0075"])
    (finding,) = dividend_findings(conn, h)
    assert finding.ticker == "SUN" and finding.severity == audit.Severity.HIGH
    assert finding.start == h.dividends[0].ex_date and finding.end == h.dividends[-1].ex_date
    assert "4 of 4" in finding.detail


def test_corrected_dividends_clear_the_finding(conn: duckdb.DuckDBPyConnection) -> None:
    h = rescaled_history("0.711673", ["0.95", "0.77", "1.03"])
    assert dividend_findings(conn, h)
    for v in h.dividends:
        scaled = str((v.amount * D("0.711673")).quantize(D("0.000001")))
        record_correction(conn, correction("dividend", v.ex_date, field="amount", value=scaled))
    for _ in range(2):  # applying again never scales twice
        apply_corrections(conn, ["SUN"], now=LATER)
    assert dividend_findings(conn, h) == []  # and re-ingesting does not undo it
    stored = conn.execute("SELECT amount FROM dividends ORDER BY ex_date").fetchall()
    assert [r[0] for r in stored] == [D("0.676089"), D("0.547988"), D("0.733023")]


def test_rights_issue_dividends_are_not_flagged(conn: duckdb.DuckDBPyConnection) -> None:
    """The vendor scales both prices and dividends for a rights issue."""
    amounts = [
        str((D(a) * D("0.990459")).quantize(D("0.000001"))) for a in ("0.11", "0.10", "0.12")
    ]
    assert dividend_findings(conn, rescaled_history("0.990459", amounts)) == []


def test_as_traded_prices_are_not_flagged(conn: duckdb.DuckDBPyConnection) -> None:
    assert dividend_findings(conn, rescaled_history("1", ["0.95", "0.77", "1.03"])) == []


@pytest.mark.parametrize(
    "amounts",
    [
        pytest.param(["0.808239", "0.877810", "0.213675"], id="foreign-currency"),
        pytest.param(["0.108951", "0.099046", "0.118856"], id="demerger-and-rights-issue"),
    ],
)
def test_known_blind_spots(conn: duckdb.DuckDBPyConnection, amounts: list[str]) -> None:
    """Unscaled amounts that were never round (BHP), or that a rights issue also scaled
    (TAH), cannot be told apart from scaled ones. They need a manual review."""
    assert dividend_findings(conn, rescaled_history("0.136705", amounts)) == []
