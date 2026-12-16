"""Manual corrections of vendor price data (issue #46).

    record_correction(conn, PriceCorrection(...))
    apply_corrections(conn, ["SUN"])        # in trader.data.ingest_prices

A correction overrides one field of a bar, a split ratio or a dividend amount, or
deletes one of them. Corrections are stored in `price_corrections` and applied on
top of vendor data every time a ticker is ingested, so re-fetching from the
vendor never undoes them. The vendor cache under `data/raw/` is never touched.

Point in time (owner decision on #46, option a): a correction marked
`vendor_error` fixes what the vendor got wrong, so the corrected row keeps its
original availability (a bar's `available_at`, an action's `published_at`) and
research sees the true history. A correction that is not a vendor error is new
information and becomes known at its `recorded_at`.

The rows in force: for each (ticker, date, target), the latest correction wins. A
bar's fields are corrected independently, unless the latest correction for the
bar is a delete.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import duckdb

from trader.data.sources.base import CashDividend, PriceHistory, SourceBar, Split
from trader.schemas import CorrectionTarget, PriceCorrection

MARKET_TZ = ZoneInfo("Australia/Sydney")

_COLUMNS = (
    "correction_id, ticker, date, target, field, value, is_delete, reason, vendor_error, "
    "author, recorded_at"
)


def record_correction(conn: duckdb.DuckDBPyConnection, c: PriceCorrection) -> None:
    conn.execute(
        f"INSERT INTO price_corrections ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            c.correction_id,
            c.ticker,
            c.date,
            c.target.value,
            c.field,
            c.value,
            c.is_delete,
            c.reason,
            c.vendor_error,
            c.author,
            c.recorded_at,
        ],
    )


def corrections(
    conn: duckdb.DuckDBPyConnection, tickers: Sequence[str] | None = None
) -> list[PriceCorrection]:
    """Every recorded correction, oldest first (optionally for `tickers`)."""
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM price_corrections "
        "WHERE ? IS NULL OR list_contains(?, ticker) ORDER BY recorded_at, correction_id",
        [None if tickers is None else list(tickers), None if tickers is None else list(tickers)],
    ).fetchall()
    keys = _COLUMNS.split(", ")
    return [PriceCorrection.model_validate(dict(zip(keys, r, strict=True))) for r in rows]


def corrected_tickers(conn: duckdb.DuckDBPyConnection) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT ticker FROM price_corrections ORDER BY ticker"
        ).fetchall()
    ]


def in_force(items: Sequence[PriceCorrection]) -> list[PriceCorrection]:
    """The corrections that apply: latest per (ticker, date, target, field), and for a
    bar nothing older than its latest delete. Sorted by ticker, date, target, field."""
    latest_delete: dict[tuple[str, date, str], datetime] = {}
    for c in items:
        key = (c.ticker, c.date, c.target.value)
        if c.is_delete and (key not in latest_delete or c.recorded_at >= latest_delete[key]):
            latest_delete[key] = c.recorded_at
    chosen: dict[tuple[str, date, str, str | None], PriceCorrection] = {}
    for c in sorted(items, key=lambda c: (c.recorded_at, c.correction_id)):
        key = (c.ticker, c.date, c.target.value)
        deleted_at = latest_delete.get(key)
        if deleted_at is not None and c.recorded_at < deleted_at:
            continue
        if c.is_delete:
            chosen = {k: v for k, v in chosen.items() if k[:3] != key}
            chosen[(*key, None)] = c
        else:
            chosen.pop((*key, None), None)  # a later value replaces a delete
            chosen[(*key, c.field)] = c
    return sorted(chosen.values(), key=lambda c: (c.ticker, c.date, c.target, c.field or ""))


@dataclass
class Patch:
    """Vendor history with corrections applied, and the stamps corrected rows get."""

    history: PriceHistory
    bar_available: dict[date, datetime] = field(default_factory=dict)
    split_published: dict[date, datetime] = field(default_factory=dict)
    dividend_published: dict[date, datetime] = field(default_factory=dict)
    deleted_bars: set[date] = field(default_factory=set)
    deleted_splits: set[date] = field(default_factory=set)
    deleted_dividends: set[date] = field(default_factory=set)
    applied: int = 0


def _sydney(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=MARKET_TZ)


def _stamp(group: Sequence[PriceCorrection], original: datetime) -> datetime:
    """Original availability if every correction is a vendor error, else the latest
    `recorded_at` of the others (and never earlier than the original)."""
    later = [c.recorded_at for c in group if not c.vendor_error]
    return max([original, *later]) if later else original


def patch_history(
    history: PriceHistory, items: Sequence[PriceCorrection], available_time: time
) -> Patch:
    """Apply the corrections in force for `history.ticker` to vendor `history`."""
    mine = [c for c in in_force(items) if c.ticker == history.ticker]
    patch = Patch(history=history)
    if not mine:
        return patch
    by_bar: dict[date, list[PriceCorrection]] = {}
    by_split: dict[date, PriceCorrection] = {}
    by_div: dict[date, PriceCorrection] = {}
    for c in mine:
        if c.target is CorrectionTarget.BAR:
            by_bar.setdefault(c.date, []).append(c)
        elif c.target is CorrectionTarget.SPLIT:
            by_split[c.date] = c
        else:
            by_div[c.date] = c

    bars: list[SourceBar] = []
    for bar in history.bars:
        group = by_bar.get(bar.date)
        if not group:
            bars.append(bar)
            continue
        original = _sydney(bar.date, available_time)
        patch.applied += len(group)
        if any(c.is_delete for c in group):
            patch.deleted_bars.add(bar.date)
            continue
        values = bar.model_dump()
        for c in group:
            assert c.field is not None and c.value is not None
            values[c.field] = int(c.value) if c.field == "volume" else c.value
        bars.append(SourceBar.model_validate(values))
        patch.bar_available[bar.date] = _stamp(group, original)
    # A delete for a bar the vendor did not send still removes a stored row.
    patch.deleted_bars |= {d for d, g in by_bar.items() if any(c.is_delete for c in g)}

    splits = {s.ex_date: s for s in history.splits}
    for d, c in by_split.items():
        patch.applied += 1
        if c.is_delete:
            splits.pop(d, None)
            patch.deleted_splits.add(d)
        else:
            assert c.value is not None
            splits[d] = Split(ex_date=d, ratio=c.value)
            patch.split_published[d] = _stamp([c], _sydney(d, time()))
    dividends = {v.ex_date: v for v in history.dividends}
    for d, c in by_div.items():
        patch.applied += 1
        if c.is_delete:
            dividends.pop(d, None)
            patch.deleted_dividends.add(d)
        else:
            assert c.value is not None
            dividends[d] = CashDividend(ex_date=d, amount=c.value)
            patch.dividend_published[d] = _stamp([c], _sydney(d, time()))

    patch.history = history.model_copy(
        update={
            "bars": tuple(bars),
            "splits": tuple(sorted(splits.values(), key=lambda s: s.ex_date)),
            "dividends": tuple(sorted(dividends.values(), key=lambda v: v.ex_date)),
        }
    )
    return patch


def correction_note(
    conn: duckdb.DuckDBPyConnection, tickers: Sequence[str], start: date, end: date
) -> str | None:
    """A report caveat naming the corrections in force for `tickers` dated in the
    window, or None if there are none."""
    if not tickers:
        return None
    used = [c for c in in_force(corrections(conn, tickers)) if start <= c.date <= end]
    if not used:
        return None
    names = sorted({c.ticker for c in used})
    vendor = sum(c.vendor_error for c in used)
    return (
        f"{len(used)} manual price corrections apply in this window ({vendor} vendor errors, "
        f"visible from the original dates; issue #46): {', '.join(names)}."
    )
