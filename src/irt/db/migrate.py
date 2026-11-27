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
    "chassis_observation",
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


def _migration_v2(conn: sqlite3.Connection) -> None:
    """Placements describe last known location; two devices may share a slot."""
    conn.executescript(
        """
        CREATE TABLE proj_placement_current_v2 (
            device_id   TEXT PRIMARY KEY,
            location_id TEXT,
            life_status TEXT NOT NULL,
            valid_from  INTEGER NOT NULL,
            hlc         TEXT NOT NULL,
            source      TEXT NOT NULL
        ) STRICT;
        INSERT INTO proj_placement_current_v2
            (device_id, location_id, life_status, valid_from, hlc, source)
        SELECT device_id, location_id, life_status, valid_from, hlc, source
        FROM proj_placement_current;
        DROP TABLE proj_placement_current;
        ALTER TABLE proj_placement_current_v2 RENAME TO proj_placement_current;
        """
    )


def _parent_address(address: str) -> str | None:
    if not address:
        return None
    parts = address.split("/")
    if len(parts) < 2:
        return None
    return "/".join(parts[:-2])


def _migration_v3(conn: sqlite3.Connection) -> None:
    """Rebuild the node hierarchy from addresses.

    Nodes created before this version all pointed at the system root, which
    flattened every remote chassis into one. parent_id is structural data, not
    a historical fact, so a one-off repair is correct here.
    """
    conn.execute("DROP TRIGGER IF EXISTS trg_node_no_update")
    rows = conn.execute("SELECT node_id, system_id, address FROM node").fetchall()
    by_address = {(row["system_id"], row["address"]): row["node_id"] for row in rows}
    for row in rows:
        parent_address = _parent_address(row["address"])
        if parent_address is None:
            continue
        parent_id = by_address.get((row["system_id"], parent_address))
        if parent_id is None:
            continue
        conn.execute(
            "UPDATE node SET parent_id = ? WHERE node_id = ?",
            (parent_id, row["node_id"]),
        )


def _migration_v4(conn: sqlite3.Connection) -> None:
    """Chassis facts (size, serial, revision) get their own append-only log."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS chassis_observation (
            obs_id      TEXT PRIMARY KEY,
            scan_id     TEXT NOT NULL REFERENCES scan(scan_id),
            station_id  TEXT NOT NULL REFERENCES station(station_id),
            system_id   TEXT NOT NULL REFERENCES system(system_id),
            address     TEXT NOT NULL,
            serial      TEXT,
            size        INTEGER,
            major_rev   INTEGER,
            minor_rev   INTEGER,
            status      TEXT,
            hlc         TEXT NOT NULL,
            observed_at INTEGER NOT NULL,
            UNIQUE (scan_id, address)
        ) STRICT;
        CREATE INDEX IF NOT EXISTS ix_chassis_address
            ON chassis_observation(system_id, address, hlc DESC);
        CREATE VIEW IF NOT EXISTS v_chassis_current AS
        SELECT obs_id, scan_id, station_id, system_id, address, serial, size,
               major_rev, minor_rev, status, hlc, observed_at
        FROM (
            SELECT c.*,
                   ROW_NUMBER() OVER (
                       PARTITION BY system_id, address
                       ORDER BY hlc DESC, station_id DESC
                   ) AS rn
            FROM chassis_observation c
        ) WHERE rn = 1;
        """
    )


MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {
    1: _migration_v1,
    2: _migration_v2,
    3: _migration_v3,
    4: _migration_v4,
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
