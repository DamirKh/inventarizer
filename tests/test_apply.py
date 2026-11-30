from __future__ import annotations

from types import SimpleNamespace

import pytest

from irt.db.apply import apply_scan
from irt.db.clock import load_clock, save_clock
from irt.db.repo import ensure_station, ensure_system
from irt.domain.hlc import HLC
from irt.domain.models import ChassisRecord
from irt.scan.base import RawNode, RawObservation, ScanResult


@pytest.fixture
def scan_env(db):
    ensure_station(db, "sta-a", "Station A", created_at=1, is_local=True)
    ensure_system(db, "sys-1", created_at=1, entry_point="10.0.0.1")
    return SimpleNamespace(system="sys-1", station="sta-a", now=1_700_000_000_000)


def module(serial: str, *, firmware=(2, 1), name="1756-EN2T") -> dict:
    return {
        "vendor": 1,
        "product_type": 12,
        "product_code": 0x1C,
        "major": firmware[0],
        "minor": firmware[1],
        "status": "00",
        "serial": serial,
        "product_name": name,
    }


def make_result(observations, *, stats=None) -> ScanResult:
    nodes = [RawNode(address="", kind="chassis")]
    nodes += [RawNode(address=f"bp/{slot}", kind="slot") for slot in range(4)]
    return ScanResult(
        system_id="sys-1",
        started_at=1_700_000_000_000,
        finished_at=1_700_000_000_500,
        observations=tuple(observations),
        nodes=tuple(nodes),
        stats={"entry_point": "10.0.0.1", **(stats or {})},
    )


def apply(db, env, clock, result):
    return apply_scan(
        db,
        result,
        station_id=env.station,
        system_id=env.system,
        clock=clock,
    )


def test_first_scan_writes_observations_devices_and_placements(db, scan_env, clock):
    result = make_result(
        [
            RawObservation(address="", kind="present", attrs=module("AA")),
            RawObservation(address="bp/0", kind="present", attrs=module("BB")),
            RawObservation(address="bp/1", kind="empty"),
        ]
    )

    summary = apply(db, scan_env, clock, result)

    assert summary.observations == 3
    assert summary.devices_created == 2
    assert summary.state_changes == 2
    assert summary.placement_changes == 2
    assert db.execute("SELECT COUNT(*) FROM device").fetchone()[0] == 2
    assert db.execute("SELECT COUNT(*) FROM scan").fetchone()[0] == 1

    placement = db.execute(
        "SELECT p.location_id, n.address FROM proj_placement_current p "
        "JOIN node n ON n.node_id = p.location_id "
        "JOIN device d ON d.device_id = p.device_id WHERE d.serial = 'BB'"
    ).fetchone()
    assert placement["address"] == "bp/0"


def test_reapplying_the_same_scan_is_a_no_op(db, scan_env, clock):
    result = make_result(
        [
            RawObservation(address="", kind="present", attrs=module("AA")),
            RawObservation(address="bp/0", kind="empty"),
        ]
    )
    apply(db, scan_env, clock, result)

    summary = apply(db, scan_env, clock, result)

    assert summary.observations == 0
    assert summary.unchanged == 2
    assert summary.devices_created == 0
    assert summary.state_changes == 0
    assert summary.placement_changes == 0
    assert db.execute("SELECT COUNT(*) FROM scan").fetchone()[0] == 2


def test_firmware_change_is_recorded_as_a_delta(db, scan_env, clock):
    apply(
        db,
        scan_env,
        clock,
        make_result([RawObservation(address="bp/0", kind="present", attrs=module("BB"))]),
    )

    summary = apply(
        db,
        scan_env,
        clock,
        make_result(
            [
                RawObservation(
                    address="bp/0", kind="present", attrs=module("BB", firmware=(3, 0))
                )
            ]
        ),
    )

    assert summary.observations == 1
    assert summary.state_changes == 1
    assert summary.placement_changes == 0
    device = db.execute("SELECT device_id FROM device WHERE serial = 'BB'").fetchone()
    history = db.execute(
        "SELECT firmware FROM v_device_state_interval WHERE device_id = ? ORDER BY hlc",
        (device["device_id"],),
    ).fetchall()
    assert [row["firmware"] for row in history] == ["2.1", "3.0"]


