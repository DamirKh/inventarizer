"""Hybrid logical clock.

Stations are often offline and their wall clocks drift. Ordering edits by
``time.time()`` would silently lose changes made on the station whose clock
runs behind. An HLC combines physical time with a logical counter and is
merged on every received batch:

    encode(physical_ms, counter) -> "000001700000000000-000001"

The encoded string is zero padded, so plain ``ORDER BY hlc`` is a correct
total order. Ties between stations are broken by ``station_id`` in SQL.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

PHYSICAL_DIGITS = 15
COUNTER_DIGITS = 6
MAX_COUNTER = 10**COUNTER_DIGITS - 1


class ClockError(ValueError):
    """Raised when an HLC string cannot be parsed."""


def encode(physical_ms: int, counter: int) -> str:
    if physical_ms < 0:
        raise ClockError("physical time must be non-negative")
    if not 0 <= counter <= MAX_COUNTER:
        raise ClockError(f"counter out of range: {counter}")
    return f"{physical_ms:0{PHYSICAL_DIGITS}d}-{counter:0{COUNTER_DIGITS}d}"


def decode(value: str) -> tuple[int, int]:
    try:
        physical, counter = value.split("-", 1)
        return int(physical), int(counter)
    except (AttributeError, ValueError) as exc:
        raise ClockError(f"invalid HLC value: {value!r}") from exc


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


@dataclass(slots=True)
class HLC:
    """A station-local hybrid logical clock."""

    station_id: str
    _physical: int = 0
    _counter: int = 0

    def now(self, physical_ms: int | None = None) -> str:
        """Produce the next HLC value for a local event."""
        phys = _now_ms() if physical_ms is None else physical_ms
        if phys > self._physical:
            self._physical = phys
            self._counter = 0
        else:
            self._counter += 1
            if self._counter > MAX_COUNTER:
                self._physical += 1
                self._counter = 0
        return encode(self._physical, self._counter)

    def observe(self, remote: str, physical_ms: int | None = None) -> str:
        """Merge a remote HLC and return the next local value."""
        remote_physical, remote_counter = decode(remote)
        phys = _now_ms() if physical_ms is None else physical_ms
        highest = max(phys, self._physical, remote_physical)

        if highest == self._physical == remote_physical:
            counter = max(self._counter, remote_counter) + 1
        elif highest == self._physical:
            counter = self._counter + 1
        elif highest == remote_physical:
            counter = remote_counter + 1
        else:
            counter = 0

        if counter > MAX_COUNTER:
            highest += 1
            counter = 0

        self._physical = highest
        self._counter = counter
        return encode(highest, counter)

    @property
    def last(self) -> str | None:
        if self._physical == 0 and self._counter == 0:
            return None
        return encode(self._physical, self._counter)

    @classmethod
    def restore(cls, station_id: str, value: str) -> HLC:
        """Rebuild a clock from its last persisted value."""
        physical, counter = decode(value)
        return cls(station_id=station_id, _physical=physical, _counter=counter)
