"""Topology events: redundancy switch detection.

A redundant pair swaps logical addresses when control passes to the partner
chassis. Every module stays in its physical slot, so address changes are not
moves. Only a strictly pairwise address swap between two chassis that both
carry a 1756-RM module is treated as a redundancy switch.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict

from irt.domain.hlc import encode
from irt.domain.ids import new_id
from irt.domain.jsonutil import canonical_json

RM_MARKER = "1756-RM"


def detect_redundancy_switches(
    conn: sqlite3.Connection, system_id: str | None = None
) -> int:
    systems = (
        [system_id]
        if system_id
        else [row["system_id"] for row in conn.execute("SELECT system_id FROM system")]
    )
    return sum(_detect_system(conn, sid) for sid in systems)


def _detect_system(conn: sqlite3.Connection, system_id: str) -> int:
    scans = conn.execute(
        """
        SELECT scan_id, station_id, finished_at FROM scan
        WHERE system_id = ? ORDER BY finished_at, scan_id
        """,
        (system_id,),
    ).fetchall()
    if len(scans) < 2:
        return 0

    chassis_rows: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in conn.execute(
        """
        SELECT c.*, s.finished_at FROM chassis_observation c
        JOIN scan s ON s.scan_id = c.scan_id
        WHERE c.system_id = ?
        ORDER BY s.finished_at, s.scan_id, c.hlc
        """,
        (system_id,),
    ):
        chassis_rows[row["scan_id"]].append(row)

    rm_devices = [
        row["identity_key"]
        for row in conn.execute(
            "SELECT identity_key FROM device WHERE kind = 'module' AND model LIKE ?",
            (f"%{RM_MARKER}%",),
        )
    ]
    rm_observations: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for key in rm_devices:
        for row in conn.execute(
            """
            SELECT address, hlc FROM observation
            WHERE device_key = ? AND system_id = ? AND kind = 'present'
            ORDER BY hlc
            """,
            (key, system_id),
        ):
            rm_observations[key].append(row)

    state: dict[str, str] = {}
    previous: dict[str, str] | None = None
    previous_rm: set[str] = set()
    created = 0

    for scan in scans:
        for row in chassis_rows.get(scan["scan_id"], ()):
            if row["serial"]:
                state[row["serial"].upper()] = row["address"]

        cutoff_row = conn.execute(
            "SELECT MAX(hlc) AS h FROM observation WHERE scan_id = ?",
            (scan["scan_id"],),
        ).fetchone()
        cutoff = cutoff_row["h"] if cutoff_row and cutoff_row["h"] else encode(
            scan["finished_at"], 999_999
        )
        by_address = {address: serial for serial, address in state.items()}
        rm_serials: set[str] = set()
        for rows in rm_observations.values():
            address = _latest_at(rows, cutoff)
            if not address or "/bp/" not in address:
                continue
            chassis_address = address.rpartition("/bp/")[0]
            serial = by_address.get(chassis_address)
            if serial:
                rm_serials.add(serial)

        if previous is not None:
            pairs = _swapped_pairs(previous, state, previous_rm | rm_serials)
            if pairs:
                payload = {
                    "pairs": pairs,
                    "rm_serials": sorted(previous_rm | rm_serials),
                }
                existing = conn.execute(
                    "SELECT 1 FROM topology_event WHERE scan_id = ? AND kind = ?",
                    (scan["scan_id"], "redundancy_switch"),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO topology_event
                            (event_id, system_id, kind, hlc, observed_at, scan_id,
                             station_id, payload_json)
                        VALUES (?, ?, 'redundancy_switch', ?, ?, ?, ?, ?)
                        """,
                        (
                            new_id(),
                            system_id,
                            cutoff,
                            scan["finished_at"],
                            scan["scan_id"],
                            scan["station_id"],
                            canonical_json(payload),
                        ),
                    )
                    created += 1

        previous = dict(state)
        previous_rm = rm_serials
    return created


def _latest_at(rows: list[sqlite3.Row], cutoff: str) -> str | None:
    result = None
    for row in rows:
        if row["hlc"] > cutoff:
            break
        result = row["address"]
    return result


def _swapped_pairs(
    before: dict[str, str], after: dict[str, str], rm_serials: set[str]
) -> list[dict]:
    by_old_address = {address: serial for serial, address in before.items()}
    changed = {
        serial: (before[serial], after[serial])
        for serial in before
        if serial in after and before[serial] != after[serial]
    }
    pairs: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for serial, (old_address, new_address) in changed.items():
        other = by_old_address.get(new_address)
        if other is None or other == serial or other in seen:
            continue
        if after.get(other) != old_address:
            continue
        if serial not in rm_serials or other not in rm_serials:
            continue
        seen.add(serial)
        seen.add(other)
        first, second = sorted((serial, other))
        pairs.append(
            {
                "a": {
                    "serial": first,
                    "from": before[first],
                    "to": after[first],
                },
                "b": {
                    "serial": second,
                    "from": before[second],
                    "to": after[second],
                },
            }
        )
    return pairs


def redundancy_events(
    conn: sqlite3.Connection, system_id: str, scan_id: str
) -> list[dict]:
    rows = conn.execute(
        """
        SELECT payload_json FROM topology_event
        WHERE system_id = ? AND scan_id = ? AND kind = 'redundancy_switch'
        ORDER BY hlc
        """,
        (system_id, scan_id),
    ).fetchall()
    result: list[dict] = []
    for row in rows:
        try:
            result.append(json.loads(row["payload_json"]))
        except json.JSONDecodeError:
            continue
    return result
