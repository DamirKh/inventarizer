"""Current-state projections.

Projections are disposable local caches built from append-only events. They
exist for two reasons:

* the UI needs "what is where right now" without scanning millions of events;
* some invariants (one device per slot) can only be enforced on derived data,
  because intervals themselves are never closed by UPDATE.

``rebuild`` is idempotent: it clears and recomputes every projection inside a
single transaction, so a crash never leaves a half-applied state.
"""

from __future__ import annotations

import json
import sqlite3

from irt.db.connect import transaction


class ProjectionConflict(RuntimeError):
    """Raised when events contradict a uniqueness invariant."""


_OBSERVED_CURRENT_SQL = """
INSERT INTO proj_observed_current
    (system_id, address, node_id, device_key, device_id, kind,
     attrs_json, attrs_hash, observed_at, hlc, scan_id)
SELECT o.system_id, o.address, o.node_id, o.device_key, d.device_id, o.kind,
       o.attrs_json, o.attrs_hash, o.observed_at, o.hlc, o.scan_id
FROM (
    SELECT obs.*,
           ROW_NUMBER() OVER (
               PARTITION BY system_id, address
               ORDER BY hlc DESC, station_id DESC
           ) AS rn
    FROM observation obs
) AS o
LEFT JOIN device d ON d.identity_key = o.device_key
WHERE o.rn = 1
"""

_DEVICE_CURRENT_SQL = """
INSERT INTO proj_device_current
    (device_id, model, firmware, hw_rev, status, valid_from, hlc, source)
SELECT device_id, model, firmware, hw_rev, status, valid_from, hlc, source
FROM (
    SELECT ds.*,
           ROW_NUMBER() OVER (PARTITION BY device_id ORDER BY hlc DESC) AS rn
    FROM device_state ds
) WHERE rn = 1
"""

_PLACEMENT_CURRENT_SQL = """
INSERT INTO proj_placement_current
    (device_id, location_id, life_status, valid_from, hlc, source)
SELECT device_id, location_id, life_status, valid_from, hlc, source
FROM (
    SELECT p.*,
           ROW_NUMBER() OVER (PARTITION BY device_id ORDER BY hlc DESC) AS rn
    FROM placement p
) WHERE rn = 1
"""

_DECLARED_LATEST_SQL = """
INSERT INTO proj_declared_latest
    (entity_type, entity_id, field, value_json, hlc, station_id, author)
SELECT entity_type, entity_id, field, value_json, hlc, station_id, author
FROM (
    SELECT d.*,
           ROW_NUMBER() OVER (
               PARTITION BY entity_type, entity_id, field
               ORDER BY hlc DESC, station_id DESC
           ) AS rn
    FROM declared d
) WHERE rn = 1
"""

_PROJECTION_TABLES = (
    "proj_observed_current",
    "proj_device_current",
    "proj_placement_current",
    "proj_declared_latest",
)


def rebuild(conn: sqlite3.Connection) -> None:
    """Recompute every projection from events."""
    with transaction(conn):
        for table in _PROJECTION_TABLES:
            conn.execute(f"DELETE FROM {table}")
        conn.execute(_OBSERVED_CURRENT_SQL)
        conn.execute(_DEVICE_CURRENT_SQL)
        conn.execute(_DECLARED_LATEST_SQL)
        try:
            conn.execute(_PLACEMENT_CURRENT_SQL)
        except sqlite3.IntegrityError as exc:
            raise ProjectionConflict(
                "two active placements share one location; resolve the conflict "
                "before rebuilding projections"
            ) from exc


def declared_value(conn: sqlite3.Connection, entity_type: str, entity_id: str, field: str):
    """Return the effective declared value for a field, or ``None``."""
    row = conn.execute(
        """
        SELECT value_json FROM proj_declared_latest
        WHERE entity_type = ? AND entity_id = ? AND field = ?
        """,
        (entity_type, entity_id, field),
    ).fetchone()
    if row is None:
        return None
    return json.loads(row["value_json"]) if row["value_json"] else None
