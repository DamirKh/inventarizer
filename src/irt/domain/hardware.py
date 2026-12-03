"""Hardware families whose CIP behaviour differs from a normal chassis."""

from __future__ import annotations

VIRTUAL_BACKPLANE_CODES = frozenset({73, 140})  # 1784-PCIC, 2711P-RN15S
FLEX_ADAPTER_CODES = frozenset({37})  # 1794-ACNR15 family


def is_virtual_backplane(
    product_code: object, product_name: object
) -> bool:
    """True for adapters that emulate a backplane instead of reporting one.

    Such an adapter has no physical slots: a slot that does not answer does
    not exist, unlike a real chassis where silence is a distinct fact.
    """
    name = str(product_name or "")
    return (
        product_code in VIRTUAL_BACKPLANE_CODES
        or "1784-PCIC" in name
        or "2711P-RN15S" in name
    )


def is_flex_adapter(product_code: object, product_name: object) -> bool:
    """True for Flex/PointIO adapters that report a module list, not slots."""
    name = str(product_name or "")
    return (
        product_code in FLEX_ADAPTER_CODES
        or "1794-ACNR" in name
        or "1734-ACNR" in name
    )
