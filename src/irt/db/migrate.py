"""Schema creation and migrations.

Version 1 is the initial schema. Future versions add numbered steps to
``MIGRATIONS``; ``migrate`` applies them in order and stores the resulting
version in ``PRAGMA user_version``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from irt import SCHEMA_VERSION

SCHEMA_FILE = Path(__file__).with_name("schema.sql")

# Tables whose rows must never change once written. Enforced by triggers so
# that a bug in the application cannot silently rewrite history.
APPEND_ONLY_TABLES = (
    "station",
    "system",
    "node",
    "device",
    "scan",
    "observation",
    "device_state",
    "placement",
    "declared",
    "l5x_import",
    "expectation",
)


class SchemaError(RuntimeError):
    """Raised when the database schema cannot be migrated."""


def _read_schema() -> str:
    return SCHEMA_FILE.read_text(encoding="utf-8")


def _create_append_only_triggers(conn: sqlite3.Connection) -> None:
    for table in APPEND_ONLY_TABLES:
        for operation in ("UPDATE", "DELETE"):
            conn.execute(
                f"""
                CREATE TRIGGER IF NOT EXISTS trg_{table}_no_{operation.lower()}
                BEFORE {operation} ON {table}
                BEGIN
                    SELECT RAISE(ABORT, '{table} is append-only: {operation} is forbidden');
                END
                """
            )


def _migration_v1(conn: sqlite3.Connection) -> None:
    conn.executescript(_read_schema())
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )


MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {
    1: _migration_v1,
}


def migrate(conn: sqlite3.Connection, target: int | None = None) -> int:
    """Bring the database up to ``target`` (default: latest) and return the version."""
    target = SCHEMA_VERSION if target is None else target
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    if current > target:
        raise SchemaError(f"database schema v{current} is newer than supported v{target}")

    for version in range(current + 1, target + 1):
        migration = MIGRATIONS.get(version)
        if migration is None:
            raise SchemaError(f"no migration registered for schema version {version}")
        migration(conn)
        conn.execute(f"PRAGMA user_version = {version}")

    _create_append_only_triggers(conn)
    return conn.execute("PRAGMA user_version").fetchone()[0]


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]
