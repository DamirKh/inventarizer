from __future__ import annotations

from dataclasses import dataclass, field

from irt.scan.base import BackplaneInfo, ModuleInfo, Route
from irt.scan.tree import scan_tree


def _module(
    serial: str,
    *,
    product_type: int = 12,
    product_code: int = 166,
    name: str = "1756-EN2T/C",
) -> ModuleInfo:
    return ModuleInfo(
        vendor=1,
        product_type=product_type,
        product_code=product_code,
        major=1,
        minor=2,
        status="00",
        serial=serial,
        product_name=name,
    )


def _backplane(serial: str, size: int, entry_slot: int = 0) -> BackplaneInfo:
    return BackplaneInfo(
        size=size,
        serial=serial,
        entry_module_slot=entry_slot,
        major_rev=1,
        minor_rev=1,
        status="00",
    )


@dataclass
class FakeTransport:
    identities: dict[Route, ModuleInfo] = field(default_factory=dict)
    backplanes: dict[Route, BackplaneInfo] = field(default_factory=dict)
    flex: dict[Route, tuple[int, ...]] = field(default_factory=dict)
    cn_nodes: dict[Route, int] = field(default_factory=dict)
    names: dict[Route, str] = field(default_factory=dict)
    programs: dict[Route, str] = field(default_factory=dict)
    closed: int = 0

    def identity(self, route: Route):
        return self.identities.get(route)

    def backplane(self, route: Route):
        return self.backplanes.get(route)

    def cn_node(self, route: Route):
        return self.cn_nodes.get(route)

    def flex_modules(self, route: Route):
        return self.flex.get(route)

    def module_name(self, route: Route):
        return self.names.get(route)

    def program_name(self, route: Route):
        return self.programs.get(route)

    def close(self) -> None:
        self.closed += 1


def _observations(result) -> dict[str, object]:
    return {row.address: row for row in result.observations}


def test_scan_walks_root_and_remote_chassis():
    root = ()
    slot1 = ((1, 1),)
    slot2 = ((1, 2),)
    node1 = ((1, 2), (2, 1))
    node5 = ((1, 2), (2, 5))
    remote_slot1 = ((1, 2), (2, 1), (1, 1))

    transport = FakeTransport(
        identities={
            root: _module("root"),
            slot1: _module("slot1"),
            slot2: _module("cn", product_code=22, name="1756-CN2R/B"),
            node1: _module("node1", product_code=22, name="1756-CN2R/B"),
            node5: _module("node5", product_code=37, name="1794-ACNR15/D"),
            remote_slot1: _module("remote1", product_code=6, name="1756-IB16I/A"),
        },
        backplanes={
            root: _backplane("chassis-root", 4, entry_slot=0),
            node1: _backplane("chassis-remote", 3, entry_slot=0),
        },
        cn_nodes={slot2: 1, node1: 1},
    )

    result = scan_tree(transport, "10.0.0.1", system_id="sys")

    assert result.status == "ok"
    assert result.system_id == "sys"
    assert transport.closed == 1
    found = _observations(result)
    assert "" in found
    assert "bp/1" in found
    assert "bp/3" in found
    assert found["bp/3"].kind == "empty"
    assert "bp/2/cnet/1" in found
    assert "bp/2/cnet/1/bp/1" in found
    assert "bp/2/cnet/5" in found
    assert found["bp/2/cnet/1/bp/1"].attrs["product_name"] == "1756-IB16I/A"
    assert found["bp/2/cnet/1"].attrs["cn_node"] == 1
    assert found[""].attrs["slot"] == 0
    assert found["bp/2/cnet/1"].attrs["slot"] == 0

    chassis = {row.address: row for row in result.chassis}
    assert set(chassis) == {"", "bp/2/cnet/1"}
    assert chassis[""].size == 4
    assert chassis["bp/2/cnet/1"].size == 3

    nodes = {row.address: row.kind for row in result.nodes}
    assert nodes[""] == "chassis"
    assert nodes["bp/0"] == "slot"
    assert nodes["bp/2"] == "slot"
    assert nodes["bp/2/cnet/1"] == "segment"