def test_serial_less_module_gets_a_positional_identity(db, scan_env, clock):
    apply(
        db,
        scan_env,
        clock,
        make_result([RawObservation(address="", kind="present", attrs=module("AA"))]),
    )

    summary = apply(
        db,
        scan_env,
        clock,
        make_result(
            [
                RawObservation(address="", kind="present", attrs=module("AA")),
                RawObservation(
                    address="bp/1", kind="present", attrs=module("", name="1794-IB32")
                ),
            ]
        ),
    )

    assert summary.devices_created == 1
    keys = {row["identity_key"] for row in db.execute("SELECT identity_key FROM device")}
    assert "p:v:1:1C:AA:1:1C" in keys


def test_serial_less_module_uses_the_nearest_device_ancestor(db, scan_env, clock):
    apply(
        db,
        scan_env,
        clock,
        make_result(
            [
                RawObservation(address="", kind="present", attrs=module("AA")),
                RawObservation(address="bp/2", kind="present", attrs=module("BB")),
            ]
        ),
    )

    apply(
        db,
        scan_env,
        clock,
        make_result(
            [
                RawObservation(address="", kind="present", attrs=module("AA")),
                RawObservation(address="bp/2", kind="present", attrs=module("BB")),
                RawObservation(
                    address="bp/2/cnet/6/bp/0",
                    kind="present",
                    attrs=module("", name="1794-IB32"),
                ),
            ]
        ),
    )

    keys = {row["identity_key"] for row in db.execute("SELECT identity_key FROM device")}
    assert "p:v:1:1C:BB:0:1C" in keys


def test_unresolvable_identity_goes_to_the_conflict_queue(db, scan_env, clock):
    summary = apply(
        db,
        scan_env,
        clock,
        make_result([RawObservation(address="", kind="present", attrs=module(""))]),
    )

    assert summary.conflicts == 1
    assert summary.devices_created == 0
    assert db.execute("SELECT COUNT(*) FROM identity_conflict").fetchone()[0] == 1
    observation = db.execute("SELECT device_key FROM observation").fetchone()
    assert observation["device_key"] is None


def test_clock_is_persisted_between_runs(db, scan_env):
    clock = load_clock(db, scan_env.station)
    first = clock.now(1_700_000_000_000)
    save_clock(db, clock)

    restarted = load_clock(db, scan_env.station)
    second = restarted.now(1_700_000_000_000)

    assert HLC.restore(scan_env.station, first).last == first
    assert second > first


def test_remote_chassis_hierarchy_is_preserved(db, scan_env, clock):
    result = make_result(
        [
            RawObservation(address="", kind="present", attrs=module("AA")),
            RawObservation(address="bp/2", kind="present", attrs=module("BB")),
            RawObservation(
                address="bp/2/cnet/1/bp/0", kind="present", attrs=module("CC")
            ),
        ]
    )
    result = ScanResult(
        system_id=result.system_id,
        started_at=result.started_at,
        finished_at=result.finished_at,
        observations=result.observations,
        nodes=(
            RawNode(address="", kind="chassis"),
            RawNode(address="bp/2", kind="slot"),
            RawNode(address="bp/2/cnet/1", kind="segment"),
            RawNode(address="bp/2/cnet/1/bp/0", kind="slot"),
        ),
        stats=result.stats,
    )
    apply(db, scan_env, clock, result)

    rows = db.execute(
        "SELECT node_id, address, parent_id FROM node WHERE system_id = ?",
        (scan_env.system,),
    ).fetchall()
    by_address = {row["address"]: row for row in rows}

    assert by_address["bp/2"]["parent_id"] == by_address[""]["node_id"]
    assert by_address["bp/2/cnet/1"]["parent_id"] == by_address["bp/2"]["node_id"]
    assert (
        by_address["bp/2/cnet/1/bp/0"]["parent_id"]
        == by_address["bp/2/cnet/1"]["node_id"]
    )


