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

from irt.domain.models import Kind, ScanStatus

ProgressFn = Callable[[str], None]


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
    device_key: str | None = None


@dataclass(frozen=True, slots=True)
class ScanResult:
    system_id: str
    started_at: int
    finished_at: int
    observations: tuple[RawObservation, ...] = ()
    nodes: tuple[RawNode, ...] = ()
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