def test_virtual_backplane_records_only_responding_modules():
    root = ()
    pcic = ((1, 1),)
    transport = FakeTransport(
        identities={
            root: _module("root"),
            pcic: _module("pcic", product_code=73, name="1784-PCIC 4.10.42"),
            ((1, 1), (1, 0)): _module("m0", product_code=6, name="1756-IB16I/A"),
        },
        backplanes={root: _backplane("chassis-root", 2, entry_slot=0)},
    )

    result = scan_tree(transport, "10.0.0.1", max_slots=4)
    found = _observations(result)

    assert "bp/1/bp/0" in found
    assert "bp/1/bp/2" not in found
    assert "bp/1/bp/3" not in found
    assert "bp/1" not in {row.address for row in result.chassis}
    assert result.stats["virtual_backplanes"] == 1


def test_flex_adapter_uses_class_78_module_count():
    root = ()
    flex = ((1, 1),)
    transport = FakeTransport(
        identities={
            root: _module("root"),
            flex: _module("flex", product_code=37, name="1794-ACNR15/D"),
            ((1, 1), (1, 0)): _module("f0", product_code=6, name="1794-IB16"),
            ((1, 1), (1, 1)): _module("f1", product_code=30, name="1794-OB16"),
        },
        backplanes={root: _backplane("chassis-root", 2, entry_slot=0)},
        flex={flex: (0x0281, 0x0191)},
    )

    result = scan_tree(transport, "10.0.0.1")
    found = _observations(result)

    assert "bp/1/bp/0" in found
    assert "bp/1/bp/1" in found
    assert "bp/1/bp/2" not in found
    assert found["bp/1/bp/0"].attrs["product_code"] == 641
    assert found["bp/1/bp/0"].attrs["product_name"] == "1794-IB16"
    assert found["bp/1/bp/1"].attrs["product_code"] == 401


def test_enrichment_reads_plc_name_and_program():
    root = ()
    plc = ((1, 1),)
    transport = FakeTransport(
        identities={
            root: _module("root"),
            plc: _module("plc", product_type=14, product_code=95, name="1756-L74/B"),
        },
        backplanes={root: _backplane("chassis-root", 2, entry_slot=0)},
        programs={plc: "P0024IB"},
    )

    result = scan_tree(transport, "10.0.0.1")
    attrs = _observations(result)["bp/1"].attrs

    assert attrs["program_name"] == "P0024IB"
    assert "module_name" not in attrs


def test_duplicate_serial_is_not_walked_twice():
    root = ()
    slot1 = ((1, 1),)
    transport = FakeTransport(
        identities={
            root: _module("same"),
            slot1: _module("same"),
        },
        backplanes={root: _backplane("chassis-root", 2, entry_slot=0)},
    )

    result = scan_tree(transport, "10.0.0.1")
    found = _observations(result)

    assert "" in found
    assert "bp/1" not in found


def _route(value) -> Route:
    return tuple((int(hop[0]), int(hop[1])) for hop in value)


def _load_p33_transport() -> FakeTransport:
    import json
    from pathlib import Path

    path = Path(__file__).with_name("data") / "p33jar_topology.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    transport = FakeTransport()
    for item in data["identities"]:
        info = ModuleInfo(
            vendor=item["vendor"],
            product_type=item["product_type"],
            product_code=item["product_code"],
            major=item["major"],
            minor=item["minor"],
            status=item["status"],
            serial=item["serial"],
            product_name=item["product_name"],
        )
        transport.identities[_route(item["route"])] = info
    for item in data["backplanes"]:
        transport.backplanes[_route(item["route"])] = BackplaneInfo(
            size=item["size"],
            serial=item["serial"],
            entry_module_slot=item["mod_addr"],
            major_rev=item["major_rev"],
            minor_rev=item["minor_rev"],
            status=item["status"],
        )
    for item in data["cn_nodes"]:
        transport.cn_nodes[_route(item["route"])] = item["node"]
    for item in data["flex_modules"]:
        transport.flex[_route(item["route"])] = tuple(item["codes"])
    for item in data["program_names"]:
        transport.programs[_route(item["route"])] = item["value"]
    return transport


