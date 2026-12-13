"""DuckDB connection factory and versioned, idempotent schema migrations.

    from trader.data.store import connect, migrate

    conn = connect()        # DUCKDB_PATH from settings by default
    migrate(conn)           # applies pending migrations; a no-op when up to date

Each migration runs in its own transaction and is recorded in `schema_migrations`
with its checksum. migrate() refuses to run if an applied migration has been edited,
if the database is newer than the code, or if the registry is not contiguous.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import duckdb

from config.settings import get_settings
from trader.data.migrations import MIGRATIONS, Migration

_BOOTSTRAP = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER     NOT NULL PRIMARY KEY,
    name        VARCHAR     NOT NULL,
    checksum    VARCHAR     NOT NULL,
    applied_at  TIMESTAMPTZ NOT NULL
)
"""


class MigrationError(RuntimeError):
    """The schema cannot be brought up to date safely."""


@dataclass(frozen=True)
class AppliedMigration:
    version: int
    name: str
    checksum: str
    applied_at: datetime


def connect(path: Path | None = None, *, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    """Open the DuckDB database at `path` (default: settings.duckdb_path).

    Creates parent directories for a writable connection. The session time zone is
    UTC, so TIMESTAMPTZ values come back as UTC-aware datetimes.
    """
    db_path = path if path is not None else get_settings().duckdb_path
    if not read_only:
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = duckdb.connect(str(db_path), read_only=read_only)
    conn.execute("SET TimeZone = 'UTC'")
    return conn


def _has_migrations_table(conn: duckdb.DuckDBPyConnection) -> bool:
    row = conn.execute(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema = 'main' AND table_name = 'schema_migrations'"
    ).fetchone()
    return bool(row and row[0])


def applied_migrations(conn: duckdb.DuckDBPyConnection) -> list[AppliedMigration]:
    """Migrations recorded in the database, in version order."""
    if not _has_migrations_table(conn):
        return []
    rows = conn.execute(
        "SELECT version, name, checksum, applied_at FROM schema_migrations ORDER BY version"
    ).fetchall()
    return [AppliedMigration(*row) for row in rows]


def current_version(conn: duckdb.DuckDBPyConnection) -> int:
    """Highest applied migration version, or 0 for an empty database."""
    applied = applied_migrations(conn)
    return applied[-1].version if applied else 0


def _validate_registry(migrations: Sequence[Migration]) -> None:
    versions = [m.version for m in migrations]
    if versions != list(range(1, len(migrations) + 1)):
        raise MigrationError(
            f"Migration versions must be contiguous and ordered from 1; got {versions}"
        )


def _check_applied(applied: list[AppliedMigration], migrations: Sequence[Migration]) -> None:
    known = {m.version: m for m in migrations}
    for record in applied:
        migration = known.get(record.version)
        if migration is None:
            raise MigrationError(
                f"Database has migration {record.version:04d} ({record.name}), which is newer "
                "than this code. Update the code before using this database."
            )
        if migration.checksum != record.checksum:
            raise MigrationError(
                f"Migration {record.version:04d} ({record.name}) was edited after it was "
                "applied (checksum mismatch). Add a new migration instead."
            )


def migrate(
    conn: duckdb.DuckDBPyConnection, migrations: Sequence[Migration] = MIGRATIONS
) -> list[int]:
    """Apply pending migrations in order. Returns the versions applied (empty if none)."""
    _validate_registry(migrations)
    conn.execute(_BOOTSTRAP)
    applied = applied_migrations(conn)
    _check_applied(applied, migrations)

    done = {record.version for record in applied}
    newly_applied: list[int] = []
    for migration in migrations:
        if migration.version in done:
            continue
        conn.execute("BEGIN TRANSACTION")
        try:
            conn.execute(migration.sql)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, checksum, applied_at) "
                "VALUES (?, ?, ?, now())",
                [migration.version, migration.name, migration.checksum],
            )
            conn.execute("COMMIT")
        except duckdb.Error as exc:
            conn.execute("ROLLBACK")
            raise MigrationError(
                f"Migration {migration.version:04d} ({migration.name}) failed: {exc}"
            ) from exc
        newly_applied.append(migration.version)
    return newly_applied
