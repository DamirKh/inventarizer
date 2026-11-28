"""Compare the two most recent scans of a system.

The scan itself stores only deltas, so a "snapshot at scan N" is produced by
replaying observations in scan order and keeping the last fact per address.
That is cheap (tens of thousands of rows) and avoids duplicating state.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

Change = Literal["added", "removed", "changed"]


@dataclass(frozen=True, slots=True)
class DiffEntry:
    change: Change
    address: str
    before: sqlite3.Row | None
    after: sqlite3.Row | None
    area: str = "module"


def scan_order(conn: sqlite3.Connection, system_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT scan_id, finished_at FROM scan
        WHERE system_id = ?
        ORDER BY finished_at, scan_id
        """,
        (system_id,),
    ).fetchall()


def snapshots(
    conn: sqlite3.Connection, system_id: str, targets: list[str]
) -> dict[str, dict[str, sqlite3.Row]]:
    """Replay all observations and capture state after each target scan."""
    rows = conn.execute(
        """
        SELECT o.*, s.finished_at, s.scan_id AS scan_id
        FROM observation o
        JOIN scan s ON s.scan_id = o.scan_id
        WHERE o.system_id = ?
        ORDER BY s.finished_at, s.scan_id, o.hlc
        """,
        (system_id,),
    ).fetchall()

    by_scan: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        by_scan[row["scan_id"]].append(row)

    target_set = set(targets)
    state: dict[str, sqlite3.Row] = {}
    result: dict[str, dict[str, sqlite3.Row]] = {}
    for scan in scan_order(conn, system_id):
        scan_id = scan["scan_id"]
        for row in by_scan.get(scan_id, ()):
            state[row["address"]] = row
        if scan_id in target_set:
            result[scan_id] = dict(state)
    return result


def chassis_snapshots(
    conn: sqlite3.Connection, system_id: str, targets: list[str]
) -> dict[str, dict[str, sqlite3.Row]]:
    rows = conn.execute(
        """
        SELECT c.*, s.finished_at
        FROM chassis_observation c
        JOIN scan s ON s.scan_id = c.scan_id
        WHERE c.system_id = ?
        ORDER BY s.finished_at, s.scan_id, c.hlc
        """,
        (system_id,),
    ).fetchall()
    by_scan: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        by_scan[row["scan_id"]].append(row)

    target_set = set(targets)
    state: dict[str, sqlite3.Row] = {}
    result: dict[str, dict[str, sqlite3.Row]] = {}
    for scan in scan_order(conn, system_id):
        scan_id = scan["scan_id"]
        for row in by_scan.get(scan_id, ()):
            state[row["address"]] = row
        if scan_id in target_set:
            result[scan_id] = dict(state)
    return result


def latest_scan_id(conn: sqlite3.Connection, system_id: str) -> str | None:
    scans = scan_order(conn, system_id)
    return scans[-1]["scan_id"] if scans else None


def diff_last_scans(
    conn: sqlite3.Connection, system_id: str
) -> tuple[dict[str, sqlite3.Row] | None, dict[str, sqlite3.Row] | None, list[DiffEntry]]:
    """Return (previous, current, entries) for the two latest scans."""
    scans = scan_order(conn, system_id)
    if not scans:
        return None, None, []
    current_id = scans[-1]["scan_id"]
    previous_id = scans[-2]["scan_id"] if len(scans) > 1 else None

    targets = [scan_id for scan_id in (previous_id, current_id) if scan_id]
    captured = snapshots(conn, system_id, targets)
    current = captured.get(current_id, {})
    previous = captured.get(previous_id, {}) if previous_id else {}

    entries: list[DiffEntry] = []
    for address in sorted(set(previous) | set(current)):
        before = previous.get(address)
        after = current.get(address)
        if before is None:
            entries.append(DiffEntry("added", address, None, after))
        elif after is None:
            entries.append(DiffEntry("removed", address, before, None))
        elif (
            before["kind"] != after["kind"]
            or before["attrs_hash"] != after["attrs_hash"]
            or before["device_key"] != after["device_key"]
        ):
            entries.append(DiffEntry("changed", address, before, after))

    chassis_captured = chassis_snapshots(conn, system_id, targets)
    chassis_current = chassis_captured.get(current_id, {})
    chassis_previous = chassis_captured.get(previous_id, {}) if previous_id else {}
    for address in sorted(set(chassis_previous) | set(chassis_current)):
        before = chassis_previous.get(address)
        after = chassis_current.get(address)
        if before is None:
            entries.append(DiffEntry("added", address, None, after, area="chassis"))
        elif after is None:
            entries.append(DiffEntry("removed", address, before, None, area="chassis"))
        elif (
            before["serial"] != after["serial"]
            or before["size"] != after["size"]
            or before["major_rev"] != after["major_rev"]
            or before["minor_rev"] != after["minor_rev"]
            or before["status"] != after["status"]
        ):
            entries.append(DiffEntry("changed", address, before, after, area="chassis"))

    return previous or None, current or None, entries