def test_anonymized_p33jar_golden_topology():
    transport = _load_p33_transport()
    result = scan_tree(transport, "10.0.0.1", max_slots=6)
    found = _observations(result)

    assert result.status == "ok"
    assert "bp/0" in found
    assert "bp/4" not in found  # entry slot from class 0x66
    assert "bp/2" in found
    assert "bp/2/cnet/1" in found
    assert "bp/2/cnet/1/bp/1" in found
    assert "bp/2/cnet/1/bp/2/cnet/3" in found
    assert "bp/2/cnet/14" in found
    assert "bp/2/cnet/15" in found
    assert "bp/2/cnet/15/bp/0" in found
    assert "bp/2/cnet/16" in found
    assert "bp/2/cnet/16/bp/0" in found
    assert found["bp/0"].attrs["program_name"] == "P0024IB"
    assert found["bp/2/cnet/14"].attrs["program_name"] == "RemoteProgram"
    assert found[""].attrs["slot"] == 4
    assert found["bp/2/cnet/1"].attrs["slot"] == 0
    assert found["bp/2/cnet/14"].attrs["slot"] == 0

    chassis = {row.address for row in result.chassis}
    assert chassis == {"", "bp/2/cnet/1", "bp/2/cnet/14"}


def test_golden_scan_applies_remote_chassis_and_modules(db, env, clock):
    from irt.db.apply import apply_scan

    result = scan_tree(
        _load_p33_transport(), "10.0.0.1", system_id=env.system, max_slots=6
    )
    summary = apply_scan(
        db,
        result,
        station_id=env.station,
        system_id=env.system,
        clock=clock,
    )

    assert summary.devices_created >= 10
    chassis = {
        row["address"]
        for row in db.execute("SELECT address FROM v_chassis_current")
    }
    assert {"", "bp/2/cnet/1", "bp/2/cnet/14"} <= chassis
    module = db.execute(
        "SELECT c.module_name, c.program_name FROM proj_device_current c "
        "JOIN device d ON d.device_id = c.device_id WHERE d.serial = 'A0000012'"
    ).fetchone()
    assert module is not None
    placement = db.execute(
        "SELECT n.address FROM proj_placement_current p "
        "JOIN node n ON n.node_id = p.location_id "
        "JOIN device d ON d.device_id = p.device_id WHERE d.serial = 'A0000012'"
    ).fetchone()
    assert placement["address"] == "bp/2/cnet/1/bp/1"


def test_duplicate_chassis_serial_is_not_walked_twice():
    root = ()
    cn_slot = ((1, 1),)
    node1 = ((1, 1), (2, 1))
    transport = FakeTransport(
        identities={
            root: _module("root"),
            cn_slot: _module("cn", product_code=22, name="1756-CN2R/B"),
            node1: _module("node1", product_code=22, name="1756-CN2R/B"),
            ((1, 1), (2, 1), (1, 1)): _module(
                "same-chassis-module", product_code=6, name="1756-IB16I/A"
            ),
        },
        backplanes={
            root: _backplane("chassis-root", 2, entry_slot=0),
            node1: _backplane("chassis-root", 2, entry_slot=0),
        },
        cn_nodes={cn_slot: 1},
    )

    result = scan_tree(transport, "10.0.0.1")
    found = _observations(result)

    assert "bp/1/cnet/1" in found
    assert "bp/1/cnet/1/bp/1" not in found
    assert {row.address for row in result.chassis} == {""}


def test_local_slots_are_recorded_before_controlnet_descent():
    root = ()
    cn_slot = ((1, 1),)
    local_alias = ((1, 2),)
    cnet_alias = ((1, 1), (2, 1))
    transport = FakeTransport(
        identities={
            root: _module("root"),
            cn_slot: _module("cn", product_code=22, name="1756-CN2R/B"),
            local_alias: _module("alias", product_code=6, name="1756-IB16I/A"),
            cnet_alias: _module("alias", product_code=6, name="1756-IB16I/A"),
        },
        backplanes={root: _backplane("chassis-root", 4, entry_slot=0)},
        cn_nodes={cn_slot: 1},
    )

    result = scan_tree(transport, "10.0.0.1")
    found = _observations(result)

    assert found["bp/2"].attrs["serial"].upper() == "ALIAS"
    assert "bp/1/cnet/1" not in found
