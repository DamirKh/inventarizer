"""Write and read access to the event store.

All writers are thin: they validate nothing that the schema can enforce, fill
identifiers and hashes, and append rows. Any derived state is refreshed by
``irt.db.projections.rebuild``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from typing import Any

from irt.domain.hlc import HLC
from irt.domain.identity import DeviceIdentity
from irt.domain.ids import new_id
from irt.domain.jsonutil import canonical_json, json_hash
from irt.domain.models import (
    DeclaredRecord,
    DeviceStateRecord,
    ObservationDraft,
    ObservationRecord,
    PlacementRecord,
    ScanRecord,
)

# ---------------------------------------------------------------------------
# Registries
# ---------------------------------------------------------------------------


def ensure_station(
    conn: sqlite3.Connection,
    station_id: str,
    name: str,
    *,
    created_at: int,
    is_local: bool = False,
) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO station (station_id, name, created_at, is_local)
        VALUES (?, ?, ?, ?)
        """,
        (station_id, name, created_at, int(is_local)),
    )


def ensure_system(
    conn: sqlite3.Connection,
    system_id: str,
    *,
    created_at: int,
    entry_point: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO system (system_id, entry_point, created_at)
        VALUES (?, ?, ?)
        """,
        (system_id, entry_point, created_at),
    )


def ensure_node(
    conn: sqlite3.Connection,
    node_id: str,
    *,
    kind: str,
    address: str,
    created_at: int,
    system_id: str | None = None,
    parent_id: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO node
            (node_id, system_id, parent_id, kind, address, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (node_id, system_id, parent_id, kind, address, created_at),
    )


def ensure_device(
    conn: sqlite3.Connection,
    identity: DeviceIdentity,
    *,
    device_id: str | None = None,
    created_at: int,
    first_seen_at: int,
    model: str | None = None,
    kind: str = "module",
) -> str:
    """Return the id of the device with this identity, creating it if needed."""
    row = conn.execute(
        "SELECT device_id FROM device WHERE identity_key = ?", (identity.key,)
    ).fetchone()
    if row is not None:
        return row["device_id"]

    identifier = device_id or new_id()
    conn.execute(
        """
        INSERT INTO device
            (device_id, identity_key, kind, vendor, product_code, serial, model,
             is_synthetic, created_at, first_seen_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            identifier,
            identity.key,
            kind,
            identity.vendor,
            identity.product_code,
            identity.serial,
            model,
            int(identity.is_synthetic),
            created_at,
            first_seen_at,
        ),
    )
    return identifier


# ---------------------------------------------------------------------------
# Scan facts
# ---------------------------------------------------------------------------


def record_scan(
    conn: sqlite3.Connection,
    scan: ScanRecord,
    observations: Iterable[ObservationDraft],
    *,
    clock: HLC,
    observed_at: int | None = None,
    event_time: int | None = None,
) -> int:
    """Append a scan header and its delta observations.

    The caller decides on the transaction; ``irt.db.apply.apply_scan`` wraps
    the whole scan in one so that a failure never leaves a half-applied scan.
    ``event_time`` overrides the wall clock for imported historical data.
    """
    drafts = list(observations)
    moment = observed_at if observed_at is not None else scan.finished_at
    count = 0

    conn.execute(
        """
        INSERT INTO scan
            (scan_id, station_id, system_id, started_at, finished_at,
             scanner_version, entry_point, status, stats_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            scan.scan_id,
            scan.station_id,
            scan.system_id,
            scan.started_at,
            scan.finished_at,
            scan.scanner_version,
            scan.entry_point,
            scan.status,
            canonical_json(dict(scan.stats)),
        ),
    )
    for draft in drafts:
        record = _observation_record(
            scan, draft, clock=clock, observed_at=moment, event_time=event_time
        )
        conn.execute(
            """
            INSERT INTO observation
                (obs_id, scan_id, station_id, system_id, observed_at, hlc,
                 address, node_id, device_key, kind, slot_key, attrs_json, attrs_hash)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.obs_id,
                record.scan_id,
                record.station_id,
                record.system_id,
                record.observed_at,
                record.hlc,
                record.address,
                record.node_id,
                record.device_key,
                record.kind,
                record.slot_key,
                record.attrs_json,
                record.attrs_hash,
            ),
        )
        count += 1
    return count


def _observation_record(
    scan: ScanRecord,
    draft: ObservationDraft,
    *,
    clock: HLC,
    observed_at: int,
    event_time: int | None = None,
) -> ObservationRecord:
    attrs = dict(draft.attrs)
    return ObservationRecord(
        obs_id=new_id(),
        scan_id=scan.scan_id,
        station_id=scan.station_id,
        system_id=scan.system_id,
        observed_at=observed_at,
        hlc=clock.now(event_time),
        address=draft.address,
        node_id=draft.node_id,
        device_key=draft.device_key,
        kind=draft.kind,
        attrs=attrs,
        attrs_json=canonical_json(attrs),
        attrs_hash=json_hash(attrs),
    )


