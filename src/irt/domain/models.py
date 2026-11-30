"""Domain records shared by the scanner, the database layer and the UI.

They are plain immutable dataclasses with no dependency on Qt or pycomm3, so
the core can be tested and reused from a CLI.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

Kind = Literal["present", "no_response", "empty"]
ScanStatus = Literal["ok", "partial", "failed", "legacy"]
LifeStatus = Literal["in_service", "spare", "repair", "decommissioned"]
Source = Literal["scan", "manual", "l5x", "legacy"]
EntityType = Literal["device", "node", "system", "placement"]

KINDS: tuple[Kind, ...] = ("present", "no_response", "empty")
LIFE_STATUSES: tuple[LifeStatus, ...] = ("in_service", "spare", "repair", "decommissioned")


@dataclass(frozen=True, slots=True)
class ScanRecord:
    scan_id: str
    station_id: str
    system_id: str
    started_at: int
    finished_at: int
    status: ScanStatus = "ok"
    scanner_version: str | None = None
    entry_point: str | None = None
    stats: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ObservationDraft:
    """What the scanner saw at one address, before it is persisted."""

    address: str
    kind: Kind
    attrs: Mapping[str, Any] = field(default_factory=dict)
    device_key: str | None = None
    node_id: str | None = None
    slot_key: str | None = None


@dataclass(frozen=True, slots=True)
class ObservationRecord(ObservationDraft):
    obs_id: str = ""
    scan_id: str = ""
    station_id: str = ""
    system_id: str = ""
    observed_at: int = 0
    hlc: str = ""
    slot_key: str | None = None
    attrs_json: str = ""
    attrs_hash: str = ""


@dataclass(frozen=True, slots=True)
class DeviceStateRecord:
    device_id: str
    hlc: str
    valid_from: int
    source: Source
    model: str | None = None
    firmware: str | None = None
    hw_rev: str | None = None
    status: str | None = None
    size: int | None = None
    module_name: str | None = None
    program_name: str | None = None
    cn_node: int | None = None
    author: str | None = None
    scan_id: str | None = None


@dataclass(frozen=True, slots=True)
class PlacementRecord:
    device_id: str
    hlc: str
    valid_from: int
    location_id: str | None
    life_status: LifeStatus
    source: Source
    author: str | None = None
    scan_id: str | None = None
    slot_key: str | None = None


@dataclass(frozen=True, slots=True)
class DeclaredRecord:
    dec_id: str
    entity_type: EntityType
    entity_id: str
    field: str
    value: Any
    hlc: str
    station_id: str
    created_at: int
    author: str | None = None


@dataclass(frozen=True, slots=True)
class ChassisRecord:
    """Facts reported by a chassis backplane object."""

    address: str
    serial: str | None = None
    size: int | None = None
    major_rev: int | None = None
    minor_rev: int | None = None
    status: str | None = None
    is_synthetic: bool = False


@dataclass(frozen=True, slots=True)
class NodeAddress:
    """A parsed CIP path segment, for example ``bp/5``."""

    kind: str
    index: int

    def __str__(self) -> str:
        return f"{self.kind}/{self.index}"
