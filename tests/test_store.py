from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest

from config.settings import get_settings
from trader.data.migrations import MIGRATIONS, Migration
from trader.data.store import (
    MigrationError,
    applied_migrations,
    connect,
    current_version,
    migrate,
)

DATA_TABLES = {
    "prices_raw": ("ticker", "date"),
    "prices_adj": ("ticker", "date"),
    "corporate_actions": ("ticker", "ex_date", "action_type"),
    "dividends": ("ticker", "ex_date"),
    "delistings": ("ticker", "delisted_on"),
    "sectors": ("ticker", "effective_from"),
    "index_membership": ("index_code", "ticker", "effective_from"),
    "announcements": ("source_id",),
    "news": ("source_id",),
}
RUN_TABLES = {
    "runs": ("run_id",),
    "llm_calls": ("call_id",),
    "signals": ("signal_id",),
    "proposals": ("run_id", "proposal_id"),
    "reviews": ("run_id", "proposal_id"),
    "verdicts": ("verdict_id",),
    "orders": ("client_order_id",),
    "snapshots": ("as_of",),
    "research_trials": ("trial_id",),
    "holdout_log": ("log_id",),
    "signal_gates": ("gate_id",),
    "price_corrections": ("correction_id",),
    "alpha_models": ("version",),
    "alpha_scores": ("ticker", "as_of", "model_version"),
}
TABLES_WITH_PK = DATA_TABLES | RUN_TABLES
TABLES_WITHOUT_PK = {"fills"}
ALL_TABLES = set(TABLES_WITH_PK) | TABLES_WITHOUT_PK


@pytest.fixture
def db(tmp_path: Path) -> Iterator[duckdb.DuckDBPyConnection]:
    conn = connect(tmp_path / "test.duckdb")
    yield conn
    conn.close()


@pytest.fixture
def migrated(db: duckdb.DuckDBPyConnection) -> duckdb.DuckDBPyConnection:
    migrate(db)
    return db


def _tables(conn: duckdb.DuckDBPyConnection) -> set[str]:
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
    ).fetchall()
    return {r[0] for r in rows}


def _primary_key(conn: duckdb.DuckDBPyConnection, table: str) -> tuple[str, ...] | None:
    rows = conn.execute(
        "SELECT constraint_column_names FROM duckdb_constraints() "
        "WHERE table_name = ? AND constraint_type = 'PRIMARY KEY'",
        [table],
    ).fetchall()
    return tuple(rows[0][0]) if rows else None


# ---------------------------------------------------------------- connection


