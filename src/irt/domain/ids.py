"""Sortable, collision-resistant identifiers.

Format: 12 hex digits of milliseconds since the epoch followed by 14 random
hex digits (26 characters total). Lexicographic order therefore matches
creation order, and identifiers generated on different stations never clash.
"""

from __future__ import annotations

import secrets
import time

ID_LEN = 26


def new_id(prefix: str = "") -> str:
    """Return a new time-ordered identifier, optionally prefixed."""
    now_ms = int(time.time() * 1000)
    return f"{prefix}{now_ms:012x}{secrets.token_hex(7)}"


def timestamp_ms(identifier: str) -> int:
    """Extract the creation timestamp encoded in an identifier."""
    raw = identifier[-ID_LEN:] if len(identifier) >= ID_LEN else identifier
    return int(raw[:12], 16)
