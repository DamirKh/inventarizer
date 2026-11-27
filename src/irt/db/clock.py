"""Persistent hybrid logical clock.

Without persistence, restarting the application would reset the counter for
the current millisecond and two events could share an HLC value. The last
value is stored in ``meta``, which is local and mutable on purpose.
"""

from __future__ import annotations

import sqlite3

from irt.db.connect import transaction
from irt.domain.hlc import HLC

META_KEY = "hlc"


def load_clock(conn: sqlite3.Connection, station_id: str) -> HLC:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (META_KEY,)).fetchone()
    if row is None:
        return HLC(station_id)
    return HLC.restore(station_id, row["value"])


def save_clock(conn: sqlite3.Connection, clock: HLC) -> None:
    value = clock.last
    if value is None:
        return
    with transaction(conn):
        conn.execute(
            """
            INSERT INTO meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (META_KEY, value),
        )
