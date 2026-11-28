"""Device timeline: appearances, moves, property changes, redundancy events."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from irt.db.topology import redundancy_events


@dataclass(frozen=True, slots=True)
class TimelineEntry:
    when: int
    kind: str
    value: str
    hlc: str = ""


def device_timeline(conn: sqlite3.Connection, device_id: str) -> list[TimelineEntry]:
    device = conn.execute(
        "SELECT kind, serial FROM device WHERE device_id = ?", (device_id,)
    ).fetchone()
    if device is None:
        return []

    entries: list[TimelineEntry] = []
    placements = conn.execute(
        """
        SELECT p.valid_from, p.hlc, p.slot_key, p.location_id, n.address
        FROM v_placement_interval p
        LEFT JOIN node n ON n.node_id = p.location_id
        WHERE p.device_id = ?
        ORDER BY p.hlc
        """,
        (device_id,),
    ).fetchall()

    first_slot: str | None = None
    previous_slot: str | None = None
    previous_address: str | None = None
    for index, row in enumerate(placements):
        slot = row["slot_key"]
        address = row["address"] or ""
        if index == 0:
            first_slot = slot
            predecessor = _predecessor(conn, device_id, slot, row["hlc"])
            value = _slot_label(slot, address)
            if predecessor:
                value = f"{value} [{predecessor}]"
            entries.append(TimelineEntry(row["valid_from"], "appeared", value, row["hlc"]))
        elif slot != previous_slot:
            entries.append(
                TimelineEntry(
                    row["valid_from"], "moved", _slot_label(slot, address), row["hlc"]
                )
            )
        elif address != previous_address:
            entries.append(
                TimelineEntry(
                    row["valid_from"], "address", address, row["hlc"]
                )
            )
        previous_slot = slot
        previous_address = address

    states = conn.execute(
        """
        SELECT valid_from, hlc, model, firmware, hw_rev, status, size
        FROM v_device_state_interval WHERE device_id = ? ORDER BY hlc
        """,
        (device_id,),
    ).fetchall()
    previous: sqlite3.Row | None = None
    fields = ("model", "firmware", "hw_rev", "status", "size")
    for row in states:
        if previous is None:
            for field in fields:
                value = row[field]
                if value not in (None, ""):
                    entries.append(
                        TimelineEntry(row["valid_from"], field, str(value), row["hlc"])
                    )
        else:
            for field in fields:
                if row[field] != previous[field] and row[field] not in (None, ""):
                    entries.append(
                        TimelineEntry(row["valid_from"], field, str(row[field]), row["hlc"])
                    )
        previous = row

    serial = (device["serial"] or "").upper()
    chassis_serials = {serial} if device["kind"] == "chassis" else set()
    if first_slot and first_slot.startswith("s:"):
        parts = first_slot.split(":")
        if len(parts) >= 3:
            chassis_serials.add(parts[1].upper())

    if device["kind"] == "chassis":
        systems = [
            row["system_id"]
            for row in conn.execute(
                "SELECT DISTINCT system_id FROM chassis_observation WHERE device_id = ?",
                (device_id,),
            )
        ]
    else:
        systems = [
            row["system_id"]
            for row in conn.execute(
                "SELECT DISTINCT o.system_id FROM observation o "
                "JOIN device d ON d.identity_key = o.device_key "
                "WHERE d.device_id = ?",
                (device_id,),
            )
        ]
    events: list[sqlite3.Row] = []
    if systems:
        placeholders = ",".join("?" * len(systems))
        events = conn.execute(
            f"""
            SELECT observed_at, payload_json FROM topology_event
            WHERE kind = 'redundancy_switch' AND system_id IN ({placeholders})
            ORDER BY observed_at
            """,
            systems,
        ).fetchall()
    for row in events:
        try:
            payload = json.loads(row["payload_json"])
        except json.JSONDecodeError:
            continue
        for pair in payload.get("pairs", []):
            a = pair.get("a", {})
            b = pair.get("b", {})
            pair_serials = {
                str(a.get("serial", "")).upper(),
                str(b.get("serial", "")).upper(),
            }
            if pair_serials & chassis_serials:
                entries.append(
                    TimelineEntry(
                        row["observed_at"],
                        "switch",
                        f'{a.get("serial")} ({a.get("from") or "root"}) <-> '
                        f'{b.get("serial")} ({b.get("from") or "root"})',
                    )
                )
                break

    entries.sort(key=lambda item: (item.when, item.kind))
    return entries


def _predecessor(
    conn: sqlite3.Connection, device_id: str, slot_key: str | None, hlc: str
) -> str | None:
    if not slot_key:
        return None
    row = conn.execute(
        """
        SELECT d.serial FROM placement p
        JOIN device d ON d.device_id = p.device_id
        WHERE p.slot_key = ? AND p.hlc < ? AND p.device_id != ?
        ORDER BY p.hlc DESC LIMIT 1
        """,
        (slot_key, hlc, device_id),
    ).fetchone()
    return row["serial"] if row else None


def _slot_label(slot_key: str | None, address: str) -> str:
    if slot_key and slot_key.startswith("s:"):
        _, serial, slot = slot_key.split(":", 2)
        return f"S/N {serial}, slot {slot}"
    if slot_key and slot_key.startswith("a:"):
        return slot_key[2:]
    return address or "unknown"


__all__ = ["TimelineEntry", "device_timeline", "redundancy_events"]