def append_device_state(conn: sqlite3.Connection, record: DeviceStateRecord) -> None:
    conn.execute(
        """
        INSERT INTO device_state
            (device_id, hlc, valid_from, model, firmware, hw_rev, status, size,
             module_name, program_name, cn_node, source, author, scan_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            record.device_id,
            record.hlc,
            record.valid_from,
            record.model,
            record.firmware,
            record.hw_rev,
            record.status,
            record.size,
            record.module_name,
            record.program_name,
            record.cn_node,
            record.source,
            record.author,
            record.scan_id,
        ),
    )


def append_placement(conn: sqlite3.Connection, record: PlacementRecord) -> None:
    conn.execute(
        """
        INSERT INTO placement
            (device_id, hlc, valid_from, location_id, slot_key, life_status,
             source, author, scan_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            record.device_id,
            record.hlc,
            record.valid_from,
            record.location_id,
            record.slot_key,
            record.life_status,
            record.source,
            record.author,
            record.scan_id,
        ),
    )


def append_chassis_observation(
    conn: sqlite3.Connection,
    *,
    obs_id: str,
    scan_id: str,
    station_id: str,
    system_id: str,
    address: str,
    hlc: str,
    observed_at: int,
    device_id: str | None = None,
    serial: str | None = None,
    size: int | None = None,
    major_rev: int | None = None,
    minor_rev: int | None = None,
    status: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO chassis_observation
            (obs_id, scan_id, station_id, system_id, address, device_id, serial,
             size, major_rev, minor_rev, status, hlc, observed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            obs_id, scan_id, station_id, system_id, address, device_id, serial,
            size, major_rev, minor_rev, status, hlc, observed_at,
        ),
    )


