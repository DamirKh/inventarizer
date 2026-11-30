"""Read-only probe of one chassis for the Add System wizard.

This deliberately does not touch the database and does not descend into
ControlNet: it is a quick "can I see the entry point and what is in its
chassis?" report before a real scan is started.
"""

from __future__ import annotations

from dataclasses import dataclass

from irt.scan.base import BACKPLANE_PORT, ChassisTransport, ModuleInfo, child_route
from irt.scan.tree import (
    is_controlnet_candidate,
    is_plc,
)


@dataclass(frozen=True, slots=True)
class ProbeModule:
    slot: int | None
    address: str
    info: ModuleInfo
    module_name: str | None = None
    program_name: str | None = None
    cn_node: int | None = None


@dataclass(frozen=True, slots=True)
class ChassisProbe:
    entry_point: str
    serial: str | None = None
    size: int | None = None
    major_rev: int | None = None
    minor_rev: int | None = None
    modules: tuple[ProbeModule, ...] = ()
    empty_slots: int = 0
    error: str | None = None


def probe_chassis(
    transport: ChassisTransport,
    entry_point: str,
    *,
    max_slots: int = 16,
) -> ChassisProbe:
    root = transport.identity(())
    if root is None:
        return ChassisProbe(
            entry_point=entry_point,
            error="no response from the entry point",
        )

    backplane = transport.backplane(())
    size = backplane.size if backplane and backplane.size else None
    entry_slot = backplane.entry_module_slot if backplane else None
    modules = [
        ProbeModule(
            slot=entry_slot,
            address="",
            info=root,
            **_enrich(transport, (), root),
        )
    ]
    empty = 0
    slot_count = size or max_slots
    for slot in range(slot_count):
        if entry_slot is not None and slot == entry_slot:
            continue
        route = child_route((), BACKPLANE_PORT, slot)
        info = transport.identity(route)
        if info is None:
            empty += 1
            continue
        modules.append(
            ProbeModule(
                slot=slot,
                address=f"bp/{slot}",
                info=info,
                **_enrich(transport, route, info),
            )
        )

    return ChassisProbe(
        entry_point=entry_point,
        serial=backplane.serial if backplane else None,
        size=size,
        major_rev=backplane.major_rev if backplane else None,
        minor_rev=backplane.minor_rev if backplane else None,
        modules=tuple(modules),
        empty_slots=empty,
    )


def _enrich(transport: ChassisTransport, route, info: ModuleInfo) -> dict:
    module_name = None
    program_name = None
    cn_node = None
    if is_plc(info):
        module_name = transport.module_name(route)
        program_name = transport.program_name(route)
    elif is_controlnet_candidate(info):
        cn_node = transport.cn_node(route)
    return {
        "module_name": module_name,
        "program_name": program_name,
        "cn_node": cn_node,
    }


__all__ = ["ChassisProbe", "ProbeModule", "probe_chassis"]
