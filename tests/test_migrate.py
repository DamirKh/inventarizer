from __future__ import annotations

import pickle
from pathlib import Path

import pytest

from irt.db.projections import rebuild
from irt.db.repo import find_system_by_name
from irt.migrate.legacy import (
    LegacyFormatError,
    discover_snapshots,
    load_snapshot,
    migrate_comments,
    migrate_snapshot,
    parse_comments,
)


def legacy_module(path: str, serial: str, *, name="1756-EN2T", product_code=28) -> dict:
    return {
        "vendor#": 1,
        "product_type#": 12,
        "product_code": product_code,
        "major": 2,
        "minor": 1,
        "status": b"P5",
        "serial": serial,
        "product_name": name,
        "vendor": "Rockwell Automation/Allen-Bradley",
        "product_type": "Communications Adapter",
        "rev": "2.1",
        "path": path,
        "system": "PlantA",
    }


def write_snapshot(path: Path, payload: dict) -> Path:
    with path.open("wb") as handle:
        pickle.dump(payload, handle)
    return path


@pytest.fixture
def snapshot_path(tmp_path):
    payload = {
        "entry_point": {},
        "module": {
            "aaaa1111": legacy_module("10.0.0.1/bp/2/cnet/6/bp/0", "aaaa1111"),
            "bbbb2222": legacy_module(
                "10.0.0.1/bp/2/cnet/6/bp/1", "bbbb2222", name="1756-IB32"
            ),
        },
        "bp": {},
        "cn_nodes": [],
    }
    return write_snapshot(tmp_path / "PlantA.data", payload)


def test_snapshot_is_parsed_into_relative_addresses(snapshot_path):
    snapshot = load_snapshot(snapshot_path)

    assert snapshot.system_name == "PlantA"
    assert snapshot.entry_point == "10.0.0.1"
    assert [module.address for module in snapshot.modules] == [
        "bp/2/cnet/6/bp/0",
        "bp/2/cnet/6/bp/1",
    ]
    assert snapshot.modules[0].attrs["serial"] == "aaaa1111"
    assert snapshot.modules[0].attrs["status"] == "5035"


def test_migration_creates_devices_and_is_idempotent(db, clock, snapshot_path):
    snapshot = load_snapshot(snapshot_path)

    first = migrate_snapshot(db, snapshot, station_id="legacy-x", clock=clock)
    rebuild(db)

    assert first.system_id is not None
    assert first.observations == 2
    assert first.devices_created == 2
    assert db.execute("SELECT COUNT(*) FROM device").fetchone()[0] == 2
    assert find_system_by_name(db, "PlantA") == first.system_id

    second = migrate_snapshot(db, snapshot, station_id="legacy-x", clock=clock)
    assert second.observations == 0
    assert second.devices_created == 0
    assert db.execute("SELECT COUNT(*) FROM scan").fetchone()[0] == 2
    assert db.execute("SELECT COUNT(*) FROM device").fetchone()[0] == 2


def test_legacy_source_is_recorded(db, clock, snapshot_path):
    migrate_snapshot(db, load_snapshot(snapshot_path), station_id="legacy-x", clock=clock)

    statuses = {row["status"] for row in db.execute("SELECT status FROM scan")}
    sources = {row["source"] for row in db.execute("SELECT source FROM placement")}
    assert statuses == {"legacy"}
    assert sources == {"legacy"}


def test_comments_are_matched_by_serial(db, clock, snapshot_path, tmp_path):
    migrate_snapshot(db, load_snapshot(snapshot_path), station_id="legacy-x", clock=clock)
    comments = tmp_path / "comments.txt"
    comments.write_text(
        "# legacy comments\n"
        "aaaa1111\n"
        "  first line\n"
        "  second line\n"
        "unknown99\n"
        "  orphan\n",
        encoding="utf-8",
    )

    matched, unmatched = migrate_comments(
        db, parse_comments(comments), station_id="legacy-x", clock=clock
    )

    assert matched == 1
    assert unmatched == ["unknown99"]
    row = db.execute(
        "SELECT value_json FROM proj_declared_latest WHERE field = 'comment'"
    ).fetchone()
    assert row["value_json"] == '"first line\\nsecond line"'


def test_empty_slots_are_recovered_from_a_mapped_backplane(tmp_path):
    payload = {
        "entry_point": {},
        "module": {"cccc3333": legacy_module("10.0.0.1/bp/2", "cccc3333")},
        "bp": {"cccc3333": {0: None, 1: "dddd4444", "bp": {"size": 2}}},
        "cn_nodes": [],
    }
    path = write_snapshot(tmp_path / "global.data", payload)

    snapshot = load_snapshot(path)

    assert "bp/0" in snapshot.empty_addresses
    assert "bp/1" not in snapshot.empty_addresses


