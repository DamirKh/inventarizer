-- Inventarizer schema, version 1.
--
-- Design rules (see docs/architecture.md):
--   * Every table that is synchronised between stations is APPEND-ONLY.
--     `migrate` creates BEFORE UPDATE / BEFORE DELETE triggers that raise.
--   * Intervals are never closed by UPDATE. They are derived from event
--     timestamps with window functions (v_device_state_interval, ...).
--   * `hlc` is a hybrid logical clock string, sortable with plain ORDER BY.
--   * Projections (proj_*) are local caches. They are rebuilt from events,
--     never synchronised, and may be updated or deleted freely.
--
-- Time unit: integer milliseconds since the Unix epoch.

CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) STRICT;

-- ---------------------------------------------------------------------------
-- Registries (append-only, synchronised)
-- ---------------------------------------------------------------------------

CREATE TABLE station (
    station_id TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    is_local   INTEGER NOT NULL DEFAULT 0 CHECK (is_local IN (0, 1))
) STRICT;

CREATE TABLE system (
    system_id   TEXT PRIMARY KEY,
    entry_point TEXT,
    created_at  INTEGER NOT NULL
) STRICT;

CREATE TABLE node (
    node_id    TEXT PRIMARY KEY,
    system_id  TEXT REFERENCES system(system_id),
    parent_id  TEXT REFERENCES node(node_id),
    kind       TEXT NOT NULL CHECK (kind IN (
                   'system', 'chassis', 'slot', 'segment', 'warehouse', 'shelf',
                   'room', 'rack', 'panel')),
    address    TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    CHECK ((kind IN ('warehouse', 'shelf')) = (system_id IS NULL)),
    UNIQUE (system_id, address)
) STRICT;

CREATE INDEX ix_node_parent ON node(parent_id);

-- Manual placement of a chassis into a rack/panel. Kept separate from
-- node.parent_id because parent_id is derived from the CIP address and must
-- not be rewritten when a chassis is moved between cabinets.
CREATE TABLE node_binding (
    node_id      TEXT NOT NULL REFERENCES node(node_id),
    container_id TEXT REFERENCES node(node_id),
    hlc          TEXT NOT NULL,
    station_id   TEXT NOT NULL REFERENCES station(station_id),
    author       TEXT,
    created_at   INTEGER NOT NULL,
    PRIMARY KEY (node_id, hlc)
) STRICT;

CREATE INDEX ix_node_binding_node ON node_binding(node_id, hlc DESC);

CREATE VIEW v_node_binding_current AS
SELECT node_id, container_id, hlc, station_id, author, created_at
FROM (
    SELECT b.*,
           ROW_NUMBER() OVER (
               PARTITION BY node_id ORDER BY hlc DESC, station_id DESC
           ) AS rn
    FROM node_binding b
) WHERE rn = 1;

CREATE TABLE device (
    device_id    TEXT PRIMARY KEY,
    identity_key TEXT NOT NULL UNIQUE,
    kind         TEXT NOT NULL DEFAULT 'module',
    vendor       INTEGER,
    product_code TEXT,
    serial       TEXT,
    model        TEXT,
    is_synthetic INTEGER NOT NULL DEFAULT 0 CHECK (is_synthetic IN (0, 1)),
    created_at   INTEGER NOT NULL,
    first_seen_at INTEGER NOT NULL
) STRICT;

CREATE INDEX ix_device_serial ON device(serial) WHERE serial IS NOT NULL;
CREATE INDEX ix_device_kind ON device(kind);
CREATE INDEX ix_device_model ON device(model) WHERE model IS NOT NULL;

-- ---------------------------------------------------------------------------
-- Scan facts (append-only, synchronised)
-- ---------------------------------------------------------------------------

CREATE TABLE scan (
    scan_id         TEXT PRIMARY KEY,
    station_id      TEXT NOT NULL REFERENCES station(station_id),
    system_id       TEXT NOT NULL REFERENCES system(system_id),
    started_at      INTEGER NOT NULL,
    finished_at     INTEGER NOT NULL,
    scanner_version TEXT,
    entry_point     TEXT,
    status          TEXT NOT NULL CHECK (status IN ('ok', 'partial', 'failed', 'legacy')),
    stats_json      TEXT NOT NULL DEFAULT '{}'
) STRICT;

CREATE INDEX ix_scan_system_time ON scan(system_id, started_at DESC);

-- Only deltas are stored: one row per address whose state changed since the
-- previous scan of the same system, plus one row per address that disappeared.
CREATE TABLE observation (
    obs_id      TEXT PRIMARY KEY,
    scan_id     TEXT NOT NULL REFERENCES scan(scan_id),
    station_id  TEXT NOT NULL REFERENCES station(station_id),
    system_id   TEXT NOT NULL REFERENCES system(system_id),
    observed_at INTEGER NOT NULL,
    hlc         TEXT NOT NULL,
    address     TEXT NOT NULL,
    node_id     TEXT REFERENCES node(node_id),
    device_key  TEXT,
    kind        TEXT NOT NULL CHECK (kind IN ('present', 'no_response', 'empty')),
    slot_key    TEXT,
    attrs_json  TEXT NOT NULL DEFAULT '{}',
    attrs_hash  TEXT NOT NULL,
    UNIQUE (scan_id, address)
) STRICT;

