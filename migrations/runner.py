#!/usr/bin/env python3
"""Ordered, checksummed SQLite migration runner.

The runner never chooses a database implicitly: callers must pass ``--db``.
It is intentionally independent from the application's database helpers so
migrations can be tested and operated without changing production code.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable


MIGRATION_NAME = re.compile(r"^(?P<version>\d+)_[A-Za-z0-9][A-Za-z0-9_.-]*\.sql$")
MIGRATIONS_TABLE = "schema_migrations"


class MigrationError(RuntimeError):
    """Raised when migration discovery or application is unsafe."""


@dataclass(frozen=True)
class Migration:
    version: int
    filename: str
    path: Path
    checksum: str


def _checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def discover_migrations(directory: Path) -> list[Migration]:
    """Return numerically ordered ``NNNN_description.sql`` migrations."""
    if not directory.is_dir():
        raise MigrationError(f"migration directory does not exist: {directory}")

    migrations: list[Migration] = []
    versions: set[int] = set()
    for path in directory.iterdir():
        if not path.is_file() or path.suffix != ".sql":
            continue
        match = MIGRATION_NAME.match(path.name)
        if not match:
            raise MigrationError(f"invalid migration filename: {path.name}")
        version = int(match.group("version"))
        if version in versions:
            raise MigrationError(f"duplicate migration version: {version}")
        versions.add(version)
        migrations.append(Migration(version, path.name, path, _checksum(path)))
    return sorted(migrations, key=lambda migration: migration.version)


def _table_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (MIGRATIONS_TABLE,)
    ).fetchone() is not None


def _applied(conn: sqlite3.Connection) -> dict[int, tuple[str, str]]:
    if not _table_exists(conn):
        return {}
    return {
        row[0]: (row[1], row[2])
        for row in conn.execute(
            f"SELECT version, filename, checksum FROM {MIGRATIONS_TABLE} ORDER BY version"
        )
    }


def status(db_path: Path, migration_dir: Path) -> list[tuple[Migration, str]]:
    """Inspect migration state without creating or changing any table."""
    migrations = discover_migrations(migration_dir)
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    try:
        applied = _applied(conn)
    finally:
        conn.close()

    result: list[tuple[Migration, str]] = []
    for migration in migrations:
        recorded = applied.get(migration.version)
        if recorded is None:
            state = "pending"
        elif recorded == (migration.filename, migration.checksum):
            state = "applied"
        else:
            state = "checksum-mismatch"
        result.append((migration, state))
    return result


def _ensure_tracking_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {MIGRATIONS_TABLE} (
            version INTEGER PRIMARY KEY,
            filename TEXT NOT NULL,
            checksum TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def _execute_sql(conn: sqlite3.Connection, sql: str) -> None:
    """Execute a script statement-by-statement without implicit commits.

    sqlite3.Connection.executescript commits any pending transaction, so it
    cannot provide the per-migration atomicity required here.  SQLite's own
    ``complete_statement`` recognises quoted semicolons and trigger bodies.
    """
    statement = ""
    for line in sql.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            if statement.strip():
                conn.execute(statement)
            statement = ""
    if statement.strip():
        raise MigrationError("migration ends with an incomplete SQL statement")


def apply(db_path: Path, migration_dir: Path) -> list[Migration]:
    """Apply pending migrations, atomically one migration at a time."""
    migrations = discover_migrations(migration_dir)
    conn = sqlite3.connect(db_path)
    try:
        _ensure_tracking_table(conn)
        applied = _applied(conn)
        for migration in migrations:
            recorded = applied.get(migration.version)
            if recorded is not None:
                if recorded != (migration.filename, migration.checksum):
                    raise MigrationError(
                        f"applied migration changed: {migration.filename} (version {migration.version})"
                    )
                continue

            try:
                conn.execute("BEGIN IMMEDIATE")
                _execute_sql(conn, migration.path.read_text(encoding="utf-8"))
                conn.execute(
                    f"INSERT INTO {MIGRATIONS_TABLE} (version, filename, checksum, applied_at) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        migration.version,
                        migration.filename,
                        migration.checksum,
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    ),
                )
                conn.commit()
                applied[migration.version] = (migration.filename, migration.checksum)
            except Exception:
                conn.rollback()
                raise
    finally:
        conn.close()
    return migrations


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Apply or inspect ordered SQLite migrations.")
    parser.add_argument("--db", required=True, type=Path, help="explicit target SQLite database path")
    parser.add_argument(
        "--migrations-dir", type=Path, default=Path(__file__).parent, help="directory of NNNN_name.sql files"
    )
    parser.add_argument("--status", "--dry-run", action="store_true", help="inspect only; never write the database")
    args = parser.parse_args(argv)

    try:
        if args.status:
            for migration, state in status(args.db, args.migrations_dir):
                print(f"{migration.version:04d} {state:17} {migration.filename}")
        else:
            for migration in apply(args.db, args.migrations_dir):
                print(f"{migration.version:04d} checked {migration.filename}")
    except (MigrationError, OSError, sqlite3.Error) as error:
        print(f"migration error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
