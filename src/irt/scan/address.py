"""Canonical addresses inside a scanned system.

CIP paths look like ``11.120.66.1/bp/5/cnet/4/bp/0``: an entry point, a
backplane slot, a ControlNet node and another backplane slot. Inventarizer
stores only the part *after* the entry point, so renaming or re-addressing a
system never changes node identity::

    ""                  system root
    "bp/5"              slot 5 of the local chassis
    "bp/5/cnet/4"       ControlNet node 4 behind that adapter
    "bp/5/cnet/4/bp/0"  slot 0 of the remote chassis

Only ``bp/<n>`` and ``cnet/<n>`` segments exist. This is deliberately
stricter than CIP: unknown segments are a bug, not something to guess about.
"""

from __future__ import annotations

from irt.domain.models import NodeAddress

MAX_INDEX = 254
SEGMENT_KINDS = ("bp", "cnet")


class AddressError(ValueError):
    """Raised for malformed or unsupported CIP paths."""


def _tokens(address: str, system_name: str | None) -> list[str]:
    text = (address or "").strip().replace("\\", "/")
    tokens = [token.strip() for token in text.split("/")]
    tokens = [token for token in tokens if token and token != "."]
    if system_name and tokens and tokens[0] == system_name:
        tokens = tokens[1:]
    return tokens


def normalize(address: str, system_name: str | None = None) -> str:
    """Return the canonical form of a path, or raise :class:`AddressError`."""
    tokens = _tokens(address, system_name)
    if len(tokens) % 2 != 0:
        raise AddressError(f"unsupported path (incomplete segment) in {address!r}")

    canonical: list[str] = []
    for kind, index_text in zip(tokens[0::2], tokens[1::2], strict=True):
        kind = kind.lower()
        if kind not in SEGMENT_KINDS:
            raise AddressError(f"unsupported path segment: {kind!r} in {address!r}")
        if not index_text.isdigit():
            raise AddressError(f"segment index is not a number: {index_text!r}")
        index = int(index_text)
        if index > MAX_INDEX:
            raise AddressError(f"segment index out of range: {index_text!r}")
        canonical.append(f"{kind}/{index}")
    return "/".join(canonical)


def _pairs(canonical: str) -> tuple[tuple[str, str], ...]:
    parts = canonical.split("/") if canonical else []
    return tuple(zip(parts[0::2], parts[1::2], strict=True))


def segments(address: str, system_name: str | None = None) -> tuple[NodeAddress, ...]:
    canonical = normalize(address, system_name)
    return tuple(
        NodeAddress(kind=kind, index=int(index_text)) for kind, index_text in _pairs(canonical)
    )


def parent(address: str, system_name: str | None = None) -> str | None:
    """Return the parent path, or ``None`` for the system root."""
    canonical = normalize(address, system_name)
    if not canonical:
        return None
    parts = canonical.split("/")
    return "/".join(parts[:-2])


def child(address: str, kind: str, index: int) -> str:
    """Append a segment to a path."""
    if kind not in SEGMENT_KINDS:
        raise AddressError(f"unknown segment kind: {kind!r}")
    if not 0 <= index <= MAX_INDEX:
        raise AddressError(f"segment index out of range: {index}")
    base = normalize(address)
    return f"{base}/{kind}/{index}" if base else f"{kind}/{index}"


def slot_address(chassis: str, slot: int) -> str:
    return child(chassis, "bp", slot)


def cnet_address(chassis: str, node: int) -> str:
    return child(chassis, "cnet", node)


def depth(address: str) -> int:
    return len(segments(address))


def is_ancestor(ancestor: str, descendant: str) -> bool:
    a = normalize(ancestor)
    d = normalize(descendant)
    if a == d:
        return False
    return a == "" or d.startswith(a + "/")
