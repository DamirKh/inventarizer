from __future__ import annotations

import sqlite3

import pytest

from irt.db.migrate import APPEND_ONLY_TABLES, migrate, schema_version


def table_names(conn) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {row["name"] for row in rows}


def test_migrate_is_idempotent(db):
    assert schema_version(db) == 17
    assert migrate(db) == 17
    assert schema_version(db) == 17


def test_core_tables_exist(db):
    names = table_names(db)
    expected = {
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
        "identity_conflict",
        "processed_batches",
        "proj_observed_current",
        "proj_device_current",
        "proj_placement_current",
        "proj_declared_latest",
    }
    assert expected <= names


def test_append_only_triggers_exist_for_every_synced_table(db):
    triggers = {
        row["name"]
        for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
    }
    for table in APPEND_ONLY_TABLES:
        assert f"trg_{table}_no_update" in triggers
        assert f"trg_{table}_no_delete" in triggers


def test_observation_cannot_be_updated_or_deleted(db, env, clock):
    from irt.db.repo import record_scan
    from irt.domain.models import ObservationDraft, ScanRecord

    scan = ScanRecord(
        scan_id="scn-1",
        station_id=env.station,
        system_id=env.system,
        started_at=env.now,
        finished_at=env.now,
    )
    record_scan(db, scan, [ObservationDraft(address="bp/0", kind="empty")], clock=clock)

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("UPDATE observation SET kind = 'present'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("DELETE FROM observation")


def test_foreign_keys_are_enforced(db, env, clock):
    from irt.db.repo import record_scan
    from irt.domain.models import ScanRecord

    scan = ScanRecord(
        scan_id="scn-1",
        station_id=env.station,
        system_id="missing-system",
        started_at=env.now,
        finished_at=env.now,
    )
    with pytest.raises(sqlite3.IntegrityError):
        record_scan(db, scan, [], clock=clock)


def test_one_observation_per_address_per_scan(db, env, clock):
    from irt.db.repo import record_scan
    from irt.domain.models import ObservationDraft, ScanRecord

    scan = ScanRecord(
        scan_id="scn-1",
        station_id=env.station,
        system_id=env.system,
        started_at=env.now,
        finished_at=env.now,
    )
    drafts = [
        ObservationDraft(address="bp/0", kind="empty"),
        ObservationDraft(address="bp/0", kind="empty"),
    ]
    with pytest.raises(sqlite3.IntegrityError):
        record_scan(db, scan, drafts, clock=clock)


def test_warehouse_nodes_have_no_system(db, env):
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            """
            INSERT INTO node (node_id, system_id, parent_id, kind, address, created_at)
            VALUES ('w1', ?, NULL, 'warehouse', 'w1', 0)
            """,
            (env.system,),
        )


def test_device_kind_is_validated(db, env):
    with pytest.raises(sqlite3.IntegrityError, match="invalid device kind"):
        db.execute(
            """
            INSERT INTO device (device_id, identity_key, kind, created_at, first_seen_at)
            VALUES ('bad', 'x:1', 'widget', 0, 0)
            """
        )


def test_device_identity_is_globally_unique(db, env):
    db.execute(
        """
        INSERT INTO device (device_id, identity_key, created_at, first_seen_at)
        VALUES ('d1', 'v:1:1C:AA', 0, 0)
        """
    )
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            """
            INSERT INTO device (device_id, identity_key, created_at, first_seen_at)
            VALUES ('d2', 'v:1:1C:AA', 0, 0)
            """
        )


