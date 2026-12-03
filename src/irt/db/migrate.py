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
    "node_binding",
    "topology_event",
    "l5x_import",
    "expectation",
)


class SchemaError(RuntimeError):
    """Raised when the database schema cannot be migrated."""


def _read_schema() -> str:
    return SCHEMA_FILE.read_text(encoding="utf-8")


def _create_validation_triggers(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_device_kind_check
        BEFORE INSERT ON device
        WHEN NEW.kind NOT IN ('module', 'chassis')
        BEGIN
            SELECT RAISE(ABORT, 'invalid device kind');
        END
        """
    )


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


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return column in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _migration_v5(conn: sqlite3.Connection) -> None:
    """Chassis become assets: device.kind, device_state.size, device link."""
    if not _has_column(conn, "device", "kind"):
        conn.execute("ALTER TABLE device ADD COLUMN kind TEXT NOT NULL DEFAULT 'module'")
    if not _has_column(conn, "device_state", "size"):
        conn.execute("ALTER TABLE device_state ADD COLUMN size INTEGER")

    if not _has_column(conn, "chassis_observation", "device_id"):
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            conn.executescript(
                """
                BEGIN;
                DROP VIEW IF EXISTS v_chassis_current;
                DROP TABLE IF EXISTS chassis_observation_v5;
                CREATE TABLE chassis_observation_v5 (
                    obs_id      TEXT PRIMARY KEY,
                    scan_id     TEXT NOT NULL REFERENCES scan(scan_id),
                    station_id  TEXT NOT NULL REFERENCES station(station_id),
                    system_id   TEXT NOT NULL REFERENCES system(system_id),
                    address     TEXT NOT NULL,
                    device_id   TEXT REFERENCES device(device_id),
                    serial      TEXT,
                    size        INTEGER,
                    major_rev   INTEGER,
                    minor_rev   INTEGER,
                    status      TEXT,
                    hlc         TEXT NOT NULL,
                    observed_at INTEGER NOT NULL,
                    UNIQUE (scan_id, address)
                ) STRICT;
                INSERT INTO chassis_observation_v5
                    (obs_id, scan_id, station_id, system_id, address, device_id,
                     serial, size, major_rev, minor_rev, status, hlc, observed_at)
                SELECT obs_id, scan_id, station_id, system_id, address, NULL,
                       serial, size, major_rev, minor_rev, status, hlc, observed_at
                FROM chassis_observation;
                DROP TABLE chassis_observation;
                ALTER TABLE chassis_observation_v5 RENAME TO chassis_observation;
                CREATE INDEX ix_chassis_address
                    ON chassis_observation(system_id, address, hlc DESC);
                CREATE INDEX ix_chassis_device
                    ON chassis_observation(device_id);
                CREATE VIEW v_chassis_current AS
                SELECT obs_id, scan_id, station_id, system_id, address, device_id,
                       serial, size, major_rev, minor_rev, status, hlc, observed_at
                FROM (
                    SELECT c.*,
                           ROW_NUMBER() OVER (
                               PARTITION BY system_id, address
                               ORDER BY hlc DESC, station_id DESC
                           ) AS rn
                    FROM chassis_observation c
                ) WHERE rn = 1;
                COMMIT;
                """
            )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    _backfill_chassis_assets(conn)


def _backfill_chassis_assets(conn: sqlite3.Connection) -> None:
    from irt.db.repo import append_device_state, append_placement, ensure_device
    from irt.domain.identity import resolve_chassis_identity
    from irt.domain.models import DeviceStateRecord, PlacementRecord

    rows = conn.execute(
        "SELECT * FROM chassis_observation WHERE device_id IS NULL ORDER BY hlc, obs_id"
    ).fetchall()
    if not rows:
        return

    conn.execute("DROP TRIGGER IF EXISTS trg_chassis_observation_no_update")
    devices: dict[str, str] = {}
    last_state: dict[str, tuple] = {}
    last_location: dict[str, str] = {}

    for row in rows:
        if not row["serial"]:
            continue
        identity = resolve_chassis_identity(serial=row["serial"])
        device_id = devices.get(identity.key)
        if device_id is None:
            device_id = ensure_device(
                conn,
                identity,
                created_at=row["observed_at"],
                first_seen_at=row["observed_at"],
                kind="chassis",
            )
            devices[identity.key] = device_id

        conn.execute(
            "UPDATE chassis_observation SET device_id = ? WHERE obs_id = ?",
            (device_id, row["obs_id"]),
        )

        hw_rev = None
        if row["major_rev"] is not None and row["minor_rev"] is not None:
            hw_rev = f"{row['major_rev']}.{row['minor_rev']}"
        state = (row["size"], hw_rev, row["status"])
        if last_state.get(device_id) != state:
            append_device_state(
                conn,
                DeviceStateRecord(
                    device_id=device_id,
                    hlc=row["hlc"],
                    valid_from=row["observed_at"],
                    hw_rev=hw_rev,
                    status=row["status"],
                    size=row["size"],
                    source="legacy",
                    scan_id=row["scan_id"],
                ),
            )
            last_state[device_id] = state

        node = conn.execute(
            "SELECT node_id FROM node WHERE system_id = ? AND address = ?",
            (row["system_id"], row["address"]),
        ).fetchone()
        if node is None:
            continue
        if last_location.get(device_id) != node["node_id"]:
            append_placement(
                conn,
                PlacementRecord(
                    device_id=device_id,
                    hlc=row["hlc"],
                    valid_from=row["observed_at"],
                    location_id=node["node_id"],
                    life_status="in_service",
                    source="legacy",
                    scan_id=row["scan_id"],
                ),
            )
            last_location[device_id] = node["node_id"]

    _create_append_only_triggers(conn)


def backfill_chassis_assets(conn: sqlite3.Connection) -> None:
    """Public entry point for post-import chassis asset repair."""
    _backfill_chassis_assets(conn)


def _migration_v6(conn: sqlite3.Connection) -> None:
    """Expose the chassis size in the device state views."""
    conn.executescript(
        """
        DROP VIEW IF EXISTS v_device_state_current;
        DROP VIEW IF EXISTS v_device_state_interval;
        CREATE VIEW v_device_state_interval AS
        SELECT device_id,
               hlc,
               valid_from,
               LEAD(valid_from) OVER (PARTITION BY device_id ORDER BY hlc) AS valid_to,
               model, firmware, hw_rev, status, size, source, author, scan_id
        FROM device_state;
        CREATE VIEW v_device_state_current AS
        SELECT * FROM v_device_state_interval WHERE valid_to IS NULL;
        """
    )


def _migration_v7(conn: sqlite3.Connection) -> None:
    """Mark chassis emulated by an adapter (inverted serial) as synthetic."""
    import json

    from irt.domain.identity import is_inverted_serial

    rows = conn.execute(
        """
        SELECT obs_id, scan_id, system_id, address, device_id, serial, hlc
        FROM chassis_observation
        WHERE device_id IS NOT NULL AND serial IS NOT NULL
        """
    ).fetchall()
    if not rows:
        return

    conn.execute("DROP TRIGGER IF EXISTS trg_device_no_update")
    address_cache: dict[str, list[str]] = {}

    for row in rows:
        system_id = row["system_id"]
        if system_id not in address_cache:
            address_cache[system_id] = [
                item["address"]
                for item in conn.execute(
                    "SELECT DISTINCT address FROM observation WHERE system_id = ?",
                    (system_id,),
                )
            ]
        candidates = [row["address"]]
        candidates.extend(
            address
            for address in address_cache[system_id]
            if _parent_address(address) == row["address"]
        )
        for address in candidates:
            observation = conn.execute(
                """
                SELECT attrs_json FROM observation
                WHERE system_id = ? AND address = ? AND hlc <= ?
                ORDER BY hlc DESC LIMIT 1
                """,
                (system_id, address, row["hlc"]),
            ).fetchone()
            if observation is None:
                continue
            try:
                attrs = json.loads(observation["attrs_json"] or "{}")
            except json.JSONDecodeError:
                continue
            if is_inverted_serial(row["serial"], attrs.get("serial")):
                conn.execute(
                    "UPDATE device SET is_synthetic = 1 WHERE device_id = ?",
                    (row["device_id"],),
                )
                break


def _remove_synthetic_chassis(conn: sqlite3.Connection) -> int:
    """Delete emulated chassis assets; keep their nodes for routing."""
    ids = [
        row["device_id"]
        for row in conn.execute(
            "SELECT device_id FROM device WHERE kind = 'chassis' AND is_synthetic = 1"
        )
    ]
    if not ids:
        return 0

    placeholders = ",".join("?" * len(ids))
    for table in ("chassis_observation", "device_state", "placement"):
        conn.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_delete")
        conn.execute(
            f"DELETE FROM {table} WHERE device_id IN ({placeholders})", ids
        )
    conn.execute("DROP TRIGGER IF EXISTS trg_declared_no_delete")
    conn.execute(
        f"DELETE FROM declared WHERE entity_type = 'device' "
        f"AND entity_id IN ({placeholders})",
        ids,
    )
    conn.execute("DROP TRIGGER IF EXISTS trg_device_no_delete")
    conn.execute(f"DELETE FROM device WHERE device_id IN ({placeholders})", ids)
    return len(ids)


def _migration_v8(conn: sqlite3.Connection) -> None:
    """Remove emulated chassis from assets; keep their nodes for routing."""
    _remove_synthetic_chassis(conn)


def _migration_v9(conn: sqlite3.Connection) -> None:
    """Finish the emulated-chassis cleanup with a same-scan adapter lookup.

    Adapter and backplane observations belong to one scan; comparing by HLC
    missed adapters observed later in the same scan. Detection now matches the
    observation by scan_id, which is what the importer itself uses.
    """
    import json

    from irt.domain.identity import is_inverted_serial

    rows = conn.execute(
        """
        SELECT obs_id, scan_id, system_id, address, device_id, serial
        FROM chassis_observation
        WHERE device_id IS NOT NULL AND serial IS NOT NULL
        """
    ).fetchall()
    if not rows:
        return

    conn.execute("DROP TRIGGER IF EXISTS trg_device_no_update")
    for row in rows:
        candidates = conn.execute(
            "SELECT address, attrs_json FROM observation WHERE scan_id = ?",
            (row["scan_id"],),
        ).fetchall()
        for observation in candidates:
            address = observation["address"]
            if address != row["address"] and _parent_address(address) != row["address"]:
                continue
            try:
                attrs = json.loads(observation["attrs_json"] or "{}")
            except json.JSONDecodeError:
                continue
            if is_inverted_serial(row["serial"], attrs.get("serial")):
                conn.execute(
                    "UPDATE device SET is_synthetic = 1 WHERE device_id = ?",
                    (row["device_id"],),
                )
                break

    _remove_synthetic_chassis(conn)


def _migration_v10(conn: sqlite3.Connection) -> None:
    """Add rack/panel node kinds and the chassis binding log."""
    schema = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'node'"
    ).fetchone()
    if schema is None or "'rack'" not in schema["sql"]:
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            conn.executescript(
                """
                BEGIN;
                DROP TABLE IF EXISTS node_v10;
                CREATE TABLE node_v10 (
                    node_id    TEXT PRIMARY KEY,
                    system_id  TEXT REFERENCES system(system_id),
                    parent_id  TEXT REFERENCES node_v10(node_id),
                    kind       TEXT NOT NULL CHECK (kind IN (
                                   'system', 'chassis', 'slot', 'segment',
                                   'warehouse', 'shelf', 'rack', 'panel')),
                    address    TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    CHECK ((kind IN ('warehouse', 'shelf')) = (system_id IS NULL)),
                    UNIQUE (system_id, address)
                ) STRICT;
                INSERT INTO node_v10
                    (node_id, system_id, parent_id, kind, address, created_at)
                SELECT node_id, system_id, parent_id, kind, address, created_at
                FROM node;
                DROP TABLE node;
                ALTER TABLE node_v10 RENAME TO node;
                CREATE INDEX ix_node_parent ON node(parent_id);
                COMMIT;
                """
            )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS node_binding (
            node_id      TEXT NOT NULL REFERENCES node(node_id),
            container_id TEXT REFERENCES node(node_id),
            hlc          TEXT NOT NULL,
            station_id   TEXT NOT NULL REFERENCES station(station_id),
            author       TEXT,
            created_at   INTEGER NOT NULL,
            PRIMARY KEY (node_id, hlc)
        ) STRICT;
        CREATE INDEX IF NOT EXISTS ix_node_binding_node
            ON node_binding(node_id, hlc DESC);
        CREATE VIEW IF NOT EXISTS v_node_binding_current AS
        SELECT node_id, container_id, hlc, station_id, author, created_at
        FROM (
            SELECT b.*,
                   ROW_NUMBER() OVER (
                       PARTITION BY node_id ORDER BY hlc DESC, station_id DESC
                   ) AS rn
            FROM node_binding b
        ) WHERE rn = 1;
        """
    )


