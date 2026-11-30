"""Turn a :class:`ScanResult` into append-only events.

This is the bridge between a transport-neutral scan and the database:

1. refresh projections so deltas are computed against the last known state;
2. resolve device identities (ambiguous ones go to ``identity_conflict``);
3. write one ``scan`` row and the observations that actually changed;
4. append device state and placement events for modules that were seen;
5. refresh projections again.

Everything happens in one transaction: a failed scan never leaves partial
history. Re-applying the same result is a no-op, which is what makes the
migration and sync code idempotent.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from irt.db.connect import transaction
from irt.db.projections import rebuild
from irt.db.repo import (
    append_chassis_observation,
    append_device_state,
    append_placement,
    ensure_device,
    get_or_create_node,
    record_identity_conflict,
    record_scan,
)
from irt.domain.hlc import HLC, decode
from irt.domain.identity import (
    DeviceIdentity,
    IdentityError,
    resolve_chassis_identity,
    resolve_identity,
)
from irt.domain.ids import new_id
from irt.domain.jsonutil import json_hash
from irt.domain.models import (
    DeviceStateRecord,
    ObservationDraft,
    PlacementRecord,
    ScanRecord,
)
from irt.scan.base import RawObservation, ScanResult


@dataclass(slots=True)
class ApplySummary:
    scan_id: str
    observations: int = 0
    unchanged: int = 0
    devices_created: int = 0
    state_changes: int = 0
    placement_changes: int = 0
    chassis_changes: int = 0
    conflicts: int = 0


def apply_scan(
    conn: sqlite3.Connection,
    result: ScanResult,
    *,
    station_id: str,
    system_id: str,
    clock: HLC,
    author: str | None = None,
    source: str = "scan",
    event_time: int | None = None,
    refresh_projections: bool = True,
    detect_events: bool = True,
) -> ApplySummary:
    summary = ApplySummary(scan_id=new_id())
    entry_point = result.stats.get("entry_point")
    scan = ScanRecord(
        scan_id=summary.scan_id,
        station_id=station_id,
        system_id=system_id,
        started_at=result.started_at,
        finished_at=result.finished_at,
        status=result.status,
        scanner_version=result.stats.get("scanner_version"),
        entry_point=str(entry_point) if entry_point else None,
        stats=result.stats,
    )

    cutoff = clock.last

    with transaction(conn):
        if refresh_projections:
            rebuild(conn)

        node_ids: dict[str, str] = {}
        _ensure_node_path(
            conn,
            system_id=system_id,
            address="",
            node_ids=node_ids,
            created_at=result.finished_at,
        )
        for raw_node in sorted(result.nodes, key=lambda item: _depth(item.address)):
            _ensure_node_path(
                conn,
                system_id=system_id,
                address=raw_node.address,
                node_ids=node_ids,
                created_at=result.finished_at,
                kind=raw_node.kind,
            )

        chassis_serials = {
            chassis.address: (chassis.serial or "").upper()
            for chassis in result.chassis
            if not chassis.is_synthetic and chassis.serial
        }
        identities: dict[str, DeviceIdentity] = {}
        devices: dict[str, str] = {}
        conflicts: list[tuple[str, dict[str, object]]] = []

        # Parents must be resolved before their children: a module without a
        # serial is identified by its parent device key plus its slot.
        ordered = sorted(
            (raw for raw in result.observations if raw.kind == "present"),
            key=lambda raw: len(raw.address.split("/")) if raw.address else 0,
        )
        for raw in ordered:
            parent = _nearest_parent(raw.address, identities)
            identity = _resolve(raw, parent=parent, conflicts=conflicts)
            if identity is None:
                continue
            identities[raw.address] = identity
            if identity.key in devices:
                continue
            existed = conn.execute(
                "SELECT 1 FROM device WHERE identity_key = ?", (identity.key,)
            ).fetchone()
            devices[identity.key] = ensure_device(
                conn,
                identity,
                created_at=result.finished_at,
                first_seen_at=result.finished_at,
                model=_text(raw.attrs.get("product_name")),
            )
            if existed is None:
                summary.devices_created += 1

        drafts: list[ObservationDraft] = []
        for raw in result.observations:
            node_id = _ensure_node_path(
                conn,
                system_id=system_id,
                address=raw.address,
                node_ids=node_ids,
                created_at=result.finished_at,
            )

            attrs = dict(raw.attrs)
            attrs_hash = json_hash(attrs)
            previous = conn.execute(
                """
                SELECT kind, attrs_hash FROM observation
                WHERE system_id = ? AND address = ?
                  AND (? IS NULL OR hlc <= ?)
                ORDER BY hlc DESC, station_id DESC
                LIMIT 1
                """,
                (system_id, raw.address, cutoff, cutoff),
            ).fetchone()
            if previous is not None and previous["kind"] == raw.kind and (
                previous["attrs_hash"] == attrs_hash
            ):
                summary.unchanged += 1
                continue

            identity = identities.get(raw.address)
            drafts.append(
                ObservationDraft(
                    address=raw.address,
                    kind=raw.kind,
                    attrs=attrs,
                    device_key=identity.key if identity else None,
                    node_id=node_id,
                    slot_key=_slot_key(raw.address, chassis_serials),
                )
            )

        summary.observations = record_scan(
            conn, scan, drafts, clock=clock, event_time=event_time
        )

        seen_chassis_serials: set[str] = set()
        for chassis in result.chassis:
            chassis_key = (chassis.serial or "").strip().upper()
            if chassis_key:
                if chassis_key in seen_chassis_serials:
                    # A route loop can reach the same backplane twice.
                    continue
                seen_chassis_serials.add(chassis_key)
            if chassis.is_synthetic:
                # Emulated by an adapter (e.g. 1784-PCIC): the path is useful
                # for routing, but there is no physical chassis to inventory.
                continue
            identity = _chassis_identity(chassis, identities)
            chassis_device_id: str | None = None
            if identity is not None:
                existed = conn.execute(
                    "SELECT 1 FROM device WHERE identity_key = ?", (identity.key,)
                ).fetchone()
                chassis_device_id = ensure_device(
                    conn,
                    identity,
                    created_at=result.finished_at,
                    first_seen_at=result.finished_at,
                    kind="chassis",
                )
                if existed is None:
                    summary.devices_created += 1
                summary.state_changes += _append_chassis_state(
                    conn,
                    chassis_device_id,
                    chassis,
                    clock=clock,
                    scan_id=summary.scan_id,
                    source=source,
                    event_time=event_time,
                    cutoff=cutoff,
                )
                summary.placement_changes += _append_chassis_placement(
                    conn,
                    chassis_device_id,
                    chassis,
                    system_id=system_id,
                    node_ids=node_ids,
                    created_at=result.finished_at,
                    clock=clock,
                    scan_id=summary.scan_id,
                    source=source,
                    event_time=event_time,
                    cutoff=cutoff,
                )

            previous = conn.execute(
                """
                SELECT serial, size, major_rev, minor_rev, status
                FROM chassis_observation
                WHERE system_id = ? AND address = ?
                  AND (? IS NULL OR hlc <= ?)
                ORDER BY hlc DESC, station_id DESC
                LIMIT 1
                """,
                (system_id, chassis.address, cutoff, cutoff),
            ).fetchone()
            if previous is not None and (
                previous["serial"] == chassis.serial
                and previous["size"] == chassis.size
                and previous["major_rev"] == chassis.major_rev
                and previous["minor_rev"] == chassis.minor_rev
                and previous["status"] == chassis.status
            ):
                continue
            append_chassis_observation(
                conn,
                obs_id=new_id(),
                scan_id=summary.scan_id,
                station_id=station_id,
                system_id=system_id,
                address=chassis.address,
                device_id=chassis_device_id,
                serial=chassis.serial,
                size=chassis.size,
                major_rev=chassis.major_rev,
                minor_rev=chassis.minor_rev,
                status=chassis.status,
                hlc=clock.now(event_time),
                observed_at=result.finished_at,
            )
            summary.chassis_changes += 1

        for device_key, candidates in conflicts:
            record_identity_conflict(
                conn,
                device_key=device_key,
                candidates=[candidates],
                seen_at=result.finished_at,
                scan_id=summary.scan_id,
            )
            summary.conflicts += 1

        for draft in drafts:
            if draft.kind != "present" or draft.device_key is None:
                continue
            device_id = devices[draft.device_key]
            node_id = draft.node_id
            if node_id is None:
                continue
            summary.state_changes += _append_state(
                conn,
                device_id,
                draft,
                clock=clock,
                scan_id=summary.scan_id,
                source=source,
                event_time=event_time,
                cutoff=cutoff,
            )
            summary.placement_changes += _append_placement(
                conn,
                device_id,
                node_id,
                draft,
                slot_key=draft.slot_key,
                clock=clock,
                scan_id=summary.scan_id,
                source=source,
                event_time=event_time,
                cutoff=cutoff,
            )

        if refresh_projections:
            rebuild(conn)
        if detect_events:
            from irt.db.topology import detect_redundancy_switches

            detect_redundancy_switches(conn, system_id)

    return summary


def _chassis_identity(chassis, identities: dict[str, DeviceIdentity]):
    adapter = identities.get(chassis.address)
    if adapter is None:
        adapter = _nearest_parent(chassis.address, identities)
    try:
        return resolve_chassis_identity(
            serial=chassis.serial,
            adapter_key=adapter.key if adapter is not None else None,
            is_synthetic=chassis.is_synthetic,
        )
    except IdentityError:
        return None


def _append_chassis_state(
    conn: sqlite3.Connection,
    device_id: str,
    chassis,
    *,
    clock: HLC,
    scan_id: str,
    source: str,
    event_time: int | None,
    cutoff: str | None,
) -> int:
    hw_rev = None
    if chassis.major_rev is not None and chassis.minor_rev is not None:
        hw_rev = f"{chassis.major_rev}.{chassis.minor_rev}"

    current = conn.execute(
        """
        SELECT hw_rev, status, size, module_name, program_name, cn_node
        FROM device_state
        WHERE device_id = ?
          AND (? IS NULL OR hlc <= ?)
        ORDER BY hlc DESC
        LIMIT 1
        """,
        (device_id, cutoff, cutoff),
    ).fetchone()
    if current is not None and (
        current["hw_rev"] == hw_rev
        and current["status"] == chassis.status
        and current["size"] == chassis.size
    ):
        return 0

    append_device_state(
        conn,
        DeviceStateRecord(
            device_id=device_id,
            hlc=clock.now(event_time),
            valid_from=clock_physical(clock),
            hw_rev=hw_rev,
            status=chassis.status,
            size=chassis.size,
            module_name=current["module_name"] if current is not None else None,
            program_name=current["program_name"] if current is not None else None,
            cn_node=current["cn_node"] if current is not None else None,
            source=source,
            scan_id=scan_id,
        ),
    )
    return 1


def _append_chassis_placement(
    conn: sqlite3.Connection,
    device_id: str,
    chassis,
    *,
    system_id: str,
    node_ids: dict[str, str],
    created_at: int,
    clock: HLC,
    scan_id: str,
    source: str,
    event_time: int | None,
    cutoff: str | None,
) -> int:
    node_id = _ensure_node_path(
        conn,
        system_id=system_id,
        address=chassis.address,
        node_ids=node_ids,
        created_at=created_at,
    )
    current = conn.execute(
        """
        SELECT location_id FROM placement
        WHERE device_id = ?
          AND (? IS NULL OR hlc <= ?)
        ORDER BY hlc DESC
        LIMIT 1
        """,
        (device_id, cutoff, cutoff),
    ).fetchone()
    if current is not None and current["location_id"] == node_id:
        return 0

    append_placement(
        conn,
        PlacementRecord(
            device_id=device_id,
            hlc=clock.now(event_time),
            valid_from=clock_physical(clock),
            location_id=node_id,
            slot_key=None,
            life_status="in_service",
            source=source,
            scan_id=scan_id,
        ),
    )
    return 1


def _depth(address: str) -> int:
    return len(address.split("/")) if address else 0


def _node_kind(address: str) -> str:
    if not address:
        return "chassis"
    parts = address.split("/")
    return "slot" if len(parts) >= 2 and parts[-2] == "bp" else "segment"


def _ensure_node_path(
    conn: sqlite3.Connection,
    *,
    system_id: str,
    address: str,
    node_ids: dict[str, str],
    created_at: int,
    kind: str | None = None,
) -> str:
    """Create a node and all of its ancestors, wiring parent_id by address."""
    existing = node_ids.get(address)
    if existing is not None:
        return existing

    parent_address = _parent_address(address)
    parent_id = None
    if parent_address is not None:
        parent_id = _ensure_node_path(
            conn,
            system_id=system_id,
            address=parent_address,
            node_ids=node_ids,
            created_at=created_at,
        )

    node_id = get_or_create_node(
        conn,
        system_id=system_id,
        address=address,
        kind=kind or _node_kind(address),
        parent_id=parent_id,
        created_at=created_at,
    )
    node_ids[address] = node_id
    return node_id


def _slot_key(address: str, chassis_serials: dict[str, str]) -> str | None:
    if not address:
        return None
    parts = address.split("/")
    if len(parts) < 2 or parts[-2] != "bp" or not parts[-1].isdigit():
        return None
    chassis = "/".join(parts[:-2])
    tail = parts[-1]
    serial = chassis_serials.get(chassis)
    if serial:
        return f"s:{serial}:{int(tail)}"
    return f"a:{address}"


def _parent_address(address: str) -> str | None:
    """Parent of ``bp/5`` is the root, parent of ``bp/5/cnet/4`` is ``bp/5``."""
    if not address:
        return None
    parts = address.split("/")
    if len(parts) < 2:
        return None
    return "/".join(parts[:-2])


def _nearest_parent(
    address: str, identities: dict[str, DeviceIdentity]
) -> DeviceIdentity | None:
    """Closest ancestor with a resolved device.

    For a module in a remote chassis the immediate parent address is a segment
    (``bp/2/cnet/6``) that holds no device; the identifying parent is the
    adapter at ``bp/2``.
    """
    candidate = _parent_address(address)
    while candidate is not None:
        identity = identities.get(candidate)
        if identity is not None:
            return identity
        candidate = _parent_address(candidate)
    return None


def _slot_of(address: str) -> int | None:
    if not address.startswith("bp/"):
        return None
    tail = address.rsplit("/", 1)[-1]
    try:
        return int(tail)
    except ValueError:
        return None


def _resolve(
    raw: RawObservation,
    *,
    parent: DeviceIdentity | None,
    conflicts: list[tuple[str, dict[str, object]]],
) -> DeviceIdentity | None:
    try:
        return resolve_identity(
            vendor=raw.attrs.get("vendor"),
            product_code=raw.attrs.get("product_code"),
            serial=raw.attrs.get("serial"),
            parent_key=parent.key if parent is not None else None,
            slot=_slot_of(raw.address),
        )
    except IdentityError as exc:
        key = f"unresolved:{raw.address}"
        conflict = {
            "address": raw.address,
            "reason": str(exc),
            "attrs": dict(raw.attrs),
        }
        conflicts.append((key, conflict))
        return None


def _append_state(
    conn: sqlite3.Connection,
    device_id: str,
    draft: ObservationDraft,
    *,
    clock: HLC,
    scan_id: str,
    source: str,
    event_time: int | None = None,
    cutoff: str | None = None,
) -> int:
    model = _text(draft.attrs.get("product_name"))
    major = draft.attrs.get("major")
    minor = draft.attrs.get("minor")
    firmware = f"{major}.{minor}" if major is not None and minor is not None else None
    status = _text(draft.attrs.get("status"))

    current = conn.execute(
        """
        SELECT model, firmware, status, module_name, program_name, cn_node
        FROM device_state
        WHERE device_id = ?
          AND (? IS NULL OR hlc <= ?)
        ORDER BY hlc DESC
        LIMIT 1
        """,
        (device_id, cutoff, cutoff),
    ).fetchone()
    has_module = "module_name" in draft.attrs
    has_program = "program_name" in draft.attrs
    has_cn = "cn_node" in draft.attrs
    module_name = (
        _text(draft.attrs.get("module_name")) if has_module else None
    ) or (current["module_name"] if current is not None else None)
    program_name = (
        _text(draft.attrs.get("program_name")) if has_program else None
    ) or (current["program_name"] if current is not None else None)
    cn_node = (
        _to_int(draft.attrs.get("cn_node")) if has_cn else None
    )
    if cn_node is None and current is not None:
        cn_node = current["cn_node"]

    if current is not None and (
        current["model"] == model
        and current["firmware"] == firmware
        and current["status"] == status
        and current["module_name"] == module_name
        and current["program_name"] == program_name
        and current["cn_node"] == cn_node
    ):
        return 0

    append_device_state(
        conn,
        DeviceStateRecord(
            device_id=device_id,
            hlc=clock.now(event_time),
            valid_from=clock_physical(clock),
            model=model,
            firmware=firmware,
            status=status,
            module_name=module_name,
            program_name=program_name,
            cn_node=cn_node,
            source=source,
            scan_id=scan_id,
        ),
    )
    return 1


def _append_placement(
    conn: sqlite3.Connection,
    device_id: str,
    node_id: str,
    draft: ObservationDraft,
    *,
    slot_key: str | None,
    clock: HLC,
    scan_id: str,
    source: str,
    event_time: int | None = None,
    cutoff: str | None = None,
) -> int:
    current = conn.execute(
        """
        SELECT location_id, slot_key FROM placement
        WHERE device_id = ?
          AND (? IS NULL OR hlc <= ?)
        ORDER BY hlc DESC
        LIMIT 1
        """,
        (device_id, cutoff, cutoff),
    ).fetchone()
    if (
        current is not None
        and current["location_id"] == node_id
        and current["slot_key"] == slot_key
    ):
        return 0

    append_placement(
        conn,
        PlacementRecord(
            device_id=device_id,
            hlc=clock.now(event_time),
            valid_from=clock_physical(clock),
            location_id=node_id,
            slot_key=slot_key,
            life_status="in_service",
            source=source,
            scan_id=scan_id,
        ),
    )
    return 1


def clock_physical(clock: HLC) -> int:
    """Physical milliseconds behind the clock's last value."""
    last = clock.last
    if last is None:
        return 0
    return decode(last)[0]


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _to_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
