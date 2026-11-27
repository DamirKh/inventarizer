"""Device identity rules.

A device is identified by ``vendor + product_code + serial``. ``product_code``
is used instead of a catalog string because CIP always exposes it, while a
catalog number is known only when an L5X project has been imported. The
catalog is stored in ``device.model`` for display and never participates in
identity.

Modules that report no serial number (Flex I/O, virtual backplanes) fall back
to a positional identity: the chassis they live in plus their slot and code.
Moving such a module to another slot creates a new identity -- an accepted
trade-off, documented in docs/architecture.md.
"""

from __future__ import annotations

from dataclasses import dataclass


class IdentityError(ValueError):
    """Raised when an identity cannot be constructed from the given facts."""


def normalize_serial(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip().upper()
    return text or None


def normalize_code(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, int):
        return f"{value:X}"
    text = str(value).strip().upper()
    if text.startswith("0X"):
        text = text[2:]
    return text or None


def normalize_vendor(value: object) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    try:
        return int(text, 0)
    except ValueError as exc:
        raise IdentityError(f"invalid vendor id: {value!r}") from exc


@dataclass(frozen=True, slots=True)
class DeviceIdentity:
    key: str
    vendor: int | None
    product_code: str | None
    serial: str | None
    is_synthetic: bool

    @property
    def is_positional(self) -> bool:
        return self.key.startswith("p:")


def real_key(vendor: object, product_code: object, serial: object) -> str:
    """Identity of a device that reports a real serial number."""
    vendor_id = normalize_vendor(vendor)
    code = normalize_code(product_code)
    serial_no = normalize_serial(serial)
    missing = [
        name
        for name, value in (("vendor", vendor_id), ("product_code", code), ("serial", serial_no))
        if value is None
    ]
    if missing:
        raise IdentityError(f"missing fields for a real identity: {', '.join(missing)}")
    return f"v:{vendor_id}:{code}:{serial_no}"


def positional_key(parent_key: str, slot: object, product_code: object) -> str:
    """Identity of a device without a serial number: chassis + slot + code."""
    if not parent_key:
        raise IdentityError("a positional identity requires a parent device key")
    if slot is None or slot == "":
        raise IdentityError("a positional identity requires a slot")
    code = normalize_code(product_code) or "-"
    return f"p:{parent_key}:{slot}:{code}"


def chassis_key(serial: object) -> str:
    """Identity of a chassis with a real backplane serial number."""
    serial_no = normalize_serial(serial)
    if serial_no is None:
        raise IdentityError("a chassis identity requires a serial number")
    return f"c:{serial_no}"


def virtual_backplane_key(adapter_key: str) -> str:
    """Identity of the synthetic backplane of an adapter that cannot report one."""
    if not adapter_key:
        raise IdentityError("a virtual backplane requires its adapter key")
    return f"p:{adapter_key}:bp:-"


def is_inverted_serial(serial: object, other: object) -> bool:
    """True when two hex serials are bitwise complements (32-bit).

    Some adapters emulate a backplane and report the adapter serial inverted;
    such a chassis has no physical presence.
    """
    left = normalize_serial(serial)
    right = normalize_serial(other)
    if not left or not right:
        return False
    try:
        return (int(left, 16) ^ int(right, 16)) == 0xFFFFFFFF
    except ValueError:
        return False


def resolve_chassis_identity(
    *, serial: object = None, adapter_key: str | None = None, is_synthetic: bool = False
) -> DeviceIdentity:
    """Chassis identities live in their own namespace because a backplane is
    not a module: it has a serial and a size, but no vendor or product code."""
    serial_no = normalize_serial(serial)
    if serial_no is not None:
        return DeviceIdentity(
            key=chassis_key(serial_no),
            vendor=None,
            product_code=None,
            serial=serial_no,
            is_synthetic=is_synthetic,
        )
    key = virtual_backplane_key(adapter_key or "")
    return DeviceIdentity(
        key=key,
        vendor=None,
        product_code=None,
        serial=None,
        is_synthetic=True,
    )


def resolve_identity(
    *,
    vendor: object = None,
    product_code: object = None,
    serial: object = None,
    parent_key: str | None = None,
    slot: object = None,
    is_synthetic: bool = False,
) -> DeviceIdentity:
    """Build a device identity from observation attributes.

    ``is_synthetic`` marks devices whose serial number was derived rather than
    reported (for example an inverted adapter serial), and forces the
    positional form.
    """
    vendor_id = normalize_vendor(vendor)
    code = normalize_code(product_code)
    serial_no = normalize_serial(serial)

    if serial_no is not None and not is_synthetic:
        return DeviceIdentity(
            key=real_key(vendor_id, code, serial_no),
            vendor=vendor_id,
            product_code=code,
            serial=serial_no,
            is_synthetic=False,
        )

    key = positional_key(parent_key or "", slot, code)
    return DeviceIdentity(
        key=key,
        vendor=vendor_id,
        product_code=code,
        serial=None,
        is_synthetic=True,
    )