def _migration_v11(conn: sqlite3.Connection) -> None:
    """Rooms above racks, and bindings become a chassis location attribute.

    Location is no longer a tree parent: it is stored as a declared value on
    the chassis node so the logical tree never changes when a chassis moves.
    """
    import json

    schema = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'node'"
    ).fetchone()
    if schema is None or "'room'" not in schema["sql"]:
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            conn.executescript(
                """
                BEGIN;
                DROP TABLE IF EXISTS node_v11;
                CREATE TABLE node_v11 (
                    node_id    TEXT PRIMARY KEY,
                    system_id  TEXT REFERENCES system(system_id),
                    parent_id  TEXT REFERENCES node_v11(node_id),
                    kind       TEXT NOT NULL CHECK (kind IN (
                                   'system', 'chassis', 'slot', 'segment',
                                   'warehouse', 'shelf', 'room', 'rack', 'panel')),
                    address    TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    CHECK ((kind IN ('warehouse', 'shelf')) = (system_id IS NULL)),
                    UNIQUE (system_id, address)
                ) STRICT;
                INSERT INTO node_v11
                    (node_id, system_id, parent_id, kind, address, created_at)
                SELECT node_id, system_id, parent_id, kind, address, created_at
                FROM node;
                DROP TABLE node;
                ALTER TABLE node_v11 RENAME TO node;
                CREATE INDEX ix_node_parent ON node(parent_id);
                COMMIT;
                """
            )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    bindings = conn.execute(
        """
        SELECT b.node_id, b.container_id, b.hlc, b.station_id, b.author, b.created_at
        FROM v_node_binding_current b
        WHERE b.container_id IS NOT NULL
        """
    ).fetchall()
    for binding in bindings:
        container = conn.execute(
            "SELECT node_id, kind, parent_id FROM node WHERE node_id = ?",
            (binding["container_id"],),
        ).fetchone()
        if container is None:
            continue
        target = container
        if container["kind"] == "panel" and container["parent_id"]:
            parent = conn.execute(
                "SELECT node_id, kind FROM node WHERE node_id = ?",
                (container["parent_id"],),
            ).fetchone()
            if parent is not None and parent["kind"] == "rack":
                target = parent
        if target["kind"] != "rack":
            continue
        existing = conn.execute(
            """
            SELECT 1 FROM declared
            WHERE entity_type = 'node' AND entity_id = ? AND field = 'location'
            LIMIT 1
            """,
            (binding["node_id"],),
        ).fetchone()
        if existing is not None:
            continue
        conn.execute(
            """
            INSERT INTO declared
                (dec_id, entity_type, entity_id, field, value_json, hlc,
                 station_id, author, created_at)
            VALUES (?, 'node', ?, 'location', ?, ?, ?, ?, ?)
            """,
            (
                f"migrated-{binding['node_id']}-{binding['hlc']}",
                binding["node_id"],
                json.dumps(target["node_id"]),
                binding["hlc"],
                binding["station_id"],
                binding["author"],
                binding["created_at"],
            ),
        )