def append_declared(conn: sqlite3.Connection, record: DeclaredRecord) -> None:
    conn.execute(
        """
        INSERT INTO declared
            (dec_id, entity_type, entity_id, field, value_json, hlc,
             station_id, author, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            record.dec_id,
            record.entity_type,
            record.entity_id,
            record.field,
            canonical_json(record.value),
            record.hlc,
            record.station_id,
            record.author,
            record.created_at,
        ),
    )


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


def current_composition(conn: sqlite3.Connection, system_id: str) -> list[sqlite3.Row]:
    """Current state of every known address in a system, ordered by depth."""
    return conn.execute(
        """
        SELECT o.address,
               o.kind        AS observed_kind,
               o.device_id,
               o.device_key,
               d.vendor,
               d.product_code,
               d.serial,
               d.is_synthetic,
               c.model,
               c.firmware,
               c.status      AS device_status,
               o.attrs_json,
               o.observed_at,
               o.hlc,
               o.scan_id
        FROM proj_observed_current o
        LEFT JOIN device d ON d.device_id = o.device_id
        LEFT JOIN proj_device_current c ON c.device_id = o.device_id
        WHERE o.system_id = ?
        """,
        (system_id,),
    ).fetchall()


def device_history(conn: sqlite3.Connection, device_id: str) -> dict[str, list[sqlite3.Row]]:
    state = conn.execute(
        "SELECT * FROM v_device_state_interval WHERE device_id = ? ORDER BY hlc",
        (device_id,),
    ).fetchall()
    placements = conn.execute(
        "SELECT * FROM v_placement_interval WHERE device_id = ? ORDER BY hlc",
        (device_id,),
    ).fetchall()
    return {"state": state, "placement": placements}


def open_identity_conflicts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM identity_conflict WHERE resolved_at IS NULL ORDER BY seen_at"
    ).fetchall()


def record_identity_conflict(
    conn: sqlite3.Connection,
    *,
    device_key: str,
    candidates: Iterable[dict[str, Any]],
    seen_at: int,
    scan_id: str | None = None,
) -> str:
    conflict_id = new_id()
    conn.execute(
        """
        INSERT INTO identity_conflict
            (conflict_id, device_key, candidates_json, seen_at, scan_id)
        VALUES (?, ?, ?, ?, ?)
        """,
        (conflict_id, device_key, canonical_json(list(candidates)), seen_at, scan_id),
    )
    return conflict_id


# ---------------------------------------------------------------------------
# Systems and nodes
# ---------------------------------------------------------------------------


def find_system_by_name(conn: sqlite3.Connection, name: str) -> str | None:
    """Resolve a human-facing system name through declared events."""
    row = conn.execute(
        """
        SELECT entity_id FROM declared
        WHERE entity_type = 'system' AND field = 'name' AND value_json = ?
        ORDER BY hlc DESC, station_id DESC
        LIMIT 1
        """,
        (canonical_json(name),),
    ).fetchone()
    return row["entity_id"] if row is not None else None


def ensure_system_named(
    conn: sqlite3.Connection,
    name: str,
    *,
    entry_point: str | None,
    station_id: str,
    hlc: str,
    created_at: int,
    author: str | None = None,
) -> str:
    """Return the id of the system with this name, creating it if necessary."""
    system_id = find_system_by_name(conn, name)
    if system_id is not None:
        return system_id

    system_id = new_id()
    ensure_system(conn, system_id, created_at=created_at, entry_point=entry_point)
    append_declared(
        conn,
        DeclaredRecord(
            dec_id=new_id(),
            entity_type="system",
            entity_id=system_id,
            field="name",
            value=name,
            hlc=hlc,
            station_id=station_id,
            created_at=created_at,
            author=author,
        ),
    )
    return system_id


def get_or_create_node(
    conn: sqlite3.Connection,
    *,
    system_id: str,
    address: str,
    kind: str,
    parent_id: str | None,
    created_at: int,
) -> str:
    """Return the node at ``address``, creating it only once."""
    row = conn.execute(
        "SELECT node_id FROM node WHERE system_id = ? AND address = ?",
        (system_id, address),
    ).fetchone()
    if row is not None:
        return row["node_id"]

    node_id = new_id()
    ensure_node(
        conn,
        node_id,
        kind=kind,
        address=address,
        created_at=created_at,
        system_id=system_id,
        parent_id=parent_id,
    )
    return node_id


def create_container(
    conn: sqlite3.Connection,
    *,
    system_id: str,
    kind: str,
    name: str,
    parent_id: str | None,
    station_id: str,
    hlc: str,
    created_at: int,
    author: str | None = None,
) -> str:
    """Create a rack or panel and give it a human name."""
    if kind not in ("room", "rack", "panel"):
        raise ValueError(f"unsupported container kind: {kind}")
    node_id = new_id()
    ensure_node(
        conn,
        node_id,
        kind=kind,
        address=f"{kind}:{node_id}",
        created_at=created_at,
        system_id=system_id,
        parent_id=parent_id,
    )
    if kind == "rack" and parent_id:
        # Room membership is an attribute, not a tree parent.
        append_declared(
            conn,
            DeclaredRecord(
                dec_id=new_id(),
                entity_type="node",
                entity_id=node_id,
                field="room",
                value=parent_id,
                hlc=hlc,
                station_id=station_id,
                created_at=created_at,
                author=author,
            ),
        )
    append_declared(
        conn,
        DeclaredRecord(
            dec_id=new_id(),
            entity_type="node",
            entity_id=node_id,
            field="name",
            value=name,
            hlc=hlc,
            station_id=station_id,
            created_at=created_at,
            author=author,
        ),
    )
    return node_id


def set_rack_room(
    conn: sqlite3.Connection,
    *,
    rack_id: str,
    room_id: str | None,
    station_id: str,
    hlc: str,
    created_at: int,
    author: str | None = None,
) -> None:
    append_declared(
        conn,
        DeclaredRecord(
            dec_id=new_id(),
            entity_type="node",
            entity_id=rack_id,
            field="room",
            value=room_id,
            hlc=hlc,
            station_id=station_id,
            created_at=created_at,
            author=author,
        ),
    )


def set_node_location(
    conn: sqlite3.Connection,
    *,
    node_id: str,
    rack_id: str | None,
    station_id: str,
    hlc: str,
    created_at: int,
    author: str | None = None,
) -> None:
    """Store the physical location of a chassis node (NULL clears it)."""
    append_declared(
        conn,
        DeclaredRecord(
            dec_id=new_id(),
            entity_type="node",
            entity_id=node_id,
            field="location",
            value=rack_id,
            hlc=hlc,
            station_id=station_id,
            created_at=created_at,
            author=author,
        ),
    )


def bind_node(
    conn: sqlite3.Connection,
    *,
    node_id: str,
    container_id: str | None,
    station_id: str,
    hlc: str,
    created_at: int,
    author: str | None = None,
) -> None:
    """Place a chassis into a rack/panel; NULL removes it from any container."""
    conn.execute(
        """
        INSERT INTO node_binding
            (node_id, container_id, hlc, station_id, author, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (node_id, container_id, hlc, station_id, author, created_at),
    )


def latest_observation(
    conn: sqlite3.Connection, system_id: str, address: str
) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT * FROM observation
        WHERE system_id = ? AND address = ?
        ORDER BY hlc DESC, station_id DESC
        LIMIT 1
        """,
        (system_id, address),
    ).fetchone()
