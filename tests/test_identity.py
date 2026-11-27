from __future__ import annotations

import pytest

from irt.domain.identity import (
    IdentityError,
    normalize_code,
    normalize_serial,
    positional_key,
    real_key,
    resolve_identity,
    virtual_backplane_key,
)


def test_real_identity_normalises_its_parts():
    key = real_key(1, " 0x1C ", " 00e0f4a1 ")
    assert key == "v:1:1C:00E0F4A1"


def test_real_identity_requires_all_parts():
    with pytest.raises(IdentityError, match="serial"):
        real_key(1, "1C", None)
    with pytest.raises(IdentityError, match="vendor"):
        real_key(None, "1C", "AA")


def test_serial_number_is_used_verbatim_after_normalisation():
    assert normalize_serial("  ab cd ") == "AB CD"
    assert normalize_serial("   ") is None


def test_product_code_strips_hex_prefix_and_uppercases():
    assert normalize_code("0x1c") == "1C"
    assert normalize_code(" 1c ") == "1C"
    assert normalize_code("") is None


def test_integer_product_code_is_formatted_as_hex():
    assert normalize_code(0x1C) == "1C"
    assert real_key(1, 0x1C, "AA") == "v:1:1C:AA"


def test_positional_identity_requires_parent_and_slot():
    assert positional_key("v:1:1C:AA", 3, "1C") == "p:v:1:1C:AA:3:1C"
    with pytest.raises(IdentityError, match="parent"):
        positional_key("", 3, "1C")
    with pytest.raises(IdentityError, match="slot"):
        positional_key("v:1:1C:AA", None, "1C")


def test_positional_identity_survives_a_missing_product_code():
    assert positional_key("v:1:1C:AA", 0, None) == "p:v:1:1C:AA:0:-"


def test_virtual_backplane_identity_is_derived_from_the_adapter():
    assert virtual_backplane_key("v:1:1C:AA") == "p:v:1:1C:AA:bp:-"


def test_resolve_identity_prefers_a_real_serial():
    identity = resolve_identity(
        vendor=1, product_code="1C", serial="00e0f4a1", parent_key="x", slot=0
    )
    assert identity.key == "v:1:1C:00E0F4A1"
    assert identity.is_synthetic is False
    assert identity.is_positional is False


def test_resolve_identity_falls_back_to_position():
    identity = resolve_identity(
        vendor=1, product_code="1C", serial=None, parent_key="v:1:1C:AA", slot=4
    )
    assert identity.key == "p:v:1:1C:AA:4:1C"
    assert identity.is_synthetic is True
    assert identity.is_positional is True


def test_synthetic_serial_is_never_used_as_a_real_identity():
    identity = resolve_identity(
        vendor=1,
        product_code="1C",
        serial="FFFFFFFF",
        parent_key="v:1:1C:AA",
        slot="bp",
        is_synthetic=True,
    )
    assert identity.key == "p:v:1:1C:AA:bp:1C"
    assert identity.serial is None


def test_inverted_serial_detects_an_emulated_backplane():
    from irt.domain.identity import is_inverted_serial

    assert is_inverted_serial("fef21fce", "010de031")
    assert is_inverted_serial("010DE031", "FEF21FCE")
    assert not is_inverted_serial("010de031", "010de031")
    assert not is_inverted_serial("", "010de031")
    assert not is_inverted_serial("zzz", "010de031")
