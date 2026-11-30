"""Scanner interface.

Concrete transports (``irt.scan.cip`` for pycomm3, future SNMP/Modbus) return
a transport-neutral :class:`ScanResult`. Nothing below the UI imports Qt, and
nothing here imports pycomm3 at module level: the core stays testable without
industrial dependencies installed.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from irt.domain.models import ChassisRecord, Kind, ScanStatus

ProgressFn = Callable[[str], None]

#: A CIP route: ordered (port, link address) hops from the entry point.
Route = tuple[tuple[int, int], ...]

BACKPLANE_PORT = 1
CNET_PORT = 2


def route_text(route: Route) -> str:
    """Encode a route for pycomm3 (``1/2/2/13/1/0``)."""
    return "/".join(str(value) for hop in route for value in hop)


def child_route(route: Route, port: int, link: int) -> Route:
    return (*route, (port, link))


@dataclass(frozen=True, slots=True)
class ModuleInfo:
    """Identity object of one CIP module, normalised for the domain layer."""

    vendor: int
    product_type: int
    product_code: int
    major: int
    minor: int
    status: str
    serial: str
    product_name: str

    @property
    def firmware(self) -> str:
        return f"{self.major}.{self.minor}"


@dataclass(frozen=True, slots=True)
class BackplaneInfo:
    """What a chassis reports about itself."""

    size: int | None
    serial: str
    entry_module_slot: int | None = None
    major_rev: int | None = None
    minor_rev: int | None = None
    status: str | None = None


@dataclass(frozen=True, slots=True)
class RawNode:
    """A discovered topology node (chassis, slot, segment)."""

    address: str
    kind: str
    attrs: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RawObservation:
    """A fact about one address: a device, an empty slot, or silence."""

    address: str
    kind: Kind
    attrs: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ScanResult:
    system_id: str
    started_at: int
    finished_at: int
    observations: tuple[RawObservation, ...] = ()
    nodes: tuple[RawNode, ...] = ()
    chassis: tuple[ChassisRecord, ...] = ()
    status: ScanStatus = "ok"
    stats: Mapping[str, Any] = field(default_factory=dict)


class CancelToken:
    """Cooperative cancellation shared between the UI and a scan worker."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()


class ChassisTransport(Protocol):
    """Low-level CIP operations needed to walk a tree from one entry point."""

    def identity(self, route: Route) -> ModuleInfo | None: ...

    def backplane(self, route: Route) -> BackplaneInfo | None: ...

    def cn_node(self, route: Route) -> int | None: ...

    def flex_modules(self, route: Route) -> tuple[int, ...] | None: ...

    def module_name(self, route: Route) -> str | None: ...

    def program_name(self, route: Route) -> str | None: ...

    def close(self) -> None: ...


class Scanner(Protocol):
    """Anything that can turn a network target into observations."""

    def scan(
        self,
        target: str,
        *,
        system_id: str,
        cancel: CancelToken | None = None,
        progress: ProgressFn | None = None,
    ) -> ScanResult: ...
