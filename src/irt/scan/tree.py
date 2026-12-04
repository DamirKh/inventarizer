"""RSLogix-style recursive scan of one system.

The scanner follows one entry point and builds the logical tree:

    ""                         root chassis
    "bp/4"                     local slot
    "bp/2/cnet/13"             ControlNet node behind slot 2
    "bp/2/cnet/13/bp/1"        slot 1 of that remote chassis

All requests go through one transport session and explicit route paths.  The
traversal does not depend on class 0x66 for adapters that do not implement it:
PCIC/RN15S and Flex/PointIO adapters have product-specific fallbacks.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from irt.domain.hardware import is_flex_adapter as _is_flex_adapter
from irt.domain.hardware import is_virtual_backplane as _is_virtual_backplane
from irt.domain.identity import is_inverted_serial
from irt.domain.models import ChassisRecord, ScanStatus
from irt.scan.base import (
    BACKPLANE_PORT,
    CNET_PORT,
    BackplaneInfo,
    CancelToken,
    ChassisTransport,
    ModuleInfo,
    ProgressFn,
    RawNode,
    RawObservation,
    Route,
    ScanResult,
    child_route,
)

# Product codes that identify a ControlNet interface.  1756-CN2R is 22,
# 1756-CNB is 7.  Other communication adapters are checked by name and by the
# ControlNet object attribute.
CONTROLNET_CODES = {7, 22}

# Flex/PointIO adapters return a list of module type codes from class 0x78
# instead of exposing identity objects at slot routes.  A code is enough to
# inventory the module, even when the catalog name is not known yet.
FLEX_MODULE_NAMES = {
    641: "1794-IB16",  # 16 Point 24V DC Input Sink
    401: "1794-OB16",  # 16 Point 24V DC Output Source
}


def flex_module_info(code: int) -> ModuleInfo:
    return ModuleInfo(
        vendor=1,
        product_type=7,
        product_code=code,
        major=0,
        minor=0,
        status="",
        serial="",
        product_name=FLEX_MODULE_NAMES.get(code, f"Flex module {code}"),
    )


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def module_attrs(info: ModuleInfo) -> dict[str, object]:
    return {
        "vendor": info.vendor,
        "product_type": info.product_type,
        "product_code": info.product_code,
        "major": info.major,
        "minor": info.minor,
        "status": info.status,
        "serial": info.serial,
        "product_name": info.product_name,
    }


def is_virtual_backplane(info: ModuleInfo) -> bool:
    return _is_virtual_backplane(info.product_code, info.product_name)


def is_flex_adapter(info: ModuleInfo) -> bool:
    return _is_flex_adapter(info.product_code, info.product_name)


def is_plc(info: ModuleInfo) -> bool:
    return info.product_type == 14 or info.product_name.startswith("1756-L")


def is_controlnet_candidate(info: ModuleInfo) -> bool:
    if is_virtual_backplane(info) or is_flex_adapter(info):
        return False
    if info.product_code in CONTROLNET_CODES:
        return True
    name = info.product_name.upper()
    return info.product_type == 12 and ("CN" in name or "CONTROLNET" in name)


@dataclass(frozen=True, slots=True)
class ScanOptions:
    max_slots: int | None = None
    max_cn_nodes: int = 99
    max_depth: int = 4
    unknown_slots: int = 100
    enrich: bool = True


@dataclass(slots=True)
class _Found:
    observations: dict[str, RawObservation] = field(default_factory=dict)
    nodes: dict[str, str] = field(default_factory=dict)
    chassis: dict[str, ChassisRecord] = field(default_factory=dict)
    seen_serials: set[str] = field(default_factory=set)
    seen_chassis: set[str] = field(default_factory=set)
    devices: int = 0
    empty: int = 0
    no_response: int = 0
    cn_nodes: int = 0
    virtual: int = 0


class _TreeScanner:
    def __init__(
        self,
        transport: ChassisTransport,
        *,
        options: ScanOptions,
        cancel: CancelToken | None,
        progress: ProgressFn | None,
    ) -> None:
        self.transport = transport
        self.options = options
        self.cancel = cancel
        self.progress = progress
        self.found = _Found()
        self.cancelled = False

    def report(self, message: str) -> None:
        if self.progress is not None:
            self.progress(message)

    def stopped(self) -> bool:
        if self.cancel is not None and self.cancel.cancelled:
            self.cancelled = True
        return self.cancelled

    # -- recording ----------------------------------------------------------
    def observe(self, address: str, kind: str, attrs: dict | None = None) -> None:
        self.found.observations[address] = RawObservation(
            address=address, kind=kind, attrs=attrs or {}
        )

    def node(self, address: str, kind: str) -> None:
        self.found.nodes.setdefault(address, kind)

    def remember(self, info: ModuleInfo) -> bool:
        """Return False when this physical module was already seen."""
        serial = (info.serial or "").strip().upper()
        if not serial:
            return True
        if serial in self.found.seen_serials:
            return False
        self.found.seen_serials.add(serial)
        return True

    # -- traversal ----------------------------------------------------------
    def scan(self, entry_point: str, system_id: str) -> ScanResult:
        started_at = now_ms()
        root = self.transport.identity(())
        if root is None:
            return ScanResult(
                system_id=system_id,
                started_at=started_at,
                finished_at=now_ms(),
                status="failed",
                stats={"entry_point": entry_point, "error": "no response from entry point"},
            )
        self.remember(root)
        self.report(f"identify {entry_point}")
        backplane = self.transport.backplane(())
        self.scan_backplane(
            (),
            "",
            root,
            backplane=backplane,
            depth=0,
            is_root=True,
        )
        status: ScanStatus = "partial" if self.cancelled else "ok"
        return ScanResult(
            system_id=system_id,
            started_at=started_at,
            finished_at=now_ms(),
            observations=tuple(self.found.observations.values()),
            nodes=tuple(
                RawNode(address=address, kind=kind)
                for address, kind in self.found.nodes.items()
            ),
            chassis=tuple(self.found.chassis.values()),
            status=status,
            stats={
                "entry_point": entry_point,
                "devices": self.found.devices,
                "empty": self.found.empty,
                "no_response": self.found.no_response,
                "chassis": len(self.found.chassis),
                "cn_nodes": self.found.cn_nodes,
                "virtual_backplanes": self.found.virtual,
            },
        )

    def scan_backplane(
        self,
        route: Route,
        address: str,
        info: ModuleInfo,
        *,
        backplane: BackplaneInfo | None,
        depth: int,
        is_root: bool,
    ) -> None:
        if self.stopped() or depth > self.options.max_depth:
            return

        emulated = bool(
            backplane
            and is_inverted_serial(backplane.serial, info.serial)
        )
        if backplane is not None and backplane.serial and not emulated:
            chassis_serial = backplane.serial.strip().upper()
            if chassis_serial in self.found.seen_chassis:
                # The same physical backplane is reachable through another
                # route (a ControlNet loop): do not add it again and do not
                # walk its slots a second time.
                return
            self.found.seen_chassis.add(chassis_serial)

        if is_root:
            self.node(address, "chassis")
            attrs = module_attrs(info)
            if backplane and backplane.entry_module_slot is not None:
                attrs["slot"] = backplane.entry_module_slot
            self.observe(address, "present", attrs)

        if backplane is not None and not emulated:
            self.found.chassis[address] = ChassisRecord(
                address=address,
                serial=backplane.serial,
                size=backplane.size,
                major_rev=backplane.major_rev,
                minor_rev=backplane.minor_rev,
                status=backplane.status,
            )
        elif is_virtual_backplane(info):
            self.found.virtual += 1

        entry_slot = backplane.entry_module_slot if backplane else None
        flex_codes = None
        if backplane is None and is_flex_adapter(info):
            flex_codes = self.transport.flex_modules(route)

        if backplane is not None and backplane.size:
            slots = backplane.size
            known_size = True
        elif flex_codes is not None:
            slots = len(flex_codes)
            known_size = True
        elif is_flex_adapter(info):
            # Some PointIO/Flex adapters do not expose class 0x78; probe a
            # bounded window instead of giving up on the chassis.
            slots = self.options.max_slots or 16
            known_size = False
        elif is_virtual_backplane(info):
            slots = self.options.max_slots or self.options.unknown_slots
            known_size = False
        elif is_root:
            slots = self.options.max_slots or 16
            known_size = False
        else:
            return

        pending: list[tuple[Route, str, ModuleInfo, int | None]] = []
        for slot in range(slots):
            if self.stopped():
                return
            if entry_slot is not None and slot == entry_slot:
                self.node(_slot_address(address, slot), "slot")
                continue
            slot_address = _slot_address(address, slot)
            slot_route = child_route(route, BACKPLANE_PORT, slot)
            self.report(f"{address or 'root'} / slot {slot}")
            if flex_codes is not None:
                code = flex_codes[slot] if slot < len(flex_codes) else 0
                if not code:
                    continue
                child = flex_module_info(code)
            else:
                child = self.transport.identity(slot_route)
            if child is None:
                if is_virtual_backplane(info):
                    # A virtual backplane has no physical slots: silence
                    # means the module is absent, not that it failed.
                    continue
                kind = "empty" if known_size else "no_response"
                self.observe(slot_address, kind)
                self.node(slot_address, "slot")
                if kind == "empty":
                    self.found.empty += 1
                else:
                    self.found.no_response += 1
                continue
            if not self.remember(child):
                continue

            self.found.devices += 1
            attrs = module_attrs(child)
            cn_node = self.controlnet_node(slot_route, child)
            if cn_node is not None:
                attrs["cn_node"] = cn_node
            attrs.update(self.enrich(slot_route, child, cn_node=cn_node))
            self.observe(slot_address, "present", attrs)
            self.node(slot_address, "slot")

            if (
                is_controlnet_candidate(child)
                or cn_node is not None
                or is_virtual_backplane(child)
                or is_flex_adapter(child)
            ):
                pending.append((slot_route, slot_address, child, cn_node))

        # Local slots must be recorded before descending into a ControlNet
        # network: a module reachable through a redundant CN path could
        # otherwise be attributed to the remote route instead of its real
        # local slot.
        for slot_route, slot_address, child, cn_node in pending:
            if self.stopped():
                return
            if is_controlnet_candidate(child) or cn_node is not None:
                self.scan_controlnet(slot_route, slot_address, depth + 1)
            if is_virtual_backplane(child) or is_flex_adapter(child):
                self.scan_backplane(
                    slot_route,
                    slot_address,
                    child,
                    backplane=self.transport.backplane(slot_route),
                    depth=depth + 1,
                    is_root=False,
                )

    def scan_controlnet(self, route: Route, address: str, depth: int) -> None:
        if self.stopped() or depth > self.options.max_depth:
            return
        self.report(f"ControlNet behind {address}")
        for node in range(self.options.max_cn_nodes + 1):
            if self.stopped():
                return
            node_route = child_route(route, CNET_PORT, node)
            info = self.transport.identity(node_route)
            if info is None:
                continue
            if not self.remember(info):
                continue
            node_address = f"{address}/cnet/{node}"
            self.found.cn_nodes += 1
            self.found.devices += 1
            backplane = self.transport.backplane(node_route)
            attrs = module_attrs(info)
            attrs["cn_node"] = node
            if backplane is not None and backplane.entry_module_slot is not None:
                # The ControlNet node is a module inside the remote chassis.
                # Class 0x66 reports the slot it occupies, which the address
                # alone cannot express.
                attrs["slot"] = backplane.entry_module_slot
            attrs.update(self.enrich(node_route, info, cn_node=node))
            self.observe(node_address, "present", attrs)
            self.node(node_address, "segment")

            self.scan_backplane(
                node_route,
                node_address,
                info,
                backplane=backplane,
                depth=depth,
                is_root=False,
            )

    # -- enrichment ---------------------------------------------------------
    def controlnet_node(self, route: Route, info: ModuleInfo) -> int | None:
        if not is_controlnet_candidate(info):
            return None
        return self.transport.cn_node(route)

    def enrich(
        self, route: Route, info: ModuleInfo, *, cn_node: int | None = None
    ) -> dict[str, object]:
        if not self.options.enrich:
            return {}
        attrs: dict[str, object] = {}
        if is_plc(info):
            program = self.transport.program_name(route)
            if program:
                attrs["program_name"] = program
        elif cn_node is None:
            node = self.controlnet_node(route, info)
            if node is not None:
                attrs["cn_node"] = node
        return attrs


def _slot_address(address: str, slot: int) -> str:
    return f"{address}/bp/{slot}" if address else f"bp/{slot}"


def scan_tree(
    transport: ChassisTransport,
    entry_point: str,
    *,
    system_id: str = "",
    max_slots: int | None = None,
    max_cn_nodes: int = 99,
    max_depth: int = 4,
    enrich: bool = True,
    cancel: CancelToken | None = None,
    progress: ProgressFn | None = None,
) -> ScanResult:
    """Walk the whole tree from one entry point and return one ScanResult."""
    scanner = _TreeScanner(
        transport,
        options=ScanOptions(
            max_slots=max_slots,
            max_cn_nodes=max_cn_nodes,
            max_depth=max_depth,
            enrich=enrich,
        ),
        cancel=cancel,
        progress=progress,
    )
    try:
        result = scanner.scan(entry_point, system_id)
    finally:
        transport.close()
    return result


__all__ = [
    "ScanOptions",
    "is_controlnet_candidate",
    "is_flex_adapter",
    "is_plc",
    "is_virtual_backplane",
    "module_attrs",
    "scan_tree",
]
