from __future__ import annotations

from irt.db.apply import apply_scan
from irt.db.repo import ensure_station, ensure_system
from irt.db.topology import _swapped_pairs, detect_redundancy_switches
from irt.domain.hlc import HLC
from irt.domain.models import ChassisRecord
from irt.scan.base import RawNode, RawObservation, ScanResult


def module(serial: str, name="1756-CN2R/C") -> dict:
    return {
        "vendor": 1,
        "product_type": 12,
        "product_code": 0x16,
        "major": 25,
        "minor": 6,
        "status": "6000",
        "serial": serial,
        "product_name": name,
    }


def test_pairwise_swap_requires_both_chassis_to_have_rm():
    before = {"AAA": "", "BBB": "bp/1/cnet/1"}
    after = {"AAA": "bp/1/cnet/1", "BBB": ""}

    assert len(_swapped_pairs(before, after, {"AAA", "BBB"})) == 1
    assert _swapped_pairs(before, after, {"AAA"}) == []


def test_slot_key_survives_an_address_swap(db):
    ensure_station(db, "sta-a", "A", created_at=1)
    ensure_system(db, "sys", created_at=1)
    clock = HLC("sta-a")

    first = ScanResult(
        system_id="sys",
        started_at=1,
        finished_at=2,
        observations=(
            RawObservation(
                address="bp/1/cnet/1/bp/0", kind="present", attrs=module("009BA024")
            ),
        ),
        nodes=(
            RawNode(address="", kind="chassis"),
            RawNode(address="bp/1", kind="slot"),
            RawNode(address="bp/1/cnet/1", kind="segment"),
            RawNode(address="bp/1/cnet/1/bp/0", kind="slot"),
        ),
        chassis=(ChassisRecord(address="bp/1/cnet/1", serial="007AABFF", size=10),),
        stats={"entry_point": "10.0.0.1"},
    )
    second = ScanResult(
        system_id="sys",
        started_at=3,
        finished_at=4,
        observations=(
            RawObservation(address="bp/0", kind="present", attrs=module("009BA024")),
        ),
        nodes=(RawNode(address="", kind="chassis"), RawNode(address="bp/0", kind="slot")),
        chassis=(ChassisRecord(address="", serial="007AABFF", size=10),),
        stats={"entry_point": "10.0.0.1"},
    )

    apply_scan(db, first, station_id="sta-a", system_id="sys", clock=clock)
    apply_scan(db, second, station_id="sta-a", system_id="sys", clock=clock)

    device = db.execute("SELECT device_id FROM device WHERE serial = '009BA024'").fetchone()
    rows = db.execute(
        "SELECT slot_key, location_id FROM placement WHERE device_id = ? ORDER BY hlc",
        (device["device_id"],),
    ).fetchall()
    assert [row["slot_key"] for row in rows] == ["s:007AABFF:0", "s:007AABFF:0"]
    assert rows[0]["location_id"] != rows[1]["location_id"]

    from irt.db.history import device_timeline

    kinds = [entry.kind for entry in device_timeline(db, device["device_id"])]
    assert "moved" not in kinds
    assert "address" in kinds


def _insert_scan(db, scan_id, finished_at):
    db.execute(
        "INSERT INTO scan (scan_id, station_id, system_id, started_at, finished_at, status) "
        "VALUES (?, 'sta-a', 'sys', ?, ?, 'legacy')",
        (scan_id, finished_at, finished_at),
    )


def _insert_chassis(db, scan_id, address, serial, hlc, finished_at):
    db.execute(
        "INSERT INTO chassis_observation "
        "(obs_id, scan_id, station_id, system_id, address, serial, size, hlc, observed_at) "
        "VALUES (?, ?, 'sta-a', 'sys', ?, ?, 10, ?, ?)",
        (f"c-{scan_id}-{serial}", scan_id, address, serial, hlc, finished_at),
    )


def _insert_rm_device(db, device_id, serial):
    db.execute(
        "INSERT INTO device "
        "(device_id, identity_key, kind, serial, model, created_at, first_seen_at) "
        "VALUES (?, ?, 'module', ?, '1756-RM/B REDUNDANCY MODULE', 0, 0)",
        (device_id, f"v:1:70:{serial}", serial),
    )


def _insert_rm(db, device_id, serial, scan_id, address, hlc, finished_at):
    db.execute(
        "INSERT INTO observation "
        "(obs_id, scan_id, station_id, system_id, observed_at, hlc, address, device_key, "
        " kind, attrs_json, attrs_hash) "
        "VALUES (?, ?, 'sta-a', 'sys', ?, ?, ?, ?, 'present', '{}', 'h')",
        (
            f"o-{scan_id}-{serial}",
            scan_id,
            finished_at,
            hlc,
            address,
            f"v:1:70:{serial}",
        ),
    )


def test_redundancy_switch_is_detected_for_rm_chassis(db):
    ensure_station(db, "sta-a", "A", created_at=0)
    ensure_system(db, "sys", created_at=0)
    _insert_scan(db, "s1", 1000)
    _insert_scan(db, "s2", 2000)
    _insert_chassis(db, "s1", "", "AAA", "000000000000001-000001", 1000)
    _insert_chassis(db, "s1", "bp/1/cnet/1", "BBB", "000000000000001-000002", 1000)
    _insert_chassis(db, "s2", "", "BBB", "000000000000002-000001", 2000)
    _insert_chassis(db, "s2", "bp/1/cnet/1", "AAA", "000000000000002-000002", 2000)
    _insert_rm_device(db, "rm1", "RM1")
    _insert_rm_device(db, "rm2", "RM2")
    _insert_rm(db, "rm1", "RM1", "s1", "bp/0", "000000000000001-000010", 1000)
    _insert_rm(db, "rm2", "RM2", "s1", "bp/1/cnet/1/bp/0", "000000000000001-000011", 1000)
    _insert_rm(db, "rm1", "RM1", "s2", "bp/1/cnet/1/bp/0", "000000000000002-000010", 2000)
    _insert_rm(db, "rm2", "RM2", "s2", "bp/0", "000000000000002-000011", 2000)

    assert detect_redundancy_switches(db, "sys") == 1
    event = db.execute("SELECT * FROM topology_event").fetchone()
    assert event["scan_id"] == "s2"
    assert detect_redundancy_switches(db, "sys") == 0

    from irt.db.topology import redundancy_events

    payloads = redundancy_events(db, "sys", "s2")
    assert len(payloads) == 1
    assert payloads[0]["pairs"][0]["a"]["serial"] in {"AAA", "BBB"}


def test_no_event_without_rm(db):
    ensure_station(db, "sta-a", "A", created_at=0)
    ensure_system(db, "sys", created_at=0)
    _insert_scan(db, "s1", 1000)
    _insert_scan(db, "s2", 2000)
    _insert_chassis(db, "s1", "", "AAA", "000000000000001-000001", 1000)
    _insert_chassis(db, "s1", "bp/1/cnet/1", "BBB", "000000000000001-000002", 1000)
    _insert_chassis(db, "s2", "", "BBB", "000000000000002-000001", 2000)
    _insert_chassis(db, "s2", "bp/1/cnet/1", "AAA", "000000000000002-000002", 2000)

    assert detect_redundancy_switches(db, "sys") == 0