CREATE INDEX ix_obs_scan ON observation(scan_id);
CREATE INDEX ix_obs_address_time ON observation(system_id, address, hlc DESC);
CREATE INDEX ix_obs_device_time ON observation(device_key, hlc DESC) WHERE device_key IS NOT NULL;
CREATE INDEX ix_obs_slot_time ON observation(slot_key, hlc DESC) WHERE slot_key IS NOT NULL;

CREATE TABLE device_state (
    device_id  TEXT NOT NULL REFERENCES device(device_id),
    hlc        TEXT NOT NULL,
    valid_from INTEGER NOT NULL,
    model      TEXT,
    firmware   TEXT,
    hw_rev     TEXT,
    status     TEXT,
    size       INTEGER,
    module_name  TEXT,
    program_name TEXT,
    cn_node      INTEGER,
    source     TEXT NOT NULL CHECK (source IN ('scan', 'manual', 'l5x', 'legacy')),
    author     TEXT,
    scan_id    TEXT REFERENCES scan(scan_id),
    PRIMARY KEY (device_id, hlc)
) STRICT;

CREATE TABLE placement (
    device_id   TEXT NOT NULL REFERENCES device(device_id),
    hlc         TEXT NOT NULL,
    valid_from  INTEGER NOT NULL,
    location_id TEXT REFERENCES node(node_id),
    slot_key    TEXT,
    life_status TEXT NOT NULL CHECK (life_status IN (
                    'in_service', 'spare', 'repair', 'decommissioned')),
    source      TEXT NOT NULL CHECK (source IN ('scan', 'manual', 'legacy')),
    author      TEXT,
    scan_id     TEXT REFERENCES scan(scan_id),
    PRIMARY KEY (device_id, hlc)
) STRICT;

CREATE INDEX ix_placement_node ON placement(location_id, hlc DESC)
    WHERE location_id IS NOT NULL;
CREATE INDEX ix_placement_slot ON placement(slot_key, hlc DESC)
    WHERE slot_key IS NOT NULL;

-- Human decisions: names, comments, confirmations, "this is the same device".
-- The effective value is the row with the greatest (hlc, station_id).
CREATE TABLE declared (
    dec_id      TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL CHECK (entity_type IN ('device', 'node', 'system', 'placement')),
    entity_id   TEXT NOT NULL,
    field       TEXT NOT NULL,
    value_json  TEXT,
    hlc         TEXT NOT NULL,
    station_id  TEXT NOT NULL REFERENCES station(station_id),
    author      TEXT,
    created_at  INTEGER NOT NULL
) STRICT;

CREATE INDEX ix_declared_entity ON declared(entity_type, entity_id, field, hlc DESC);