def test_only_the_last_snapshot_per_system_is_discovered(tmp_path):
    write_snapshot(tmp_path / "global.data", {"module": {}, "bp": {}})
    write_snapshot(tmp_path / "PlantA.data", {"module": {}, "bp": {}})
    (tmp_path / "prev").mkdir()
    write_snapshot(tmp_path / "prev" / "PlantA.20241101.data", {"module": {}, "bp": {}})

    assert [path.name for path in discover_snapshots(tmp_path)] == ["PlantA.data"]


def test_unsafe_pickles_are_rejected(tmp_path):
    path = tmp_path / "evil.data"
    with path.open("wb") as handle:
        pickle.dump({"module": Path("/tmp")}, handle)

    with pytest.raises(LegacyFormatError):
        load_snapshot(path)


def test_unsupported_paths_are_reported(tmp_path):
    path = write_snapshot(
        tmp_path / "global.data",
        {"module": {"x": legacy_module("10.0.0.1/bp/abc", "x")}, "bp": {}},
    )
    snapshot = load_snapshot(path)
    assert snapshot.modules == []
    assert snapshot.warnings


def test_backplane_pseudo_modules_produce_empty_slots(tmp_path):
    backplane = {
        "vendor#": None,
        "product_type": "Backplane",
        "product_code": None,
        "major": 1,
        "minor": 1,
        "status": None,
        "serial": "000930e7",
        "product_name": "4 slots Backplane",
        "path": "/bp",
        "size": 4,
    }
    payload = {
        "module": {
            "P1/bp": backplane,
            "P1/bp/1": legacy_module("P1/bp/1", "aaaa1111"),
            "P1/bp/3": legacy_module("P1/bp/3", "bbbb2222"),
        },
        "bp": {},
    }
    snapshot = load_snapshot(write_snapshot(tmp_path / "P1.data", payload))

    assert [module.address for module in snapshot.modules] == ["bp/1", "bp/3"]
    assert snapshot.empty_addresses == ["bp/0", "bp/2"]


def test_remote_backplane_path_maps_to_its_chassis(tmp_path):
    backplane = {
        "product_type": "Backplane",
        "serial": "000930e8",
        "product_name": "2 slots Backplane",
        "path": "/bp/2/cnet/6/bp",
        "size": 2,
    }
    payload = {"module": {"x": backplane}, "bp": {}}
    snapshot = load_snapshot(write_snapshot(tmp_path / "P1.data", payload))

    assert snapshot.empty_addresses == ["bp/2/cnet/6/bp/0", "bp/2/cnet/6/bp/1"]


def test_main_config_gives_entry_points(tmp_path):
    from irt.migrate.legacy import load_main_config

    config = write_snapshot(
        tmp_path / "main_prog.cfg",
        [
            {"system_name": "P0023EA", "entry_point": "11.110.35.1"},
            {"system_name": "P0023HA", "entry_point": "11.110.36.1"},
            {"system_name": "broken"},
        ],
    )

    assert load_main_config(config) == {
        "P0023EA": "11.110.35.1",
        "P0023HA": "11.110.36.1",
    }


def test_historical_snapshots_do_not_duplicate_unchanged_state(db, tmp_path):
    from irt.domain.hlc import HLC, encode

    payload = {
        "module": {"x": legacy_module("10.0.0.1/bp/2", "aaaa1111")},
        "bp": {},
    }
    first = load_snapshot(
        write_snapshot(tmp_path / "P1.20240101_0000.data", payload), taken_at=1_000
    )
    second = load_snapshot(
        write_snapshot(tmp_path / "P1.20240102_0000.data", payload), taken_at=2_000
    )

    clock = HLC("legacy-x")
    migrate_snapshot(
        db, first, station_id="legacy-x", clock=clock, refresh_projections=False
    )
    migrate_snapshot(
        db, second, station_id="legacy-x", clock=clock, refresh_projections=False
    )

    assert db.execute("SELECT COUNT(*) FROM device_state").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM placement").fetchone()[0] == 1
    hlcs = [row["hlc"] for row in db.execute("SELECT hlc FROM observation ORDER BY hlc")]
    assert len(hlcs) == 1
    assert hlcs[0].startswith(encode(1_000, 0)[:15])


