from __future__ import annotations

from dataclasses import dataclass, field

from irt.scan.base import BackplaneInfo, ModuleInfo, Route
from irt.scan.probe import probe_chassis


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
        major=2,
        minor=1,
        status="00",
        serial=serial,
        product_name=name,
    )


@dataclass
class FakeTransport:
    identities: dict[Route, ModuleInfo] = field(default_factory=dict)
    backplanes: dict[Route, BackplaneInfo] = field(default_factory=dict)
    cn_nodes: dict[Route, int] = field(default_factory=dict)
    names: dict[Route, str] = field(default_factory=dict)
    programs: dict[Route, str] = field(default_factory=dict)

    def identity(self, route: Route):
        return self.identities.get(route)

    def backplane(self, route: Route):
        return self.backplanes.get(route)

    def cn_node(self, route: Route):
        return self.cn_nodes.get(route)

    def flex_modules(self, route: Route):
        return None

    def module_name(self, route: Route):
        return self.names.get(route)

    def program_name(self, route: Route):
        return self.programs.get(route)

    def close(self) -> None:
        pass


def test_probe_reports_chassis_modules_and_plc_program():
    truth = ((1, 1),)
    cn = ((1, 2),)
    transport = FakeTransport(
        identities={
            (): _module("root"),
            truth: _module(
                "plc", product_type=14, product_code=95, name="1756-L74/B"
            ),
            cn: _module("cn", product_code=22, name="1756-CN2R/B"),
        },
        backplanes={
            (): BackplaneInfo(
                size=4, serial="chassis", entry_module_slot=0, major_rev=1, minor_rev=1
            )
        },
        cn_nodes={cn: 5},
        names={truth: "Main controller"},
        programs={truth: "MainProgram"},
    )

    report = probe_chassis(transport, "10.0.0.1")

    assert report.error is None
    assert report.serial == "chassis"
    assert report.size == 4
    assert [(row.slot, row.info.serial) for row in report.modules] == [
        (0, "root"),
        (1, "plc"),
        (2, "cn"),
    ]
    assert report.modules[1].program_name == "MainProgram"
    assert report.modules[2].cn_node == 5
    assert report.empty_slots == 1


def test_probe_reports_an_unreachable_entry_point():
    report = probe_chassis(FakeTransport(), "10.0.0.1")

    assert report.error is not None
    assert report.modules == ()
