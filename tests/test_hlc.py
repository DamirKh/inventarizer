from __future__ import annotations

import pytest

from irt.domain.hlc import HLC, ClockError, decode, encode


def test_encode_decode_roundtrip():
    value = encode(1_700_000_000_123, 7)
    assert value == "001700000000123-000007"
    assert decode(value) == (1_700_000_000_123, 7)


def test_encoded_values_sort_lexicographically():
    values = [
        encode(1_700_000_000_000, 0),
        encode(1_700_000_000_001, 0),
        encode(1_700_000_000_001, 1),
    ]
    assert values == sorted(values)


def test_counter_increments_within_the_same_millisecond():
    clock = HLC("sta-a")
    first = clock.now(1_700_000_000_000)
    second = clock.now(1_700_000_000_000)
    assert first == "001700000000000-000000"
    assert second == "001700000000000-000001"
    assert first < second


def test_time_going_backwards_keeps_the_clock_monotonic():
    clock = HLC("sta-a")
    first = clock.now(1_700_000_000_000)
    second = clock.now(1_699_999_999_000)
    assert first < second


def test_observe_remote_clock_ahead_of_local():
    clock = HLC("sta-b")
    remote = encode(1_800_000_000_000, 3)
    merged = clock.observe(remote, physical_ms=1_700_000_000_000)
    assert decode(merged) == (1_800_000_000_000, 4)
    assert merged > remote


def test_observe_same_physical_time_increments_the_counter():
    clock = HLC("sta-b")
    local = clock.now(1_700_000_000_000)
    merged = clock.observe(local, physical_ms=1_700_000_000_000)
    assert decode(merged) == (1_700_000_000_000, 1)


def test_invalid_values_are_rejected():
    with pytest.raises(ClockError):
        decode("not-a-clock")
    with pytest.raises(ClockError):
        encode(-1, 0)
    with pytest.raises(ClockError):
        encode(0, 10**7)