def test_prev_snapshots_are_discovered_in_chronological_order(tmp_path):
    write_snapshot(tmp_path / "P1.data", {"module": {}, "bp": {}})
    (tmp_path / "prev").mkdir()
    late = write_snapshot(tmp_path / "prev" / "P1.20240201_1200.data", {"module": {}, "bp": {}})
    early = write_snapshot(tmp_path / "prev" / "P1.20240101_0800.data", {"module": {}, "bp": {}})

    found = discover_snapshots(tmp_path, include_prev=True)

    assert found[0] == early
    assert found[1] == late
    assert found[-1].name == "P1.data"


def test_backplane_pseudo_module_becomes_chassis_facts(tmp_path):
    backplane = {
        "product_type": "Backplane",
        "serial": "000930e7",
        "major": 1,
        "minor": 1,
        "status": b"\x00",
        "size": 4,
        "path": "/bp",
    }
    snapshot = load_snapshot(
        write_snapshot(tmp_path / "P1.data", {"module": {"x": backplane}, "bp": {}})
    )

    assert len(snapshot.chassis) == 1
    chassis = snapshot.chassis[0]
    assert chassis.address == ""
    assert chassis.serial == "000930e7"
    assert chassis.size == 4
    assert chassis.major_rev == 1


def test_backfill_adds_chassis_to_an_already_imported_scan(db, clock, tmp_path):
    from irt.migrate.legacy import backfill_chassis, find_scan_by_file

    snapshot = load_snapshot(
        write_snapshot(
            tmp_path / "P1.data",
            {
                "module": {
                    "x": {
                        "product_type": "Backplane",
                        "serial": "000930e7",
                        "size": 4,
                        "path": "/bp",
                    }
                },
                "bp": {},
            },
        )
    )
    migrate_snapshot(db, snapshot, station_id="legacy-x", clock=clock)
    scan = find_scan_by_file(db, (snapshot.modules and "dummy") or "dummy", "P1.data")
    # The scan exists, chassis were written by apply_scan; backfill must be a no-op.
    system_id = db.execute("SELECT system_id FROM scan LIMIT 1").fetchone()[0]
    scan = find_scan_by_file(db, system_id, "P1.data")
    assert scan is not None
    before = db.execute("SELECT COUNT(*) FROM chassis_observation").fetchone()[0]
    assert backfill_chassis(db, snapshot, scan, system_id=system_id) == 0
    assert db.execute("SELECT COUNT(*) FROM chassis_observation").fetchone()[0] == before


def test_virtual_backplane_is_detected_by_inverted_serial(tmp_path):
    payload = {
        "module": {
            "pcic": legacy_module(
                "P1/bp/2/cnet/41", "010de031", name="1784-PCIC 4.10.42"
            ),
            "bp": {
                "product_type": "Backplane",
                "product_name": "Virtual Backplane",
                "serial": "fef21fce",
                "size": 0,
                "path": "/bp/2/cnet/41/bp",
                "system": "P1",
            },
        },
        "bp": {},
    }
    snapshot = load_snapshot(write_snapshot(tmp_path / "P1.data", payload))

    assert snapshot.chassis == []
    assert any("emulated chassis" in warning for warning in snapshot.warnings)


