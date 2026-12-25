"""Fingerprint of the data a research trial can read (issue #56, FR-EVAL-8).

    data_fingerprint(conn, end)   # "v1:<sha256>"

The same data gives the same fingerprint, whatever the row order, and any changed
value changes it. It covers rows dated up to `end`, the last day of the trial, so
loading later data does not change it. Two points follow from how data is read:

- All sector rows count, because research may fill sectors from a later snapshot
  (ADR 0008).
- Adjusted prices are stored once and scaled back from the latest action, so an
  action after `end` changes the adjusted prices before it, and the fingerprint.

Load bookkeeping (`source`, `ingested_at`, `computed_at`, correction ids, reasons and
authors) is left out, so loading the same values again changes nothing. The times
that decide what was known when are included.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date

import duckdb

VERSION = "v1"

# table -> (date column that limits it, or None; columns)
_TABLES: dict[str, tuple[str | None, tuple[str, ...]]] = {
    "prices_raw": (
        "date",
        ("ticker", "date", "open", "high", "low", "close", "volume", "epoch_us(available_at)"),
    ),
    "prices_adj": (
        "date",
        (
            "ticker",
            "date",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "adj_factor",
            "epoch_us(available_at)",
        ),
    ),
    "corporate_actions": (
        "ex_date",
        ("ticker", "ex_date", "action_type", "ratio", "epoch_us(published_at)"),
    ),
    "dividends": (
        "ex_date",
        (
            "ticker",
            "ex_date",
            "pay_date",
            "amount",
            "currency",
            "franking_pct",
            "epoch_us(published_at)",
        ),
    ),
    "delistings": (
        "delisted_on",
        ("ticker", "delisted_on", "final_return", "epoch_us(published_at)"),
    ),
    "price_corrections": (
        "date",
        (
            "ticker",
            "date",
            "target",
            "field",
            "value",
            "is_delete",
            "vendor_error",
            "epoch_us(recorded_at)",
        ),
    ),
    "sectors": (
        None,
        (
            "ticker",
            "sector",
            "industry_group",
            "effective_from",
            "effective_to",
            "epoch_us(recorded_at)",
        ),
    ),
    "index_membership": (
        "effective_from",
        ("index_code", "ticker", "effective_from", "effective_to", "method"),
    ),
}


def data_fingerprint(conn: duckdb.DuckDBPyConnection, end: date) -> str:
    """Fingerprint of everything research can read for a window ending on `end`."""
    parts: dict[str, list[str]] = {}
    for table, (date_column, columns) in _TABLES.items():
        # A JSON array per row, so nulls and separators cannot be confused. The sum of
        # row hashes does not depend on row order, and counts repeated rows.
        row = "to_json([" + ", ".join(f"CAST({c} AS VARCHAR)" for c in columns) + "])"
        digest = f"md5(CAST({row} AS VARCHAR))"
        halves = ", ".join(
            f"CAST(coalesce(sum(CAST(('0x' || substr(h, {i}, 16)) AS UBIGINT)), 0) AS VARCHAR)"
            for i in (1, 17)
        )
        where, params = ("", []) if date_column is None else (f"WHERE {date_column} <= ?", [end])
        found = conn.execute(
            f"SELECT CAST(count(*) AS VARCHAR), {halves} "
            f"FROM (SELECT {digest} AS h FROM {table} {where})",
            params,
        ).fetchone()
        assert found is not None  # an aggregate always returns a row
        parts[table] = [str(v) for v in found]
    text = json.dumps(parts, sort_keys=True, separators=(",", ":"))
    return f"{VERSION}:{hashlib.sha256(text.encode()).hexdigest()}"
