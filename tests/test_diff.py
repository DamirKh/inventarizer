from __future__ import annotations

from types import SimpleNamespace

import pytest

from irt.db.apply import apply_scan
from irt.db.diff import diff_last_scans
from irt.db.queries import (
    inventory,
    list_systems,
    node_names,
    set_declared_value,
)
from irt.db.repo import ensure_node, ensure_station, ensure_system
from irt.domain.models import ChassisRecord
from irt.scan.base import RawNode, RawObservation, ScanResult

NOW = 1_700_000_000_000


@pytest.fixture
def env(db):
    ensure_station(db, "sta-a", "Station A", created_at=NOW, is_local=True)
    ensure_system(db, "sys-1", created_at=NOW, entry_point="10.0.0.1")
    ensure_node(db, "nod-root", kind="chassis", address="", system_id="sys-1", created_at=NOW)
    return SimpleNamespace(system="sys-1", station="sta-a")


def module(serial: str, firmware=(2, 1), name="1756-EN2T") -> dict:
    return {
        "vendor": 1,
        "product_type": 12,
        "product_code": 28,
        "major": firmware[0],
        "minor": firmware[1],
        "status": "00",
        "serial": serial,
        "product_name": name,
    }


def result(observations, finished_at=NOW, chassis=()) -> ScanResult:
    nodes = [RawNode(address="", kind="chassis"), RawNode(address="bp/0", kind="slot"),
             RawNode(address="bp/1", kind="slot")]
    return ScanResult(
        system_id="sys-1",
        started_at=finished_at,
        finished_at=finished_at,
        observations=tuple(observations),
        nodes=tuple(nodes),
        chassis=tuple(chassis),
        stats={"entry_point": "10.0.0.1"},
    )


def run_scan(db, env, clock, observations, finished_at=NOW, chassis=()):
    return apply_scan(
        db,
        result(observations, finished_at, chassis),
        station_id=env.station,
        system_id=env.system,
        clock=clock,
    )


def test_diff_reports_added_and_changed_devices(db, env, clock):
    run_scan(
        db,
        env,
        clock,
        [
            RawObservation(address="", kind="present", attrs=module("AA")),
            RawObservation(address="bp/0", kind="present", attrs=module("BB")),
        ],
    )
    run_scan(
        db,
        env,
        clock,
        [
            RawObservation(address="bp/0", kind="present", attrs=module("BB", firmware=(3, 0))),
            RawObservation(address="bp/1", kind="present", attrs=module("CC")),
        ],
        finished_at=NOW + 1000,
    )

    _, _, entries = diff_last_scans(db, "sys-1")
    by_address = {entry.address: entry for entry in entries}

    assert set(by_address) == {"bp/0", "bp/1"}
    assert by_address["bp/0"].change == "changed"
    assert by_address["bp/1"].change == "added"
    assert "" not in by_address


def test_identical_scans_produce_no_diff(db, env, clock):
    observations = [RawObservation(address="", kind="present", attrs=module("AA"))]
    run_scan(db, env, clock, observations)
    run_scan(db, env, clock, observations, finished_at=NOW + 1000)

    _, _, entries = diff_last_scans(db, "sys-1")
    assert entries == []


def test_single_scan_is_compared_with_an_empty_state(db, env, clock):
    run_scan(db, env, clock, [RawObservation(address="", kind="present", attrs=module("AA"))])

    previous, current, entries = diff_last_scans(db, "sys-1")

    assert not previous
    assert current is not None
    assert [entry.change for entry in entries] == ["added"]


def test_empty_slot_is_reported_as_changed(db, env, clock):
    run_scan(db, env, clock, [RawObservation(address="bp/0", kind="present", attrs=module("BB"))])
    run_scan(db, env, clock, [RawObservation(address="bp/0", kind="empty")], finished_at=NOW + 1000)

    _, _, entries = diff_last_scans(db, "sys-1")
    assert [(entry.address, entry.change) for entry in entries] == [("bp/0", "changed")]


def test_systems_are_listed_with_declared_names(db, env, clock):
    run_scan(db, env, clock, [RawObservation(address="", kind="present", attrs=module("AA"))])
    set_declared_value(
        db,
        entity_type="system",
        entity_id="sys-1",
        field="name",
        value="Plant A",
        station_id="sta-a",
        clock=clock,
    )

    systems = list_systems(db)

    assert [system.name for system in systems] == ["Plant A"]
    assert systems[0].devices == 1
    assert systems[0].last_scan is not None


def test_node_names_come_from_declared_values(db, env, clock):
    set_declared_value(
        db,
        entity_type="node",
        entity_id="nod-root",
        field="name",
        value="Main chassis",
        station_id="sta-a",
        clock=clock,
    )

    assert node_names(db) == {"nod-root": "Main chassis"}


def test_entry_adapter_is_displayed_in_its_physical_slot():
    from irt.db.queries import display_composition

    rows = [
        {"address": "", "attrs_json": '{"slot": 1, "serial": "AA"}', "device_id": "d1"},
        {"address": "bp/2", "attrs_json": '{"serial": "BB"}', "device_id": "d2"},
    ]
    shown = display_composition(rows)
    assert [row["address"] for row in shown] == ["bp/1", "bp/2"]
    assert [row["slot"] for row in shown] == [1, 2]