def test_migration_v19_removes_same_scan_chassis_loop_duplicates(tmp_path):
    from irt.db.connect import connect
    from irt.db.migrate import migrate
    from irt.db.repo import (
        append_chassis_observation,
        append_placement,
        ensure_device,
        ensure_node,
        ensure_station,
        ensure_system,
    )
    from irt.domain.identity import resolve_chassis_identity
    from irt.domain.models import PlacementRecord

    conn = connect(tmp_path / "loops.db")
    migrate(conn, target=18)
    ensure_station(conn, "sta-a", "A", created_at=1, is_local=True)
    ensure_system(conn, "sys-1", created_at=1, entry_point="10.0.0.1")
    ensure_node(
        conn, "root", kind="chassis", address="", system_id="sys-1", created_at=1
    )
    ensure_node(
        conn,
        "remote",
        kind="segment",
        address="bp/2/cnet/2",
        system_id="sys-1",
        created_at=1,
    )
    device = ensure_device(
        conn,
        resolve_chassis_identity(serial="002C415D"),
        created_at=1,
        first_seen_at=1,
        kind="chassis",
    )
    for scan_id in ("old-scan", "bad-scan"):
        conn.execute(
            "INSERT INTO scan (scan_id, station_id, system_id, started_at,"
            " finished_at, status) VALUES (?, 'sta-a', 'sys-1', 1, 1, 'ok')",
            (scan_id,),
        )
    append_chassis_observation(
        conn,
        obs_id="o1",
        scan_id="old-scan",
        station_id="sta-a",
        system_id="sys-1",
        address="",
        device_id=device,
        serial="002c415d",
        size=10,
        hlc="000000000000001-000000",
        observed_at=1,
    )
    append_placement(
        conn,
        PlacementRecord(
            device_id=device,
            hlc="000000000000001-000001",
            valid_from=1,
            location_id="root",
            life_status="in_service",
            source="scan",
            scan_id="old-scan",
        ),
    )
    for index, address in enumerate(("bp/2/cnet/2", "bp/2/cnet/2/bp/3/cnet/20")):
        append_chassis_observation(
            conn,
            obs_id=f"o{index + 2}",
            scan_id="bad-scan",
            station_id="sta-a",
            system_id="sys-1",
            address=address,
            device_id=device,
            serial="002c415d",
            size=10,
            hlc=f"000000000000002-00000{index}",
            observed_at=2,
        )
        if index == 0:
            node_id = "remote"
        else:
            ensure_node(
                conn,
                "nested",
                kind="segment",
                address=address,
                system_id="sys-1",
                created_at=2,
            )
            node_id = "nested"
        append_placement(
            conn,
            PlacementRecord(
                device_id=device,
                hlc=f"000000000000002-00001{index}",
                valid_from=2,
                location_id=node_id,
                life_status="in_service",
                source="scan",
                scan_id="bad-scan",
            ),
        )
    assert migrate(conn) == 20
    assert [
        row["address"]
        for row in conn.execute(
            "SELECT address FROM chassis_observation WHERE UPPER(serial) = '002C415D'"
        )
    ] == [""]
    assert [
        row["address"]
        for row in conn.execute(
            "SELECT n.address FROM placement p JOIN node n ON n.node_id = p.location_id"
        )
    ] == [""]
    conn.close()


def test_migration_v20_moves_chassis_name_to_the_logical_node(tmp_path):
    from irt.db.connect import connect
    from irt.db.migrate import migrate
    from irt.db.projections import declared_value, rebuild
    from irt.db.repo import (
        append_chassis_observation,
        append_declared,
        ensure_device,
        ensure_node,
        ensure_station,
        ensure_system,
    )
    from irt.domain.identity import resolve_chassis_identity
    from irt.domain.models import DeclaredRecord

    conn = connect(tmp_path / "names.db")
    migrate(conn, target=19)
    ensure_station(conn, "sta-a", "A", created_at=1, is_local=True)
    ensure_system(conn, "sys-1", created_at=1, entry_point="10.0.0.1")
    ensure_node(
        conn, "root", kind="chassis", address="", system_id="sys-1", created_at=1
    )
    device = ensure_device(
        conn,
        resolve_chassis_identity(serial="00ABCDEF"),
        created_at=1,
        first_seen_at=1,
        kind="chassis",
    )
    conn.execute(
        "INSERT INTO scan (scan_id, station_id, system_id, started_at,"
        " finished_at, status) VALUES ('scan-1', 'sta-a', 'sys-1', 1, 1, 'ok')"
    )
    append_chassis_observation(
        conn,
        obs_id="obs-1",
        scan_id="scan-1",
        station_id="sta-a",
        system_id="sys-1",
        address="",
        device_id=device,
        serial="00abcdef",
        size=10,
        hlc="000000000000001-000000",
        observed_at=1,
    )
    append_declared(
        conn,
        DeclaredRecord(
            dec_id="name-1",
            entity_type="device",
            entity_id=device,
            field="name",
            value="LOGICAL_A",
            hlc="000000000000001-000001",
            station_id="sta-a",
            created_at=1,
        ),
    )
    rebuild(conn)

    assert migrate(conn) == 20
    assert declared_value(conn, "node", "root", "name") == "LOGICAL_A"

    # A replacement chassis at the same logical position inherits the name.
    conn.execute(
        "INSERT INTO scan (scan_id, station_id, system_id, started_at,"
        " finished_at, status) VALUES ('scan-2', 'sta-a', 'sys-1', 2, 2, 'ok')"
    )
    replacement = ensure_device(
        conn,
        resolve_chassis_identity(serial="00FEDCBA"),
        created_at=2,
        first_seen_at=2,
        kind="chassis",
    )
    append_chassis_observation(
        conn,
        obs_id="obs-2",
        scan_id="scan-2",
        station_id="sta-a",
        system_id="sys-1",
        address="",
        device_id=replacement,
        serial="00fedcba",
        size=10,
        hlc="000000000000002-000000",
        observed_at=2,
    )
    rebuild(conn)
    assert declared_value(conn, "device", replacement, "name") is None
    assert declared_value(conn, "node", "root", "name") == "LOGICAL_A"
    conn.close()
