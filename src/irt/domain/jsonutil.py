"""Stable JSON serialisation and hashing.

Observation attributes are compared between scans by hash. Python's ``json``
preserves insertion order, so two logically equal payloads could produce
different strings; ``canonical_json`` removes that ambiguity.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def json_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def load_json(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return default


def merge_attrs(*sources: Mapping[str, Any] | None) -> dict[str, Any]:
    """Merge attribute mappings left to right, skipping ``None`` values."""
    result: dict[str, Any] = {}
    for source in sources:
        if not source:
            continue
        for key, value in source.items():
            if value is not None:
                result[key] = value
    return result
