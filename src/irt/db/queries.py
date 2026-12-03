"""Read queries and declared-value helpers used by the UI and CLI."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from irt.db.projections import rebuild
from irt.db.repo import append_declared
from irt.domain.hardware import is_flex_adapter, is_virtual_backplane
from irt.domain.hlc import HLC
from irt.domain.ids import new_id
from irt.domain.models import DeclaredRecord


@dataclass(frozen=True, slots=True)
class SystemSummary:
    system_id: str
    name: str
    entry_point: str | None
    devices: int
    last_scan: int | None
    nodes: int


def _json_text(value: str | None, default: str = "") -> str:
    if not value:
        return default
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return default
    return parsed if isinstance(parsed, str) else default


def list_systems(conn: sqlite3.Connection) -> list[SystemSummary]:
    rows = conn.execute(
        """
        SELECT s.system_id,
               s.entry_point,
               (SELECT value_json FROM proj_declared_latest d
                 WHERE d.entity_type = 'system' AND d.entity_id = s.system_id
                   AND d.field = 'name') AS name_json,
               (SELECT COUNT(*) FROM proj_observed_current o
                 WHERE o.system_id = s.system_id AND o.kind = 'present') AS devices,
               (SELECT MAX(finished_at) FROM scan WHERE system_id = s.system_id) AS last_scan,
               (SELECT COUNT(*) FROM node n WHERE n.system_id = s.system_id) AS nodes
        FROM system s
        """
    ).fetchall()
    result = [
        SystemSummary(
            system_id=row["system_id"],
            name=_json_text(row["name_json"], row["system_id"]),
            entry_point=row["entry_point"],
            devices=row["devices"],
            last_scan=row["last_scan"],
            nodes=row["nodes"],
        )
        for row in rows
    ]
    return sorted(result, key=lambda item: item.name.lower())


def node_names(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute(
        """
        SELECT entity_id, value_json FROM proj_declared_latest
        WHERE entity_type = 'node' AND field = 'name'
        """
    ).fetchall()
    return {row["entity_id"]: _json_text(row["value_json"]) for row in rows}


def device_names(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute(
        """
        SELECT entity_id, value_json FROM proj_declared_latest
        WHERE entity_type = 'device' AND field = 'name'
        """
    ).fetchall()
    return {row["entity_id"]: _json_text(row["value_json"]) for row in rows}


def declared_values(
    conn: sqlite3.Connection, entity_type: str, field: str
) -> dict[str, str]:
    rows = conn.execute(
        """
        SELECT entity_id, value_json FROM proj_declared_latest
        WHERE entity_type = ? AND field = ?
        """,
        (entity_type, field),
    ).fetchall()
    return {row["entity_id"]: _json_text(row["value_json"]) for row in rows}


def chassis_by_serial(conn: sqlite3.Connection) -> dict[str, dict]:
    """Current chassis positions keyed by normalised backplane serial."""
    rows = conn.execute(
        """
        SELECT ch.system_id, ch.address, ch.device_id, ch.serial
        FROM v_chassis_current ch
        WHERE ch.device_id IS NOT NULL AND ch.serial IS NOT NULL
        """
    ).fetchall()
    result: dict[str, dict] = {}
    for row in rows:
        serial = (row["serial"] or "").strip().upper()
        if serial and serial not in result:
            result[serial] = dict(row)
    return result


def redundancy_groups(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    """Confirmed redundant chassis grouped by their redundancy_group value."""
    positions = declared_values(conn, "device", "redundancy_position")
    groups = declared_values(conn, "device", "redundancy_group")
    names = declared_values(conn, "device", "name")
    serials: dict[str, str] = {}
    for row in conn.execute("SELECT device_id, serial FROM device WHERE kind = 'chassis'"):
        serials[row["device_id"]] = row["serial"] or ""
    result: dict[str, list[dict]] = {}
    for device_id, position in positions.items():
        group = groups.get(device_id, "")
        if not group or position not in ("A", "B"):
            continue
        result.setdefault(group, []).append(
            {
                "device_id": device_id,
                "serial": serials.get(device_id, ""),
                "position": position,
                "name": names.get(device_id, ""),
            }
        )
    return result


def redundancy_candidates(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Serial pairs seen swapping addresses in a redundancy event."""
    pairs: set[tuple[str, str]] = set()
    for row in conn.execute(
        """
        SELECT payload_json FROM topology_event
        WHERE kind = 'redundancy_switch'
        """
    ):
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except json.JSONDecodeError:
            continue
        for pair in payload.get("pairs", []):
            first = str((pair.get("a") or {}).get("serial") or "").upper()
            second = str((pair.get("b") or {}).get("serial") or "").upper()
            if first and second and first != second:
                pairs.add(tuple(sorted((first, second))))
    return sorted(pairs)


