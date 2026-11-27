"""Walk a single chassis and turn it into observations.

The engine knows nothing about pycomm3: it asks a :class:`ChassisTransport`
for identities and backplane information. That keeps the traversal logic
readable and lets the transport be replaced (SNMP, file replay, a test double)
without touching the algorithm.
"""

from __future__ import annotations

import time

from irt.domain.identity import is_inverted_serial
from irt.domain.models import ChassisRecord
from irt.scan.base import (
    BackplaneInfo,
    CancelToken,
    ChassisTransport,
    ModuleInfo,
    ProgressFn,
    RawNode,
    RawObservation,
    ScanResult,
)

DEFAULT_UNKNOWN_SIZE_PROBE = 16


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


def scan_chassis(
    transport: ChassisTransport,
    entry_point: str,
    *,
    system_id: str,
    max_slots: int | None = None,
    unknown_size_probe: int = DEFAULT_UNKNOWN_SIZE_PROBE,
    cancel: CancelToken | None = None,
    progress: ProgressFn | None = None,
) -> ScanResult:
    """Enumerate one chassis: its adapter, every slot and every module."""

    def report(message: str) -> None:
        if progress is not None:
            progress(message)

    def stopped() -> bool:
        return cancel is not None and cancel.cancelled

    started_at = now_ms()
    report(f"identify {entry_point}")

    root = transport.identity(entry_point)
    if root is None:
        return ScanResult(
            system_id=system_id,
            started_at=started_at,
            finished_at=now_ms(),
            status="failed",
            stats={"error": "no response from the entry point"},
        )

    backplane: BackplaneInfo | None = transport.backplane(entry_point)
    entry_slot = backplane.entry_module_slot if backplane is not None else None

    root_attrs = module_attrs(root)
    if entry_slot is not None:
        # The adapter physically occupies a slot; record it there so that a
        # live scan and a migrated snapshot describe the same chassis.
        root_attrs["slot"] = entry_slot
    observations: list[RawObservation] = [
        RawObservation(address="", kind="present", attrs=root_attrs)
    ]
    seen_serials = {root.serial}

    known_size = bool(backplane and backplane.size)
    if backplane is not None and backplane.size:
        slot_count = backplane.size
    elif max_slots is not None:
        slot_count = max_slots
    else:
        slot_count = unknown_size_probe

    present = 0
    empty = 0
    silent = 0
    status = "ok"

    for slot in range(slot_count):
        if stopped():
            status = "partial"
            break
        if entry_slot is not None and slot == entry_slot:
            # The entry adapter was already recorded as the root.
            continue

        address = f"bp/{slot}"
        report(f"{entry_point}/{address}")
        info = transport.identity(f"{entry_point}/{address}")

        if info is not None:
            if info.serial in seen_serials:
                # The same module is reachable by two paths (routing alias):
                # record it once, at its first address.
                continue
            seen_serials.add(info.serial)
            observations.append(
                RawObservation(address=address, kind="present", attrs=module_attrs(info))
            )
            present += 1
            continue

        kind = "empty" if known_size else "no_response"
        observations.append(RawObservation(address=address, kind=kind))
        if kind == "empty":
            empty += 1
        else:
            silent += 1

    nodes: list[RawNode] = [RawNode(address="", kind="chassis")]
    nodes.extend(RawNode(address=f"bp/{slot}", kind="slot") for slot in range(slot_count))

    chassis_records: tuple[ChassisRecord, ...] = ()
    emulated = backplane is not None and is_inverted_serial(
        backplane.serial, root.serial
    )
    if backplane is not None and not emulated:
        chassis_records = (
            ChassisRecord(
                address="",
                serial=backplane.serial or None,
                size=backplane.size,
                major_rev=backplane.major_rev,
                minor_rev=backplane.minor_rev,
                status=backplane.status,
            ),
        )

    return ScanResult(
        system_id=system_id,
        started_at=started_at,
        finished_at=now_ms(),
        observations=tuple(observations),
        nodes=tuple(nodes),
        chassis=chassis_records,
        status=status,
        stats={
            "entry_point": entry_point,
            "emulated_backplane": emulated,
            "slots": slot_count,
            "backplane_size_known": known_size,
            "present": present,
            "empty": empty,
            "no_response": silent,
        },
    )
