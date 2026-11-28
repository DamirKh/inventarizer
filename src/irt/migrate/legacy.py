"""Import pickle snapshots produced by CIP_IRT.

The legacy application stored one flat dictionary of modules per system and
kept previous snapshots as whole files. We import the last snapshot of every
system (``<System>.data`` or ``global.data``) and turn it into a single
``legacy`` scan.

Design notes:

* Unpickling is restricted to builtin containers and scalars: a migration tool
  should not execute arbitrary code from a file it did not create.
* The old module dictionary was keyed by serial in early versions and by path
  in later ones. Only the ``path`` field is trusted.
* Backplanes are imported as empty-slot observations when the backplane serial
  can be matched to a module; unmatched backplanes are reported, not guessed.
"""

from __future__ import annotations

import json
import pickle
import re
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from irt.db.apply import apply_scan, clock_physical
from irt.db.projections import rebuild
from irt.db.repo import (
    append_chassis_observation,
    append_declared,
    ensure_station,
    ensure_system_named,
)
from irt.domain.hlc import HLC, encode
from irt.domain.identity import is_inverted_serial, normalize_serial
from irt.domain.ids import new_id
from irt.domain.models import ChassisRecord, DeclaredRecord
from irt.scan.address import AddressError, normalize
from irt.scan.base import RawNode, RawObservation, ScanResult

IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
TIME_SUFFIX_RE = re.compile(r"\.\d{8}(?:[T_]\d{2,6})?$")
SNAPSHOT_STAMP_RE = re.compile(r"\.(\d{8})_(\d{2})(\d{2})(\d{2})?$")

_ALLOWED_GLOBALS = {
    "dict",
    "list",
    "tuple",
    "set",
    "frozenset",
    "str",
    "int",
    "float",
    "bytes",
    "bytearray",
    "bool",
    "complex",
}


class LegacyFormatError(ValueError):
    """Raised when a legacy file cannot be understood."""


class SafeUnpickler(pickle.Unpickler):
    """Unpickler that only allows builtin data types."""

    def find_class(self, module: str, name: str):
        if module in {"builtins", "__builtin__"} and name in _ALLOWED_GLOBALS:
            return super().find_class(module, name)
        raise pickle.UnpicklingError(f"unsupported object in legacy file: {module}.{name}")


@dataclass(slots=True)
class LegacyModule:
    address: str
    attrs: dict[str, object]


@dataclass(slots=True)
class LegacySnapshot:
    source: Path
    system_name: str
    entry_point: str | None
    modules: list[LegacyModule] = field(default_factory=list)
    chassis: list[ChassisRecord] = field(default_factory=list)
    empty_addresses: list[str] = field(default_factory=list)
    taken_at: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class MigrationReport:
    source: Path
    system_name: str
    system_id: str | None = None
    scan_id: str | None = None
    observations: int = 0
    devices_created: int = 0
    comments_matched: int = 0
    comments_unmatched: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def discover_snapshots(path: Path, *, include_prev: bool = False) -> list[Path]:
    """Return the last snapshot per system and, optionally, the prev/ history."""
    path = Path(path).expanduser()
    if path.is_file():
        return [path]

    files = sorted(item for item in path.glob("*.data") if item.is_file())
    per_system = [item for item in files if item.name != "global.data"]
    latest = per_system or [item for item in files if item.name == "global.data"]
    if not include_prev:
        return latest

    prev_dir = path / "prev"
    if not prev_dir.is_dir():
        return latest
    history = sorted(
        (item for item in prev_dir.glob("*.data") if item.is_file()),
        key=snapshot_timestamp,
    )
    return history + latest