def test_derived_intervals_are_ordered_by_hlc(db, env):
    db.execute(
        """
        INSERT INTO device (device_id, identity_key, created_at, first_seen_at)
        VALUES ('d1', 'v:1:1C:AA', 0, 0)
        """
    )
    for index, hlc in enumerate(
        ["000000000000001-000000", "000000000000010-000000", "000000000000010-000001"]
    ):
        db.execute(
            """
            INSERT INTO device_state (device_id, hlc, valid_from, firmware, source)
            VALUES ('d1', ?, ?, ?, 'manual')
            """,
            (hlc, index, f"fw-{index}"),
        )

    intervals = db.execute(
        "SELECT firmware, valid_from, valid_to FROM v_device_state_interval "
        "WHERE device_id = 'd1' ORDER BY hlc"
    ).fetchall()

    assert [row["firmware"] for row in intervals] == ["fw-0", "fw-1", "fw-2"]
    assert intervals[0]["valid_to"] == 1
    assert intervals[2]["valid_to"] is None
    assert [row["firmware"] for row in db.execute("SELECT * FROM v_device_state_current")] == [
        "fw-2"
    ]


def test_migration_v3_rebuilds_the_node_hierarchy(tmp_path):
    from irt.db.connect import connect
    from irt.db.repo import ensure_node, ensure_system

    conn = connect(tmp_path / "v2.db")
    migrate(conn, target=2)
    ensure_system(conn, "sys-1", created_at=0)
    for node_id, address in (
        ("n-root", ""),
        ("n-slot", "bp/2"),
        ("n-cnet", "bp/2/cnet/1"),
        ("n-remote", "bp/2/cnet/1/bp/0"),
    ):
        ensure_node(
            conn,
            node_id,
            kind="chassis" if address == "" else "slot",
            address=address,
            system_id="sys-1",
            parent_id="n-root" if address else None,
            created_at=0,
        )

    migrate(conn)

    parents = {
        row["address"]: row["parent_id"]
        for row in conn.execute("SELECT address, parent_id FROM node")
    }
    assert parents[""] is None
    assert parents["bp/2"] == "n-root"
    assert parents["bp/2/cnet/1"] == "n-slot"
    assert parents["bp/2/cnet/1/bp/0"] == "n-cnet"
    conn.close()


def test_migration_v9_removes_a_missed_emulated_chassis(tmp_path):
    from irt.db.connect import connect
    from irt.db.repo import ensure_node, ensure_station, ensure_system

    conn = connect(tmp_path / "v8.db")
    migrate(conn, target=8)
    ensure_station(conn, "sta", "Station", created_at=0)
    ensure_system(conn, "sys", created_at=0)
    ensure_node(conn, "n0", kind="chassis", address="", system_id="sys", created_at=0)
    conn.execute(
        "INSERT INTO scan (scan_id, station_id, system_id, started_at, finished_at, status) "
        "VALUES ('scn', 'sta', 'sys', 0, 0, 'legacy')"
    )
    conn.execute(
        """
        INSERT INTO observation
            (obs_id, scan_id, station_id, system_id, observed_at, hlc, address,
             device_key, kind, attrs_json, attrs_hash)
        VALUES ('o1', 'scn', 'sta', 'sys', 0, '000000000000000-000001', '',
                'v:1:1C:010DE031', 'present',
                '{"serial":"010de031","product_name":"1784-PCIC"}', 'h')
        """
    )
    conn.execute(
        """
        INSERT INTO device (device_id, identity_key, kind, serial, created_at, first_seen_at)
        VALUES ('d1', 'c:FEF21FCE', 'chassis', 'FEF21FCE', 0, 0)
        """
    )
    conn.execute(
        """
        INSERT INTO chassis_observation
            (obs_id, scan_id, station_id, system_id, address, device_id, serial,
             size, major_rev, minor_rev, status, hlc, observed_at)
        VALUES ('c1', 'scn', 'sta', 'sys', '', 'd1', 'FEF21FCE', NULL, 0, 0, NULL,
                '000000000000000-000002', 0)
        """
    )

    migrate(conn)

    assert conn.execute("SELECT COUNT(*) FROM device WHERE device_id = 'd1'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM chassis_observation").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM node WHERE node_id = 'n0'").fetchone()[0] == 1
    conn.close()