-- Facts about a chassis itself (backplane object), as opposed to modules.
CREATE TABLE chassis_observation (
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

CREATE INDEX ix_chassis_address ON chassis_observation(system_id, address, hlc DESC);
CREATE INDEX ix_chassis_device ON chassis_observation(device_id);

CREATE VIEW v_chassis_current AS
SELECT obs_id, scan_id, station_id, system_id, address, device_id, serial, size,
       major_rev, minor_rev, status, hlc, observed_at
FROM (
    SELECT c.*,
           ROW_NUMBER() OVER (
               PARTITION BY system_id, address ORDER BY hlc DESC, station_id DESC
           ) AS rn
    FROM chassis_observation c
) WHERE rn = 1;

-- ---------------------------------------------------------------------------
-- Expectations from an L5X project (append-only, synchronised)
-- ---------------------------------------------------------------------------

CREATE TABLE l5x_import (
    import_id   TEXT PRIMARY KEY,
    system_id   TEXT NOT NULL REFERENCES system(system_id),
    filename    TEXT NOT NULL,
    file_hash   TEXT NOT NULL,
    imported_at INTEGER NOT NULL,
    station_id  TEXT NOT NULL REFERENCES station(station_id),
    controller  TEXT,
    UNIQUE (system_id, file_hash)
) STRICT;

CREATE TABLE expectation (
    exp_id           TEXT PRIMARY KEY,
    import_id        TEXT NOT NULL REFERENCES l5x_import(import_id),
    system_id        TEXT NOT NULL REFERENCES system(system_id),
    address          TEXT NOT NULL,
    parent_address   TEXT,
    name             TEXT,
    catalog          TEXT,
    vendor           INTEGER,
    product_code     TEXT,
    expected_present INTEGER NOT NULL DEFAULT 1 CHECK (expected_present IN (0, 1)),
    attrs_json       TEXT NOT NULL DEFAULT '{}',
    UNIQUE (import_id, address)
) STRICT;

-- Redundancy switches and other topology events (append-only, synchronised).
CREATE TABLE topology_event (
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

CREATE INDEX ix_topology_event_system ON topology_event(system_id, hlc DESC);

-- ---------------------------------------------------------------------------
-- Local state: mutable, never synchronised
-- ---------------------------------------------------------------------------

-- Devices whose identity could not be resolved automatically. Local to the
-- station that saw the conflict; resolution is a `declared` event.
CREATE TABLE identity_conflict (
    conflict_id     TEXT PRIMARY KEY,
    device_key      TEXT NOT NULL,
    candidates_json TEXT NOT NULL,
    seen_at         INTEGER NOT NULL,
    scan_id         TEXT REFERENCES scan(scan_id),
    resolved_at     INTEGER,
    resolution_json TEXT
) STRICT;

CREATE INDEX ix_identity_conflict_open ON identity_conflict(device_key)
    WHERE resolved_at IS NULL;

CREATE TABLE processed_batches (
    filename    TEXT PRIMARY KEY,
    imported_at INTEGER NOT NULL,
    rows        INTEGER NOT NULL DEFAULT 0,
    station_id  TEXT
) STRICT;

CREATE TABLE export_watermark (
    sink       TEXT PRIMARY KEY,
    exported_to TEXT NOT NULL,
    updated_at INTEGER NOT NULL
) STRICT;

-- Projections: cheap current-state caches, rebuilt by db.projections.rebuild.
CREATE TABLE proj_observed_current (
    system_id  TEXT NOT NULL,
    address    TEXT NOT NULL,
    node_id    TEXT,
    device_key TEXT,
    device_id  TEXT,
    kind       TEXT NOT NULL,
    attrs_json TEXT NOT NULL,
    attrs_hash TEXT NOT NULL,
    observed_at INTEGER NOT NULL,
    hlc        TEXT NOT NULL,
    scan_id    TEXT NOT NULL,
    PRIMARY KEY (system_id, address)
) STRICT;

CREATE TABLE proj_device_current (
    device_id  TEXT PRIMARY KEY,
    model      TEXT,
    firmware   TEXT,
    hw_rev     TEXT,
    status     TEXT,
    size       INTEGER,
    module_name  TEXT,
    program_name TEXT,
    cn_node      INTEGER,
    valid_from INTEGER NOT NULL,
    hlc        TEXT NOT NULL,
    source     TEXT NOT NULL
) STRICT;

-- Last known placement per device. location_id is intentionally not unique:
-- when a module is replaced, the old device keeps its last known slot until a
-- human moves it, so two devices may share it. Current occupancy is answered
-- by proj_observed_current, not by this table.
CREATE TABLE proj_placement_current (
    device_id   TEXT PRIMARY KEY,
    location_id TEXT,
    slot_key    TEXT,
    life_status TEXT NOT NULL,
    valid_from  INTEGER NOT NULL,
    hlc         TEXT NOT NULL,
    source      TEXT NOT NULL
) STRICT;

CREATE TABLE proj_declared_latest (
    entity_type TEXT NOT NULL,
    entity_id   TEXT NOT NULL,
    field       TEXT NOT NULL,
    value_json  TEXT,
    hlc         TEXT NOT NULL,
    station_id  TEXT NOT NULL,
    author      TEXT,
    PRIMARY KEY (entity_type, entity_id, field)
) STRICT;

-- ---------------------------------------------------------------------------
-- Views: derived intervals and current state
-- ---------------------------------------------------------------------------

CREATE VIEW v_device_state_interval AS
SELECT device_id,
       hlc,
       valid_from,
       LEAD(valid_from) OVER (PARTITION BY device_id ORDER BY hlc) AS valid_to,
       model, firmware, hw_rev, status, size, module_name, program_name,
       cn_node, source, author, scan_id
FROM device_state;

CREATE VIEW v_device_state_current AS
SELECT * FROM v_device_state_interval WHERE valid_to IS NULL;

CREATE VIEW v_placement_interval AS
SELECT device_id,
       hlc,
       valid_from,
       LEAD(valid_from) OVER (PARTITION BY device_id ORDER BY hlc) AS valid_to,
       location_id, slot_key, life_status, source, author, scan_id
FROM placement;

CREATE VIEW v_placement_current AS
SELECT * FROM v_placement_interval WHERE valid_to IS NULL;

CREATE VIEW v_latest_l5x_import AS
SELECT import_id, system_id, filename, file_hash, imported_at, station_id, controller
FROM (
    SELECT i.*,
           ROW_NUMBER() OVER (
               PARTITION BY system_id ORDER BY imported_at DESC, import_id DESC
           ) AS rn
    FROM l5x_import i
) WHERE rn = 1;

CREATE VIEW v_latest_expectation AS
SELECT e.*
FROM expectation e
JOIN v_latest_l5x_import l ON e.import_id = l.import_id;