def _migration_v12(conn: sqlite3.Connection) -> None:
    """Carry the chassis size in the current-device projection."""
    if not _has_column(conn, "proj_device_current", "size"):
        conn.execute("ALTER TABLE proj_device_current ADD COLUMN size INTEGER")


def _migration_v13(conn: sqlite3.Connection) -> None:
    """Physical slot identity and redundancy events."""
    if not _has_column(conn, "observation", "slot_key"):
        conn.execute("ALTER TABLE observation ADD COLUMN slot_key TEXT")
    if not _has_column(conn, "placement", "slot_key"):
        conn.execute("ALTER TABLE placement ADD COLUMN slot_key TEXT")
    if not _has_column(conn, "proj_placement_current", "slot_key"):
        conn.execute("ALTER TABLE proj_placement_current ADD COLUMN slot_key TEXT")

    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS ix_obs_slot_time
            ON observation(slot_key, hlc DESC) WHERE slot_key IS NOT NULL;
        CREATE INDEX IF NOT EXISTS ix_placement_slot
            ON placement(slot_key, hlc DESC) WHERE slot_key IS NOT NULL;
        CREATE TABLE IF NOT EXISTS topology_event (
            event_id    TEXT PRIMARY KEY,
            system_id   TEXT NOT NULL REFERENCES system(system_id),
            kind        TEXT NOT NULL CHECK (kind IN ('redundancy_switch')),
            hlc         TEXT NOT NULL,
            observed_at INTEGER NOT NULL,
            scan_id     TEXT REFERENCES scan(scan_id),
            station_id  TEXT NOT NULL REFERENCES station(station_id),
            payload_json TEXT NOT NULL DEFAULT '{}',
            UNIQUE (scan_id, kind)
        ) STRICT;
        CREATE INDEX IF NOT EXISTS ix_topology_event_system
            ON topology_event(system_id, hlc DESC);
        DROP VIEW IF EXISTS v_placement_current;
        DROP VIEW IF EXISTS v_placement_interval;
        CREATE VIEW v_placement_interval AS
        SELECT device_id, hlc, valid_from,
               LEAD(valid_from) OVER (PARTITION BY device_id ORDER BY hlc) AS valid_to,
               location_id, slot_key, life_status, source, author, scan_id
        FROM placement;
        CREATE VIEW v_placement_current AS
        SELECT * FROM v_placement_interval WHERE valid_to IS NULL;
        """
    )

    _backfill_slot_keys(conn)

    from irt.db.topology import detect_redundancy_switches

    detect_redundancy_switches(conn)


def _backfill_slot_keys(conn: sqlite3.Connection, *, only_missing: bool = True) -> None:
    """Derive s:<chassis serial>:<slot> for existing observations/placements."""
    conn.execute("DROP TRIGGER IF EXISTS trg_observation_no_update")
    conn.execute("DROP TRIGGER IF EXISTS trg_placement_no_update")

    def chassis_serial(
        system_id: str, address: str, hlc: str, scan_id: str | None = None
    ) -> str | None:
        if scan_id:
            row = conn.execute(
                """
                SELECT serial FROM chassis_observation
                WHERE scan_id = ? AND system_id = ? AND address = ?
                  AND serial IS NOT NULL
                ORDER BY hlc DESC LIMIT 1
                """,
                (scan_id, system_id, address),
            ).fetchone()
            if row is not None:
                return row["serial"]
        row = conn.execute(
            """
            SELECT serial FROM chassis_observation
            WHERE system_id = ? AND address = ? AND hlc <= ?
              AND serial IS NOT NULL
            ORDER BY hlc DESC LIMIT 1
            """,
            (system_id, address, hlc),
        ).fetchone()
        return row["serial"] if row else None

    def slot_key(
        system_id: str, address: str, hlc: str, scan_id: str | None = None
    ) -> str | None:
        if not address:
            return None
        if address.startswith("bp/"):
            chassis, tail = "", address[3:]
        elif "/bp/" in address:
            chassis, _, tail = address.rpartition("/bp/")
        else:
            return None
        if not tail.isdigit():
            return None
        serial = chassis_serial(system_id, chassis, hlc, scan_id)
        if serial:
            return f"s:{serial.upper()}:{int(tail)}"
        return f"a:{address}"

    filter_sql = "slot_key IS NULL" if only_missing else "1 = 1"
    observations = conn.execute(
        "SELECT obs_id, scan_id, system_id, address, hlc FROM observation "
        f"WHERE {filter_sql} AND kind = 'present'"
    ).fetchall()
    for row in observations:
        key = slot_key(row["system_id"], row["address"], row["hlc"], row["scan_id"])
        if key:
            conn.execute(
                "UPDATE observation SET slot_key = ? WHERE obs_id = ?",
                (key, row["obs_id"]),
            )

    placements = conn.execute(
        f"""
        SELECT p.device_id, p.hlc, p.scan_id, p.location_id, n.system_id, n.address
        FROM placement p JOIN node n ON n.node_id = p.location_id
        WHERE {filter_sql}
        """
    ).fetchall()
    for row in placements:
        key = slot_key(row["system_id"], row["address"], row["hlc"], row["scan_id"])
        if key:
            conn.execute(
                "UPDATE placement SET slot_key = ? "
                "WHERE device_id = ? AND hlc = ?",
                (key, row["device_id"], row["hlc"]),
            )


def _migration_v14(conn: sqlite3.Connection) -> None:
    """Backfill slot keys for root-level slots (bp/N without a leading slash)."""
    _backfill_slot_keys(conn)


def _migration_v15(conn: sqlite3.Connection) -> None:
    """Recompute slot keys that v13 wrote with the old root-slot bug."""
    _backfill_slot_keys(conn, only_missing=False)


def _migration_v16(conn: sqlite3.Connection) -> None:
    """Resolve chassis serials by scan_id first; HLC bases can differ."""
    _backfill_slot_keys(conn, only_missing=False)


def _migration_v17(conn: sqlite3.Connection) -> None:
    """Move chassis names from logical nodes to the physical chassis asset.

    A name must follow the serial, not the address: after a redundancy switch
    the same address hosts the partner chassis.
    """
    rows = conn.execute(
        """
        SELECT d.entity_id, d.value_json, d.hlc, d.station_id, d.author,
               n.kind, n.system_id, n.address
        FROM proj_declared_latest d
        JOIN node n ON n.node_id = d.entity_id
        WHERE d.entity_type = 'node' AND d.field = 'name'
          AND n.kind IN ('chassis', 'segment')
        """
    ).fetchall()
    for row in rows:
        observation = conn.execute(
            """
            SELECT device_id FROM chassis_observation
            WHERE system_id = ? AND address = ? AND hlc <= ?
              AND device_id IS NOT NULL
            ORDER BY hlc DESC LIMIT 1
            """,
            (row["system_id"], row["address"], row["hlc"]),
        ).fetchone()
        if observation is None:
            continue
        existing = conn.execute(
            """
            SELECT 1 FROM declared WHERE entity_type = 'device' AND field = 'name'
              AND entity_id = ?
            """,
            (observation["device_id"],),
        ).fetchone()
        if existing is not None:
            continue
        conn.execute(
            """
            INSERT INTO declared
                (dec_id, entity_type, entity_id, field, value_json, hlc,
                 station_id, author, created_at)
            VALUES (?, 'device', ?, 'name', ?, ?, ?, ?, ?)
            """,
            (
                f"migrated-name-{observation['device_id']}",
                observation["device_id"],
                row["value_json"],
                row["hlc"],
                row["station_id"],
                row["author"],
                0,
            ),
        )


def _migration_v18(conn: sqlite3.Connection) -> None:
    """Store RSLinx-style enrichment: module name, program name, CN node."""
    columns = {
        "module_name": "TEXT",
        "program_name": "TEXT",
        "cn_node": "INTEGER",
    }
    for table in ("device_state", "proj_device_current"):
        for name, sql_type in columns.items():
            if not _has_column(conn, table, name):
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}")
    conn.executescript(
        """
        DROP VIEW IF EXISTS v_device_state_current;
        DROP VIEW IF EXISTS v_device_state_interval;
        CREATE VIEW v_device_state_interval AS
        SELECT device_id,
               hlc,
               valid_from,
               LEAD(valid_from) OVER (PARTITION BY device_id ORDER BY hlc) AS valid_to,
               model, firmware, hw_rev, status, size,
               module_name, program_name, cn_node,
               source, author, scan_id
        FROM device_state;
        CREATE VIEW v_device_state_current AS
        SELECT * FROM v_device_state_interval WHERE valid_to IS NULL;
        """
    )


def _migration_v19(conn: sqlite3.Connection) -> None:
    """Remove chassis loop duplicates produced by one scan.

    A ControlNet route can lead back to an already scanned chassis.  Such a
    scan produced several chassis_observation rows for one serial.  When the
    serial already has an older observation, drop the whole duplicate group;
    otherwise keep the shortest address.  Placements written by the same scan
    are removed too, so the last valid location becomes current again.
    """
    groups = conn.execute(
        """
        SELECT system_id, scan_id, UPPER(serial) AS serial, MIN(hlc) AS min_hlc
        FROM chassis_observation
        WHERE serial IS NOT NULL AND serial <> ''
        GROUP BY system_id, scan_id, UPPER(serial)
        HAVING COUNT(*) > 1
        """
    ).fetchall()
    if not groups:
        return

    conn.execute("DROP TRIGGER IF EXISTS trg_chassis_observation_no_delete")
    conn.execute("DROP TRIGGER IF EXISTS trg_placement_no_delete")
    for group in groups:
        rows = conn.execute(
            """
            SELECT obs_id, address, device_id, hlc
            FROM chassis_observation
            WHERE system_id = ? AND scan_id = ? AND UPPER(serial) = ?
            ORDER BY LENGTH(address), address, hlc
            """,
            (group["system_id"], group["scan_id"], group["serial"]),
        ).fetchall()
        earlier = conn.execute(
            """
            SELECT 1 FROM chassis_observation
            WHERE system_id = ? AND UPPER(serial) = ? AND hlc < ?
            LIMIT 1
            """,
            (group["system_id"], group["serial"], group["min_hlc"]),
        ).fetchone()
        keep = None if earlier is not None else (
            rows[0]["obs_id"] if rows else None
        )
        for row in rows:
            if row["obs_id"] == keep:
                continue
            conn.execute(
                """
                DELETE FROM placement
                WHERE scan_id = ? AND device_id = ?
                  AND location_id IN (
                      SELECT node_id FROM node
                      WHERE system_id = ? AND address = ?
                  )
                """,
                (
                    group["scan_id"],
                    row["device_id"],
                    group["system_id"],
                    row["address"],
                ),
            )
            conn.execute(
                "DELETE FROM chassis_observation WHERE obs_id = ?",
                (row["obs_id"],),
            )

    from irt.db.projections import rebuild

    rebuild(conn)


def _migration_v20(conn: sqlite3.Connection) -> None:
    """Move chassis names back to the logical chassis node.

    A chassis name identifies a position in the plant structure (system and
    CIP address), not the physical backplane serial: replacing a chassis must
    keep its name.  Redundant chassis are an exception and keep their name on
    the confirmed device, but the node copy is still useful as a fallback and
    for ordinary chassis.
    """
    from irt.db.projections import rebuild
    from irt.domain.hlc import MAX_COUNTER, decode, encode

    names = conn.execute(
        """
        SELECT d.entity_id AS device_id, d.value_json, d.hlc, d.station_id,
               d.author
        FROM proj_declared_latest d
        JOIN device dv ON dv.device_id = d.entity_id
        WHERE d.entity_type = 'device' AND d.field = 'name'
          AND dv.kind = 'chassis'
        """
    ).fetchall()
    for name in names:
        positions = conn.execute(
            """
            SELECT system_id, address FROM v_chassis_current
            WHERE device_id = ?
            """,
            (name["device_id"],),
        ).fetchall()
        if not positions:
            last = conn.execute(
                """
                SELECT system_id, address FROM chassis_observation
                WHERE device_id = ?
                ORDER BY hlc DESC, observed_at DESC
                LIMIT 1
                """,
                (name["device_id"],),
            ).fetchone()
            positions = [last] if last is not None else []
        for position in positions:
            node = conn.execute(
                """
                SELECT node_id FROM node
                WHERE system_id = ? AND address = ?
                  AND kind IN ('chassis', 'segment')
                """,
                (position["system_id"], position["address"]),
            ).fetchone()
            if node is None:
                continue
            existing = conn.execute(
                """
                SELECT hlc, value_json FROM proj_declared_latest
                WHERE entity_type = 'node' AND entity_id = ? AND field = 'name'
                """,
                (node["node_id"],),
            ).fetchone()
            if existing is not None:
                if existing["value_json"] == name["value_json"]:
                    continue
                if existing["hlc"] > name["hlc"]:
                    continue
            physical, counter = decode(name["hlc"])
            if counter >= MAX_COUNTER:
                hlc = encode(physical + 1, 0)
            else:
                hlc = encode(physical, counter + 1)
            conn.execute(
                """
                INSERT OR IGNORE INTO declared
                    (dec_id, entity_type, entity_id, field, value_json, hlc,
                     station_id, author, created_at)
                VALUES (?, 'node', ?, 'name', ?, ?, ?, ?, 0)
                """,
                (
                    f"migrated-name-node-{node['node_id']}",
                    node["node_id"],
                    name["value_json"],
                    hlc,
                    name["station_id"],
                    name["author"],
                ),
            )

    rebuild(conn)


MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {
    1: _migration_v1,
    2: _migration_v2,
    3: _migration_v3,
    4: _migration_v4,
    5: _migration_v5,
    6: _migration_v6,
    7: _migration_v7,
    8: _migration_v8,
    9: _migration_v9,
    10: _migration_v10,
    11: _migration_v11,
    12: _migration_v12,
    13: _migration_v13,
    14: _migration_v14,
    15: _migration_v15,
    16: _migration_v16,
    17: _migration_v17,
    18: _migration_v18,
    19: _migration_v19,
    20: _migration_v20,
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
    _create_validation_triggers(conn)
    return conn.execute("PRAGMA user_version").fetchone()[0]


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]