def snapshot_timestamp(path: Path) -> int:
    """Scan time from the file name (``System.20241016_0454.data``), else mtime."""
    match = SNAPSHOT_STAMP_RE.search(path.stem)
    if match:
        date, hour, minute, second = match.groups()
        text = f"{date}{hour}{minute}{second or '00'}"
        moment = datetime.strptime(text, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        return int(moment.timestamp() * 1000)
    try:
        return int(path.stat().st_mtime * 1000)
    except OSError:
        return 0


def load_snapshot(
    path: Path,
    *,
    entry_point: str | None = None,
    taken_at: int | None = None,
) -> LegacySnapshot:
    path = Path(path).expanduser()
    try:
        with path.open("rb") as handle:
            payload = SafeUnpickler(handle).load()
    except (OSError, pickle.UnpicklingError, EOFError) as exc:
        raise LegacyFormatError(f"{path}: cannot read legacy snapshot: {exc}") from exc

    if not isinstance(payload, dict):
        raise LegacyFormatError(f"{path}: expected a dictionary, got {type(payload).__name__}")

    modules_raw = payload.get("module") or {}
    if not isinstance(modules_raw, dict):
        raise LegacyFormatError(f"{path}: 'module' is not a dictionary")

    system_name = _detect_system_name(modules_raw, path)
    snapshot = LegacySnapshot(
        source=path,
        system_name=system_name,
        entry_point=entry_point or _detect_entry_point(modules_raw),
        taken_at=taken_at if taken_at is not None else snapshot_timestamp(path),
    )

    addresses: dict[str, LegacyModule] = {}
    empty_candidates: list[str] = []
    backplanes_seen = 0

    for module in modules_raw.values():
        if not isinstance(module, dict):
            continue
        raw_path = module.get("path")
        if not raw_path:
            snapshot.warnings.append(f"module without path: {module.get('serial')!r}")
            continue

        product_name = module.get("product_name")
        product_type = module.get("product_type")

        if product_type == "Backplane":
            # A synthetic chassis object: not a device, but it tells us how
            # many slots the chassis has and where those slots live.
            backplanes_seen += 1
            try:
                chassis = _chassis_address(raw_path)
            except AddressError as exc:
                snapshot.warnings.append(f"unsupported backplane path {raw_path!r}: {exc}")
                continue
            size = _safe_size(module.get("size"))
            snapshot.chassis.append(
                ChassisRecord(
                    address=chassis,
                    serial=module.get("serial"),
                    size=size or None,
                    major_rev=module.get("major"),
                    minor_rev=module.get("minor"),
                    status=_status_hex(module.get("status")),
                )
            )
            for slot in range(size):
                empty_candidates.append(f"{chassis}/bp/{slot}" if chassis else f"bp/{slot}")
            continue

        try:
            address = _normalise_legacy_path(str(raw_path))
        except AddressError as exc:
            snapshot.warnings.append(f"unsupported path {raw_path!r}: {exc}")
            continue

        if product_name == "Empty slot":
            empty_candidates.append(address)
            continue

        addresses[address] = LegacyModule(address=address, attrs=_module_attrs(module))

    snapshot.modules = sorted(addresses.values(), key=lambda item: item.address)
    present = {module.address for module in snapshot.modules}
    snapshot.empty_addresses = sorted(
        {address for address in empty_candidates if address not in present}
    )
    if not backplanes_seen:
        snapshot.empty_addresses.extend(_empty_slots_from_backplanes(payload, snapshot))
    snapshot.empty_addresses = sorted(set(snapshot.empty_addresses))
    kept_chassis: list[ChassisRecord] = []
    for chassis in snapshot.chassis:
        flagged = _with_virtual_flag(chassis, snapshot.modules)
        if flagged.is_synthetic:
            snapshot.warnings.append(
                f"emulated chassis at {chassis.address!r} excluded from assets"
            )
            continue
        kept_chassis.append(flagged)
    snapshot.chassis = kept_chassis
    return snapshot


def load_main_config(path: Path) -> dict[str, str]:
    """Read ``main_prog.cfg`` and return ``{system_name: entry_point}``."""
    path = Path(path).expanduser()
    if not path.exists():
        return {}
    try:
        with path.open("rb") as handle:
            payload = SafeUnpickler(handle).load()
    except (OSError, pickle.UnpicklingError, EOFError):
        return {}
    if not isinstance(payload, list):
        return {}
    result: dict[str, str] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        name = item.get("system_name")
        entry = item.get("entry_point")
        if isinstance(name, str) and isinstance(entry, str) and entry:
            result[name] = entry
    return result


def _with_virtual_flag(chassis: ChassisRecord, modules: list[LegacyModule]) -> ChassisRecord:
    """PCIC-style adapters emulate a chassis and report an inverted serial."""
    candidates = [
        module
        for module in modules
        if module.address == chassis.address
        or _parent_of(module.address) == chassis.address
    ]
    for module in candidates:
        if is_inverted_serial(chassis.serial, module.attrs.get("serial")):
            return replace(chassis, is_synthetic=True)
    return chassis


def _parent_of(address: str) -> str | None:
    if not address:
        return None
    parts = address.split("/")
    if len(parts) < 2:
        return None
    return "/".join(parts[:-2])


def snapshot_to_scan(snapshot: LegacySnapshot, *, system_id: str) -> ScanResult:
    observations: list[RawObservation] = [
        RawObservation(address=module.address, kind="present", attrs=module.attrs)
        for module in snapshot.modules
    ]
    observations.extend(
        RawObservation(address=address, kind="empty") for address in snapshot.empty_addresses
    )
    return ScanResult(
        system_id=system_id,
        started_at=snapshot.taken_at,
        finished_at=snapshot.taken_at,
        observations=tuple(observations),
        nodes=tuple(_nodes_for(observations)),
        chassis=tuple(snapshot.chassis),
        status="legacy",
        stats={
            "source": "legacy",
            "file": snapshot.source.name,
            "entry_point": snapshot.entry_point,
            "modules": len(snapshot.modules),
            "empty": len(snapshot.empty_addresses),
        },
    )


def migrate_snapshot(
    conn: sqlite3.Connection,
    snapshot: LegacySnapshot,
    *,
    station_id: str,
    clock: HLC,
    author: str = "migration",
    system_id: str | None = None,
    naming_hlc: str | None = None,
    refresh_projections: bool = True,
) -> MigrationReport:
    report = MigrationReport(source=snapshot.source, system_name=snapshot.system_name)
    report.warnings = list(snapshot.warnings)

    now = snapshot.taken_at or 0
    ensure_station(conn, station_id, "legacy CIP_IRT", created_at=now)
    if system_id is None:
        # Naming is a decision, not a historical fact: use its own clock so the
        # scan clock stays at the snapshot's timestamp.
        name_clock = HLC(station_id)
        system_id = ensure_system_named(
            conn,
            snapshot.system_name,
            entry_point=snapshot.entry_point,
            station_id=station_id,
            hlc=naming_hlc or name_clock.now(),
            created_at=now,
            author=author,
        )
    report.system_id = system_id

    result = snapshot_to_scan(snapshot, system_id=system_id)
    summary = apply_scan(
        conn,
        result,
        station_id=station_id,
        system_id=system_id,
        clock=clock,
        author=author,
        source="legacy",
        event_time=snapshot.taken_at,
        refresh_projections=refresh_projections,
        detect_events=False,
    )
    report.scan_id = summary.scan_id
    report.observations = summary.observations
    report.devices_created = summary.devices_created

    if refresh_projections:
        rebuild(conn)
    return report


def find_scan_by_file(
    conn: sqlite3.Connection, system_id: str, filename: str
) -> sqlite3.Row | None:
    rows = conn.execute(
        "SELECT scan_id, station_id, finished_at, stats_json FROM scan "
        "WHERE system_id = ? ORDER BY finished_at DESC",
        (system_id,),
    ).fetchall()
    for row in rows:
        try:
            stats = json.loads(row["stats_json"] or "{}")
        except json.JSONDecodeError:
            continue
        if stats.get("file") == filename:
            return row
    return None


def backfill_chassis(
    conn: sqlite3.Connection,
    snapshot: LegacySnapshot,
    scan_row: sqlite3.Row,
    *,
    system_id: str,
) -> int:
    """Add chassis facts to an already imported scan (schema v4 backfill)."""
    existing = conn.execute(
        "SELECT 1 FROM chassis_observation WHERE scan_id = ? LIMIT 1",
        (scan_row["scan_id"],),
    ).fetchone()
    if existing is not None:
        return 0
    count = 0
    for chassis in snapshot.chassis:
        append_chassis_observation(
            conn,
            obs_id=new_id(),
            scan_id=scan_row["scan_id"],
            station_id=scan_row["station_id"],
            system_id=system_id,
            address=chassis.address,
            serial=chassis.serial,
            size=chassis.size,
            major_rev=chassis.major_rev,
            minor_rev=chassis.minor_rev,
            status=chassis.status,
            hlc=encode(scan_row["finished_at"], 0),
            observed_at=scan_row["finished_at"],
        )
        count += 1
    return count


def legacy_scan_exists(
    conn: sqlite3.Connection, system_id: str, filename: str
) -> bool:
    """An imported snapshot is identified by its source file name."""
    rows = conn.execute(
        "SELECT stats_json FROM scan WHERE system_id = ?", (system_id,)
    ).fetchall()
    for row in rows:
        try:
            stats = json.loads(row["stats_json"] or "{}")
        except json.JSONDecodeError:
            continue
        if stats.get("file") == filename:
            return True
    return False


def migrate_comments(
    conn: sqlite3.Connection,
    comments: dict[str, str],
    *,
    station_id: str,
    clock: HLC,
    author: str = "migration",
) -> tuple[int, list[str]]:
    """Attach legacy comments to devices by serial; return (matched, unmatched)."""
    matched = 0
    unmatched: list[str] = []
    now = clock_physical(clock)

    for serial, text in comments.items():
        normalised = normalize_serial(serial)
        device = conn.execute(
            "SELECT device_id FROM device WHERE serial = ?", (normalised,)
        ).fetchone()
        if device is None:
            unmatched.append(serial)
            continue
        append_declared(
            conn,
            DeclaredRecord(
                dec_id=new_id(),
                entity_type="device",
                entity_id=device["device_id"],
                field="comment",
                value=text,
                hlc=clock.now(),
                station_id=station_id,
                created_at=now,
                author=author,
            ),
        )
        matched += 1

    rebuild(conn)
    return matched, unmatched


def parse_comments(path: Path) -> dict[str, str]:
    """Parse ``comments.txt`` in the legacy format: serial line, indented body."""
    path = Path(path).expanduser()
    if not path.exists():
        return {}
    comments: dict[str, list[str]] = {}
    current: str | None = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("#"):
            continue
        if line.startswith("  "):
            if current is not None:
                comments.setdefault(current, []).append(line.strip())
            continue
        if not line.strip():
            continue
        current = line.split()[0]
    return {serial: "\n".join(lines) for serial, lines in comments.items() if lines}


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _normalise_legacy_path(raw: str) -> str:
    parts = [part for part in raw.replace("\\", "/").split("/") if part and part != "."]
    while parts and parts[0].lower() not in {"bp", "cnet"}:
        parts.pop(0)
    if not parts:
        return ""
    return normalize("/".join(parts))


def _chassis_address(raw: str) -> str:
    """Turn ``/bp/3/cnet/22/bp`` into ``bp/3/cnet/22`` and ``/bp`` into ``""``."""
    parts = [part for part in raw.replace("\\", "/").split("/") if part and part != "."]
    while parts and parts[0].lower() not in {"bp", "cnet"}:
        parts.pop(0)
    if parts and parts[-1].lower() == "bp":
        parts.pop()
    if not parts:
        return ""
    return normalize("/".join(parts))


def _module_attrs(module: dict) -> dict[str, object]:
    return {
        "vendor": module.get("vendor#"),
        "product_type": module.get("product_type#"),
        "product_code": module.get("product_code"),
        "major": module.get("major"),
        "minor": module.get("minor"),
        "status": _status_hex(module.get("status")),
        "serial": module.get("serial"),
        "product_name": module.get("product_name"),
    }


def _safe_size(value: object) -> int:
    try:
        return max(0, int(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _status_hex(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.hex()
    return str(value)


def _detect_system_name(modules: dict, path: Path) -> str:
    named = {
        str(module["system"])
        for module in modules.values()
        if isinstance(module, dict) and module.get("system")
    }
    if len(named) == 1:
        return named.pop()

    prefixes = set()
    for module in modules.values():
        if not isinstance(module, dict):
            continue
        raw = str(module.get("path") or "")
        first = raw.replace("\\", "/").lstrip("/").split("/", 1)[0]
        if first and first.lower() not in {"bp", "cnet"}:
            prefixes.add(first)
    if len(prefixes) == 1:
        return prefixes.pop()

    stem = TIME_SUFFIX_RE.sub("", path.stem)
    return stem or "Legacy system"


def _detect_entry_point(modules: dict) -> str | None:
    prefixes = set()
    for module in modules.values():
        if not isinstance(module, dict):
            continue
        raw = str(module.get("path") or "")
        first = raw.replace("\\", "/").lstrip("/").split("/", 1)[0]
        if first and first.lower() not in {"bp", "cnet"}:
            prefixes.add(first)
    if len(prefixes) == 1:
        candidate = prefixes.pop()
        if IP_RE.match(candidate) or "." in candidate:
            return candidate
    return None


def _empty_slots_from_backplanes(payload: dict, snapshot: LegacySnapshot) -> list[str]:
    """Recover empty slots when a backplane can be mapped to a chassis."""
    backplanes = payload.get("bp")
    if not isinstance(backplanes, dict):
        return []

    by_serial: dict[str, str] = {}
    for module in payload.get("module", {}).values():
        if not isinstance(module, dict):
            continue
        serial = normalize_serial(module.get("serial"))
        raw_path = module.get("path")
        if not serial or not raw_path:
            continue
        try:
            address = _normalise_legacy_path(str(raw_path))
        except AddressError:
            continue
        by_serial[serial] = address

    result: list[str] = []
    for bp_serial, slots in backplanes.items():
        if not isinstance(slots, dict):
            continue
        info = slots.get("bp") if isinstance(slots.get("bp"), dict) else {}
        size = _safe_size(info.get("size"))
        chassis = _chassis_for_serial(_normalise_serial_key(bp_serial), by_serial)
        if chassis is None:
            snapshot.warnings.append(
                f"backplane {bp_serial} has no matching module; empty slots skipped"
            )
            continue
        for slot in range(size):
            if slots.get(slot) is None:
                result.append(f"{chassis}/bp/{slot}" if chassis else f"bp/{slot}")
    return result


def _normalise_serial_key(serial: object) -> str:
    normalised = normalize_serial(serial)
    return normalised or ""


def _chassis_for_serial(serial: str, by_serial: dict[str, str]) -> str | None:
    address = by_serial.get(serial)
    if address is None:
        return None
    parts = address.split("/")
    if len(parts) >= 2 and parts[-2] == "bp":
        return "/".join(parts[:-2])
    return address


def _nodes_for(observations: list[RawObservation]) -> list[RawNode]:
    nodes: dict[str, str] = {"": "chassis"}
    for observation in observations:
        parts = observation.address.split("/") if observation.address else []
        for index in range(2, len(parts) + 1, 2):
            prefix = "/".join(parts[:index])
            kind = "slot" if parts[index - 2] == "bp" else "segment"
            nodes.setdefault(prefix, kind)
    return [RawNode(address=address, kind=kind) for address, kind in sorted(nodes.items())]