def test_root_row_is_dropped_when_the_slot_is_already_occupied():
    from irt.db.queries import display_composition

    rows = [
        {"address": "bp/1", "attrs_json": '{"serial": "BB"}', "device_id": "d2"},
        {"address": "", "attrs_json": '{"slot": 1, "serial": "AA"}', "device_id": "d1"},
    ]
    shown = display_composition(rows)
    assert len(shown) == 1
    assert shown[0]["device_id"] == "d2"


def test_display_composition_slots_modules_and_leaves_chassis_empty():
    from irt.db.queries import display_composition

    rows = [
        {"address": "bp/2", "kind": "module", "attrs_json": "{}"},
        {
            "address": "bp/2/cnet/12",
            "kind": "chassis",
            "size": 10,
            "attrs_json": "{}",
        },
    ]
    shown = display_composition(rows)

    module = next(row for row in shown if row["kind"] == "module")
    chassis = next(row for row in shown if row["kind"] == "chassis")
    assert module["slot"] == 2
    assert chassis["slot"] is None


def test_display_composition_infers_remote_entry_slot():
    from irt.db.queries import display_composition

    rows = [
        {
            "address": "bp/2/cnet/12",
            "kind": "chassis",
            "size": 10,
            "attrs_json": "{}",
        },
        {"address": "bp/2/cnet/12", "kind": "module", "attrs_json": "{}"},
    ]
    rows += [
        {
            "address": f"bp/2/cnet/12/bp/{slot}",
            "kind": "module",
            "attrs_json": "{}",
        }
        for slot in range(1, 10)
    ]

    shown = display_composition(rows)
    adapter = next(
        row
        for row in shown
        if row["kind"] == "module" and row["address"] == "bp/2/cnet/12"
    )
    assert adapter["slot"] == 0


def test_display_composition_does_not_guess_an_ambiguous_entry_slot():
    from irt.db.queries import display_composition

    rows = [
        {
            "address": "bp/2/cnet/12",
            "kind": "chassis",
            "size": 10,
            "attrs_json": "{}",
        },
        {"address": "bp/2/cnet/12", "kind": "module", "attrs_json": "{}"},
    ]
    rows += [
        {
            "address": f"bp/2/cnet/12/bp/{slot}",
            "kind": "module",
            "attrs_json": "{}",
        }
        for slot in range(2, 10)
    ]

    shown = display_composition(rows)
    adapter = next(
        row
        for row in shown
        if row["kind"] == "module" and row["address"] == "bp/2/cnet/12"
    )
    assert adapter["slot"] is None


def test_display_composition_prefers_the_scanned_slot():
    from irt.db.queries import display_composition

    rows = [
        {
            "address": "bp/2/cnet/12",
            "kind": "chassis",
            "size": 10,
            "attrs_json": "{}",
        },
        {
            "address": "bp/2/cnet/12",
            "kind": "module",
            "attrs_json": '{"slot": 3}',
        },
    ]
    rows += [
        {
            "address": f"bp/2/cnet/12/bp/{slot}",
            "kind": "module",
            "attrs_json": "{}",
        }
        for slot in range(1, 10)
    ]

    shown = display_composition(rows)
    adapter = next(
        row
        for row in shown
        if row["kind"] == "module" and row["address"] == "bp/2/cnet/12"
    )
    assert adapter["slot"] == 3


def test_inventory_hides_absent_slots_of_a_virtual_backplane(db, env, clock):
    adapter = {**module("PCIC", name="1784-PCIC 4.10.42"), "product_code": 73}
    flex = {**module("FLEX", name="1794-ACNR15/D"), "product_code": 37}
    run_scan(
        db,
        env,
        clock,
        [
            RawObservation(address="", kind="present", attrs=module("AA")),
            RawObservation(address="bp/1", kind="present", attrs=adapter),
            RawObservation(address="bp/1/bp/0", kind="present", attrs=module("BB")),
            RawObservation(address="bp/1/bp/1", kind="no_response"),
            RawObservation(address="bp/1/bp/2", kind="no_response"),
            RawObservation(address="bp/2", kind="present", attrs=flex),
            RawObservation(address="bp/2/bp/0", kind="empty"),
            RawObservation(address="bp/2/bp/1", kind="no_response"),
        ],
    )

    rows = inventory(db, env.system)
    addresses = {row["address"] for row in rows}
    assert "bp/1/bp/0" in addresses
    assert "bp/1" in addresses
    assert "bp/1/bp/1" not in addresses
    assert "bp/1/bp/2" not in addresses
    assert "bp/2/bp/0" not in addresses
    assert "bp/2/bp/1" in addresses


def test_chassis_changes_appear_in_the_diff(db, env, clock):
    first = ChassisRecord(address="", serial="000930e7", size=10, major_rev=1, minor_rev=1)
    second = ChassisRecord(address="", serial="000930e7", size=10, major_rev=1, minor_rev=2)
    observation = [RawObservation(address="", kind="present", attrs=module("AA"))]
    run_scan(db, env, clock, observation, chassis=[first])
    run_scan(
        db,
        env,
        clock,
        [RawObservation(address="", kind="present", attrs=module("AA"))],
        finished_at=NOW + 1000,
        chassis=[second],
    )

    _, _, entries = diff_last_scans(db, "sys-1")
    chassis_entries = [entry for entry in entries if entry.area == "chassis"]
    assert len(chassis_entries) == 1
    assert chassis_entries[0].change == "changed"
    assert chassis_entries[0].address == ""