def test_chassis_facts_are_recorded_once_per_change(db, scan_env, clock):
    from irt.domain.models import ChassisRecord

    result = ScanResult(
        system_id="sys-1",
        started_at=1_700_000_000_000,
        finished_at=1_700_000_000_500,
        observations=(RawObservation(address="", kind="present", attrs=module("AA")),),
        nodes=(RawNode(address="", kind="chassis"),),
        chassis=(
            ChassisRecord(
                address="", serial="000930e7", size=10, major_rev=1, minor_rev=1, status="00"
            ),
        ),
        stats={"entry_point": "10.0.0.1"},
    )

    apply(db, scan_env, clock, result)
    apply(db, scan_env, clock, result)

    rows = db.execute("SELECT * FROM chassis_observation").fetchall()
    assert len(rows) == 1
    assert rows[0]["size"] == 10
    assert rows[0]["serial"] == "000930e7"
    assert rows[0]["device_id"]
    current = db.execute("SELECT * FROM v_chassis_current").fetchone()
    assert current["address"] == ""

    device = db.execute(
        "SELECT kind, serial FROM device WHERE identity_key = 'c:000930E7'"
    ).fetchone()
    assert device["kind"] == "chassis"
    assert device["serial"] == "000930E7"
    state = db.execute(
        "SELECT size, hw_rev FROM device_state WHERE device_id = ?",
        (rows[0]["device_id"],),
    ).fetchone()
    assert state["size"] == 10
    assert state["hw_rev"] == "1.1"
    assert db.execute(
        "SELECT COUNT(*) FROM placement WHERE device_id = ?", (rows[0]["device_id"],)
    ).fetchone()[0] == 1


def test_emulated_chassis_is_excluded_from_assets(db, scan_env, clock):
    from irt.domain.models import ChassisRecord

    result = ScanResult(
        system_id="sys-1",
        started_at=1_700_000_000_000,
        finished_at=1_700_000_000_500,
        observations=(RawObservation(address="", kind="present", attrs=module("AA")),),
        nodes=(RawNode(address="", kind="chassis"),),
        chassis=(
            ChassisRecord(address="", serial="FEF21FCE", is_synthetic=True),
        ),
        stats={"entry_point": "10.0.0.1"},
    )
    apply_scan(
        db, result, station_id=scan_env.station, system_id=scan_env.system, clock=clock
    )

    assert db.execute("SELECT COUNT(*) FROM device WHERE kind = 'chassis'").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM chassis_observation").fetchone()[0] == 0


def test_enrichment_is_stored_and_preserved(db, scan_env, clock):
    attrs = module("AA", name="1756-L74/B")
    attrs["product_code"] = 0x5F
    attrs.update(module_name="Main controller", program_name="MainProgram", cn_node=5)
    apply(
        db,
        scan_env,
        clock,
        make_result([RawObservation(address="", kind="present", attrs=attrs)]),
    )

    state = db.execute(
        "SELECT module_name, program_name, cn_node FROM proj_device_current"
    ).fetchone()
    assert state["module_name"] == "Main controller"
    assert state["program_name"] == "MainProgram"
    assert state["cn_node"] == 5

    # A later scan without enrichment must not erase facts it did not observe.
    apply(
        db,
        scan_env,
        clock,
        make_result(
            [RawObservation(
                address="",
                kind="present",
                attrs={**module("AA", name="1756-L74/B"), "product_code": 0x5F},
            )]
        ),
    )
    state = db.execute(
        "SELECT module_name, program_name, cn_node FROM proj_device_current"
    ).fetchone()
    assert state["module_name"] == "Main controller"
    assert state["program_name"] == "MainProgram"
    assert state["cn_node"] == 5


def test_duplicate_chassis_record_from_a_route_loop_is_ignored(db, scan_env, clock):
    result = ScanResult(
        system_id="sys-1",
        started_at=scan_env.now,
        finished_at=scan_env.now + 1,
        nodes=(RawNode(address="", kind="chassis"),),
        chassis=(
            ChassisRecord(address="", serial="002C415D", size=10),
            ChassisRecord(address="bp/2/cnet/2", serial="002c415d", size=10),
        ),
        stats={"entry_point": "10.0.0.1"},
    )

    apply(db, scan_env, clock, result)

    assert db.execute("SELECT COUNT(*) FROM chassis_observation").fetchone()[0] == 1
    assert db.execute("SELECT address FROM chassis_observation").fetchone()[0] == ""
    assert db.execute("SELECT COUNT(*) FROM placement").fetchone()[0] == 1