def device_comments(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute(
        """
        SELECT entity_id, value_json FROM proj_declared_latest
        WHERE entity_type = 'device' AND field = 'comment'
        """
    ).fetchall()
    return {row["entity_id"]: _json_text(row["value_json"]) for row in rows}


def containers(conn: sqlite3.Connection, system_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT n.*, d.value_json AS name_json,
               (SELECT r.value_json FROM proj_declared_latest r
                 WHERE r.entity_type = 'node' AND r.entity_id = n.node_id
                   AND r.field = 'room') AS room_json
        FROM node n
        LEFT JOIN proj_declared_latest d
               ON d.entity_type = 'node' AND d.entity_id = n.node_id AND d.field = 'name'
        WHERE n.system_id = ? AND n.kind IN ('room', 'rack', 'panel')
        ORDER BY n.kind, n.created_at
        """,
        (system_id,),
    ).fetchall()


def location_catalog(conn: sqlite3.Connection, system_id: str) -> list[dict]:
    """Rooms and racks with names and resolved room membership."""
    nodes = {node["node_id"]: node for node in system_nodes(conn, system_id)}
    catalog: list[dict] = []
    for row in containers(conn, system_id):
        item = dict(row)
        item["name"] = _json_text(item.get("name_json"))
        if item["kind"] == "rack":
            if item.get("room_json") is None:
                room_id = None
                parent = nodes.get(item["parent_id"] or "")
                if parent is not None and parent["kind"] == "room":
                    room_id = parent["node_id"]
            else:
                room_id = _json_id(item["room_json"])
            item["room_id"] = room_id
        else:
            item["room_id"] = None
        catalog.append(item)
    return catalog


def _json_id(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, str) else None


def node_locations(
    conn: sqlite3.Connection, system_id: str
) -> dict[str, str | None]:
    """Current rack id per chassis node (NULL means explicitly cleared)."""
    rows = conn.execute(
        """
        SELECT d.entity_id, d.value_json
        FROM proj_declared_latest d
        JOIN node n ON n.node_id = d.entity_id
        WHERE d.entity_type = 'node' AND d.field = 'location'
          AND n.system_id = ?
        """,
        (system_id,),
    ).fetchall()
    result: dict[str, str | None] = {}
    for row in rows:
        try:
            result[row["entity_id"]] = json.loads(row["value_json"])
        except (TypeError, json.JSONDecodeError):
            result[row["entity_id"]] = None
    return result


def container_bindings(conn: sqlite3.Connection, system_id: str) -> dict[str, str | None]:
    rows = conn.execute(
        """
        SELECT b.node_id, b.container_id
        FROM v_node_binding_current b
        JOIN node n ON n.node_id = b.node_id
        WHERE n.system_id = ?
        """,
        (system_id,),
    ).fetchall()
    return {row["node_id"]: row["container_id"] for row in rows}


def container_path(conn: sqlite3.Connection, container_id: str) -> str | None:
    """Human path of a container, e.g. ``Rack 1 / Panel A``."""
    names = node_names(conn)
    parts: list[str] = []
    current = conn.execute(
        "SELECT node_id, parent_id FROM node WHERE node_id = ?", (container_id,)
    ).fetchone()
    seen: set[str] = set()
    while current is not None and current["node_id"] not in seen:
        seen.add(current["node_id"])
        label = names.get(current["node_id"])
        if label:
            parts.append(label)
        current = (
            conn.execute(
                "SELECT node_id, parent_id FROM node WHERE node_id = ?",
                (current["parent_id"],),
            ).fetchone()
            if current["parent_id"]
            else None
        )
    return " / ".join(reversed(parts)) or None


def chassis_by_address(
    conn: sqlite3.Connection, system_id: str
) -> dict[str, dict]:
    rows = conn.execute(
        """
        SELECT c.*, d.is_synthetic,
               n.node_id AS chassis_node_id,
               (SELECT dn.value_json FROM proj_declared_latest dn
                 WHERE dn.entity_type = 'node' AND dn.entity_id = n.node_id
                   AND dn.field = 'name') AS node_name_json,
               (SELECT dn.value_json FROM proj_declared_latest dn
                 WHERE dn.entity_type = 'device' AND dn.entity_id = c.device_id
                   AND dn.field = 'name') AS device_name_json,
               (SELECT dn.value_json FROM proj_declared_latest dn
                 WHERE dn.entity_type = 'device' AND dn.entity_id = c.device_id
                   AND dn.field = 'redundancy_position') AS redundancy_json
        FROM chassis_observation c
        LEFT JOIN node n ON n.system_id = c.system_id AND n.address = c.address
        LEFT JOIN device d ON d.device_id = c.device_id
        WHERE c.system_id = ?
          AND c.hlc = (
              SELECT MAX(x.hlc) FROM chassis_observation x
              WHERE x.system_id = c.system_id AND x.address = c.address
          )
        """,
        (system_id,),
    ).fetchall()
    result: dict[str, dict] = {}
    for row in rows:
        item = dict(row)
        item["name"] = _chassis_name(item)
        item["node_name"] = _json_text(item.get("node_name_json"))
        item["device_name"] = _json_text(item.get("device_name_json"))
        item["redundancy_position"] = _json_text(item.get("redundancy_json")) or None
        result[item["address"]] = item
    return result


def system_nodes(conn: sqlite3.Connection, system_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM node WHERE system_id = ? ORDER BY address", (system_id,)
    ).fetchall()


def set_declared_value(
    conn: sqlite3.Connection,
    *,
    entity_type: str,
    entity_id: str,
    field: str,
    value: str,
    station_id: str,
    clock: HLC,
    author: str | None = None,
) -> None:
    append_declared(
        conn,
        DeclaredRecord(
            dec_id=new_id(),
            entity_type=entity_type,
            entity_id=entity_id,
            field=field,
            value=value,
            hlc=clock.now(),
            station_id=station_id,
            created_at=clock_ms(clock),
            author=author,
        ),
    )
    rebuild(conn)


def clock_ms(clock: HLC) -> int:
    from irt.domain.hlc import decode

    last = clock.last
    return decode(last)[0] if last else 0


def scan_history(
    conn: sqlite3.Connection, system_id: str, limit: int = 10
) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT scan_id, started_at, finished_at, status, entry_point
        FROM scan WHERE system_id = ?
        ORDER BY finished_at DESC, scan_id DESC
        LIMIT ?
        """,
        (system_id, limit),
    ).fetchall()


def inventory(conn: sqlite3.Connection, system_id: str) -> list[dict]:
    """Modules and chassis as one list of assets for the table."""
    modules = conn.execute(
        """
        SELECT o.address,
               'module'          AS kind,
               o.kind            AS observed_kind,
               o.node_id,
               o.device_key,
               o.device_id,
               d.vendor,
               d.product_code,
               d.serial,
               d.is_synthetic,
               c.model,
               c.firmware,
               c.hw_rev,
               c.status          AS device_status,
               c.size,
               c.module_name,
               c.program_name,
               c.cn_node,
               o.attrs_json,
               o.observed_at,
               o.hlc,
               o.scan_id
        FROM proj_observed_current o
        LEFT JOIN device d ON d.device_id = o.device_id
        LEFT JOIN proj_device_current c ON c.device_id = o.device_id
        LEFT JOIN proj_placement_current p ON p.device_id = o.device_id
        WHERE o.system_id = ?
          AND (
              o.kind <> 'present'
              OR o.node_id IS NULL
              OR p.location_id IS NULL
              OR o.node_id = p.location_id
          )
        """,
        (system_id,),
    ).fetchall()
    by_address = {row["address"]: row for row in modules}
    modules = [
        row for row in modules if not _is_absent_adapter_slot(row, by_address)
    ]
    chassis = conn.execute(
        """
        SELECT ch.address,
               'chassis'         AS kind,
               'present'         AS observed_kind,
               n.node_id         AS node_id,
               NULL              AS device_key,
               ch.device_id,
               d.vendor,
               d.product_code,
               d.serial,
               d.is_synthetic,
               COALESCE(c.model, e.catalog) AS model,
               (SELECT dn.value_json FROM proj_declared_latest dn
                 WHERE dn.entity_type = 'node' AND dn.entity_id = n.node_id
                   AND dn.field = 'name') AS node_name_json,
               (SELECT dn.value_json FROM proj_declared_latest dn
                 WHERE dn.entity_type = 'device' AND dn.entity_id = ch.device_id
                   AND dn.field = 'name') AS device_name_json,
               (SELECT dn.value_json FROM proj_declared_latest dn
                 WHERE dn.entity_type = 'device' AND dn.entity_id = ch.device_id
                   AND dn.field = 'redundancy_position') AS redundancy_json,
               (SELECT dn.value_json FROM proj_declared_latest dn
                 WHERE dn.entity_type = 'device' AND dn.entity_id = ch.device_id
                   AND dn.field = 'redundancy_group') AS redundancy_group_json,
               NULL              AS firmware,
               c.hw_rev,
               c.status          AS device_status,
               ch.size,
               c.module_name,
               c.program_name,
               c.cn_node,
               '{}'              AS attrs_json,
               ch.observed_at,
               ch.hlc,
               ch.scan_id
        FROM v_chassis_current ch
        LEFT JOIN node n ON n.system_id = ch.system_id AND n.address = ch.address
        LEFT JOIN device d ON d.device_id = ch.device_id
        LEFT JOIN proj_device_current c ON c.device_id = ch.device_id
        LEFT JOIN v_latest_expectation e
               ON e.system_id = ch.system_id AND e.address = ch.address
        WHERE ch.system_id = ?
          AND (
              ch.device_id IS NULL
              OR ch.hlc = (
                  SELECT MAX(x.hlc) FROM v_chassis_current x
                  WHERE x.system_id = ch.system_id
                    AND x.device_id = ch.device_id
              )
          )
        """,
        (system_id,),
    ).fetchall()
    result = [dict(row) for row in modules]
    for row in chassis:
        item = dict(row)
        item["name"] = _chassis_name(item)
        item["node_name"] = _json_text(item.get("node_name_json"))
        item["device_name"] = _json_text(item.get("device_name_json"))
        item["redundancy_position"] = _json_text(item.get("redundancy_json")) or None
        item["redundancy_group"] = _json_text(item.get("redundancy_group_json")) or None
        result.append(item)
    return result


def _chassis_name(row: dict) -> str:
    """Resolve a chassis name: device for confirmed redundant, else node."""
    redundant = _declared_text(row, "redundancy_json", "redundancy_position")
    if redundant:
        return _declared_text(row, "device_name_json", "device_name")
    return _declared_text(row, "node_name_json", "node_name")


def _declared_text(row: dict, json_key: str, plain_key: str) -> str:
    if row.get(json_key) is not None:
        return _json_text(row.get(json_key))
    return str(row.get(plain_key) or "")


def _slot_parent_address(address: str) -> str | None:
    parts = address.split("/")
    if len(parts) >= 2 and parts[-2] == "bp" and parts[-1].isdigit():
        return "/".join(parts[:-2])
    return None


def _is_absent_adapter_slot(row, by_address: dict) -> bool:
    """Hide slots that do not exist as physical places.

    PCIC/RN15S adapters emulate a backplane: an unanswered probe means the
    module does not exist.  Flex adapters report a module list, so an empty
    placeholder is hidden, while ``no_response`` still records a real module
    that did not answer.
    """
    kind = row["observed_kind"]
    if kind == "present":
        return False
    parent = _slot_parent_address(row["address"])
    if parent is None:
        return False
    parent_row = by_address.get(parent)
    if parent_row is None:
        return False
    attrs = _load_attrs(parent_row["attrs_json"])
    code = attrs.get("product_code")
    name = attrs.get("product_name")
    if is_virtual_backplane(code, name):
        return kind in ("empty", "no_response")
    if is_flex_adapter(code, name):
        return kind == "empty"
    return False


def display_composition(rows) -> list[dict]:
    """Prepare inventory rows for the table.

    Adds the physical ``slot`` of every module and moves the entry adapter
    from the abstract root address to its real slot. A live scan records the
    entry module at ``""`` (the chassis entry point), while a migrated
    snapshot has it at ``bp/<slot>``. For the user both are the same physical
    slot, so the UI shows the adapter there.
    """
    items = [dict(row) for row in rows]
    occupied = {item["address"] for item in items if item["address"]}
    chassis_sizes = {
        item["address"]: item.get("size")
        for item in items
        if item.get("kind") == "chassis"
    }
    for item in items:
        item["slot"] = _display_slot(item, chassis_sizes, occupied)

    result: list[dict] = []
    for item in items:
        if item["address"] or item.get("kind", "module") != "module":
            result.append(item)
            continue
        slot = item.get("slot")
        if isinstance(slot, int) and 0 <= slot <= 254:
            address = f"bp/{slot}"
            if address not in occupied:
                item["address"] = address
                result.append(item)
            continue
        result.append(item)
    return result


def _display_slot(
    item: dict, chassis_sizes: dict[str, int | None], occupied: set[str]
) -> int | None:
    """Physical slot of a module row.

    Preference: the slot recorded by the scan, then the slot encoded in the
    address, then the only slot missing from a complete chassis scan. The last
    rule covers old snapshots of remote entry adapters: the scanner skips the
    entry slot but records every other slot, including empty ones.
    """
    if item.get("kind", "module") != "module":
        return None
    attrs = _load_attrs(item.get("attrs_json"))
    slot = attrs.get("slot")
    if isinstance(slot, int) and 0 <= slot <= 254:
        return slot
    address = item.get("address") or ""
    parsed = _slot_from_address(address)
    if parsed is not None:
        return parsed
    if address in chassis_sizes:
        return _missing_entry_slot(address, chassis_sizes[address], occupied)
    return None


def _slot_from_address(address: str) -> int | None:
    parts = address.split("/")
    if len(parts) >= 2 and parts[-2] == "bp" and parts[-1].isdigit():
        return int(parts[-1])
    return None


def _missing_entry_slot(
    address: str, size: int | None, occupied: set[str]
) -> int | None:
    if not size or size <= 0:
        return None
    missing: list[int] = []
    for slot in range(size):
        slot_address = f"{address}/bp/{slot}" if address else f"bp/{slot}"
        if slot_address not in occupied:
            missing.append(slot)
            if len(missing) > 1:
                return None
    return missing[0] if missing else None


def _load_attrs(text: str | None) -> dict:
    if not text:
        return {}
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}