def test_connect_creates_file_and_parent_dirs(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "dir" / "trader.duckdb"
    conn = connect(path)
    conn.close()
    assert path.exists()


def test_connect_defaults_to_settings_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "from_settings.duckdb"
    monkeypatch.setenv("DUCKDB_PATH", str(path))
    get_settings.cache_clear()
    try:
        conn = connect()
        conn.close()
    finally:
        get_settings.cache_clear()
    assert path.exists()


def test_connect_read_only(tmp_path: Path) -> None:
    path = tmp_path / "ro.duckdb"
    rw = connect(path)
    migrate(rw)
    rw.close()
    ro = connect(path, read_only=True)
    try:
        assert current_version(ro) == MIGRATIONS[-1].version
        with pytest.raises(duckdb.Error):
            ro.execute("CREATE TABLE nope (x INTEGER)")
    finally:
        ro.close()


def test_session_time_zone_is_utc(db: duckdb.DuckDBPyConnection) -> None:
    assert db.execute("SELECT current_setting('TimeZone')").fetchone() == ("UTC",)


# ---------------------------------------------------------------- versioned migrations


def test_registry_versions_are_contiguous_from_one() -> None:
    versions = [m.version for m in MIGRATIONS]
    assert versions == list(range(1, len(MIGRATIONS) + 1))
    assert len({m.name for m in MIGRATIONS}) == len(MIGRATIONS)


def test_fresh_database_is_version_zero(db: duckdb.DuckDBPyConnection) -> None:
    assert current_version(db) == 0


def test_migrate_applies_all_and_records_versions(db: duckdb.DuckDBPyConnection) -> None:
    applied = migrate(db)
    assert applied == [m.version for m in MIGRATIONS]
    assert current_version(db) == MIGRATIONS[-1].version
    records = applied_migrations(db)
    assert [(r.version, r.name) for r in records] == [(m.version, m.name) for m in MIGRATIONS]
    assert all(r.applied_at.tzinfo is not None for r in records)


def test_migrate_creates_expected_tables(migrated: duckdb.DuckDBPyConnection) -> None:
    assert _tables(migrated) == ALL_TABLES | {"schema_migrations"}


def test_migrate_is_idempotent(migrated: duckdb.DuckDBPyConnection) -> None:
    migrated.execute(
        "INSERT INTO runs (run_id, as_of, mode, approval_mode, cost_aud, started_at) "
        "VALUES ('r-1', now(), 'paper', true, 0, now())"
    )
    before_tables = _tables(migrated)
    before_records = applied_migrations(migrated)
    assert migrate(migrated) == []
    assert migrate(migrated) == []
    assert _tables(migrated) == before_tables
    assert applied_migrations(migrated) == before_records
    assert migrated.execute("SELECT count(*) FROM runs").fetchone() == (1,)


def test_migrate_is_idempotent_across_connections(tmp_path: Path) -> None:
    path = tmp_path / "t.duckdb"
    first = connect(path)
    migrate(first)
    first.close()
    second = connect(path)
    try:
        assert migrate(second) == []
    finally:
        second.close()


def test_only_pending_migrations_are_applied(db: duckdb.DuckDBPyConnection) -> None:
    first = Migration(1, "first", "CREATE TABLE a (x INTEGER PRIMARY KEY);")
    second = Migration(2, "second", "CREATE TABLE b (y INTEGER PRIMARY KEY);")
    assert migrate(db, [first]) == [1]
    assert migrate(db, [first, second]) == [2]
    assert current_version(db) == 2
    assert {"a", "b"} <= _tables(db)


def test_failed_migration_rolls_back(db: duckdb.DuckDBPyConnection) -> None:
    good = Migration(1, "good", "CREATE TABLE a (x INTEGER PRIMARY KEY);")
    bad = Migration(
        2, "bad", "CREATE TABLE b (y INTEGER PRIMARY KEY);\nCREATE TABLE broken (oops NOTATYPE);"
    )
    with pytest.raises(MigrationError, match="0002"):
        migrate(db, [good, bad])
    assert current_version(db) == 1
    assert "a" in _tables(db)
    assert "b" not in _tables(db)


def test_edited_applied_migration_is_detected(db: duckdb.DuckDBPyConnection) -> None:
    migrate(db, [Migration(1, "first", "CREATE TABLE a (x INTEGER);")])
    edited = Migration(1, "first", "CREATE TABLE a (x INTEGER, y INTEGER);")
    with pytest.raises(MigrationError, match="checksum"):
        migrate(db, [edited])


def test_database_ahead_of_code_is_detected(db: duckdb.DuckDBPyConnection) -> None:
    first = Migration(1, "first", "CREATE TABLE a (x INTEGER);")
    second = Migration(2, "second", "CREATE TABLE b (x INTEGER);")
    migrate(db, [first, second])
    with pytest.raises(MigrationError, match="newer"):
        migrate(db, [first])


@pytest.mark.parametrize(
    "migrations",
    [
        [Migration(2, "skips_one", "SELECT 1;")],
        [Migration(1, "a", "SELECT 1;"), Migration(1, "b", "SELECT 1;")],
        [Migration(2, "b", "SELECT 1;"), Migration(1, "a", "SELECT 1;")],
    ],
)
def test_invalid_registry_rejected(
    db: duckdb.DuckDBPyConnection, migrations: list[Migration]
) -> None:
    with pytest.raises(MigrationError, match="contiguous"):
        migrate(db, migrations)


# ---------------------------------------------------------------- primary keys


@pytest.mark.parametrize(("table", "pk"), sorted(TABLES_WITH_PK.items()))
def test_primary_keys(migrated: duckdb.DuckDBPyConnection, table: str, pk: tuple[str, ...]) -> None:
    assert _primary_key(migrated, table) == pk


@pytest.mark.parametrize("table", sorted(TABLES_WITHOUT_PK))
def test_tables_without_natural_key(migrated: duckdb.DuckDBPyConnection, table: str) -> None:
    assert _primary_key(migrated, table) is None


_PRICE_ROW = (
    "INSERT INTO prices_raw (ticker, date, open, high, low, close, volume, source, "
    "available_at, ingested_at) VALUES ('BHP', DATE '2026-12-11', 45.1, 45.9, 44.8, 45.5, "
    "1000000, 'yahoo', TIMESTAMPTZ '2026-12-11 07:00:00+00', now())"
)


def test_duplicate_primary_key_rejected(migrated: duckdb.DuckDBPyConnection) -> None:
    migrated.execute(_PRICE_ROW)
    with pytest.raises(duckdb.ConstraintException):
        migrated.execute(_PRICE_ROW)


def test_upsert_on_primary_key(migrated: duckdb.DuckDBPyConnection) -> None:
    migrated.execute(_PRICE_ROW)
    migrated.execute(
        _PRICE_ROW.replace("45.5,", "46.0,") + " ON CONFLICT DO UPDATE SET close = 46.0"
    )
    assert migrated.execute("SELECT close FROM prices_raw").fetchone() == (Decimal("46.000000"),)


# ---------------------------------------------------------------- types and checks


def test_money_is_decimal_and_timestamps_are_utc(migrated: duckdb.DuckDBPyConnection) -> None:
    migrated.execute(_PRICE_ROW)
    close, available_at, day = migrated.execute(
        "SELECT close, available_at, date FROM prices_raw"
    ).fetchone()  # type: ignore[misc]
    assert close == Decimal("45.500000")
    assert available_at == datetime(2026, 12, 11, 7, 0, tzinfo=UTC)
    assert day == date(2026, 12, 11)


@pytest.mark.parametrize(
    "bad_values",
    [
        "('BHP', DATE '2026-12-11', -1, 45.9, 44.8, 45.5, 100, 'x', now(), now())",
        "('BHP', DATE '2026-12-11', 45.1, 44.0, 44.8, 45.5, 100, 'x', now(), now())",
        "('BHP', DATE '2026-12-11', 45.1, 45.9, 44.8, 45.5, -5, 'x', now(), now())",
    ],
)
def test_price_checks(migrated: duckdb.DuckDBPyConnection, bad_values: str) -> None:
    with pytest.raises(duckdb.ConstraintException):
        migrated.execute(
            "INSERT INTO prices_raw (ticker, date, open, high, low, close, volume, source, "
            f"available_at, ingested_at) VALUES {bad_values}"
        )


def test_membership_method_check(migrated: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(duckdb.ConstraintException):
        migrated.execute(
            "INSERT INTO index_membership VALUES "
            "('ASX200', 'BHP', DATE '2026-01-01', NULL, 'guess', now())"
        )


def test_franking_pct_check(migrated: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(duckdb.ConstraintException):
        migrated.execute(
            "INSERT INTO dividends VALUES ('BHP', DATE '2026-09-01', DATE '2026-09-20', "
            "1.1, 'AUD', 1.5, 'x', now(), now(), NULL)"
        )


def test_snapshot_positions_round_trip(migrated: duckdb.DuckDBPyConnection) -> None:
    migrated.execute(
        "INSERT INTO snapshots VALUES (TIMESTAMPTZ '2026-12-11 07:00:00+00', 'r-1', 1000.5, "
        "[{'ticker': 'BHP', 'quantity': 10, 'avg_cost': 45.1, 'sector': 'Materials'}], "
        "1451.5, 1500, -3.2)"
    )
    positions = migrated.execute("SELECT positions FROM snapshots").fetchone()[0]  # type: ignore[index]
    assert positions == [
        {"ticker": "BHP", "quantity": 10, "avg_cost": Decimal("45.100000"), "sector": "Materials"}
    ]
