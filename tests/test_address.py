from __future__ import annotations

import pytest

from irt.scan.address import (
    AddressError,
    child,
    cnet_address,
    depth,
    is_ancestor,
    normalize,
    parent,
    segments,
    slot_address,
)


def test_normalize_strips_the_system_prefix():
    assert normalize("PlantA/bp/5/cnet/4/bp/0", system_name="PlantA") == "bp/5/cnet/4/bp/0"


def test_normalize_accepts_the_root_and_trailing_slashes():
    assert normalize("") == ""
    assert normalize("/") == ""
    assert normalize("bp/5/") == "bp/5"


def test_normalize_handles_backslashes_and_whitespace():
    assert normalize("  bp\\5 ") == "bp/5"


def test_normalize_rejects_unknown_segments():
    with pytest.raises(AddressError, match="unsupported"):
        normalize("bp/5/foo/1")
    with pytest.raises(AddressError, match="unsupported"):
        normalize("10.0.0.1")


def test_normalize_rejects_out_of_range_indices():
    with pytest.raises(AddressError, match="out of range"):
        normalize("bp/999")


def test_segments_are_typed():
    parsed = segments("bp/5/cnet/4/bp/0")
    assert [(s.kind, s.index) for s in parsed] == [("bp", 5), ("cnet", 4), ("bp", 0)]
    assert str(parsed[0]) == "bp/5"


def test_parent_and_child():
    assert parent("bp/5/cnet/4") == "bp/5"
    assert parent("bp/5") == ""
    assert parent("") is None
    assert child("bp/5", "cnet", 4) == "bp/5/cnet/4"
    assert child("", "bp", 0) == "bp/0"


def test_child_validates_its_arguments():
    with pytest.raises(AddressError):
        child("", "slot", 0)
    with pytest.raises(AddressError):
        child("", "bp", 1000)


def test_convenience_builders():
    assert slot_address("bp/5/cnet/4", 0) == "bp/5/cnet/4/bp/0"
    assert cnet_address("bp/5", 4) == "bp/5/cnet/4"


def test_depth_and_ancestry():
    assert depth("") == 0
    assert depth("bp/5") == 1
    assert depth("bp/5/cnet/4/bp/0") == 3
    assert is_ancestor("", "bp/5")
    assert is_ancestor("bp/5", "bp/5/cnet/4")
    assert not is_ancestor("bp/5", "bp/50")
    assert not is_ancestor("bp/5", "bp/5")


def test_leading_zero_indices_are_canonicalised():
    assert normalize("bp/05") == "bp/5"
