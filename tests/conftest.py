from __future__ import annotations

from types import SimpleNamespace

import pytest

from irt.db.connect import connect
from irt.db.migrate import migrate
from irt.db.repo import ensure_node, ensure_station, ensure_system
from irt.domain.hlc import HLC

NOW = 1_700_000_000_000


@pytest.fixture
def db(tmp_path):
    conn = connect(tmp_path / "test.db")
    migrate(conn)
    yield conn
    conn.close()


@pytest.fixture
def clock():
    return HLC("sta-a")


@pytest.fixture
def env(db):
    """A station, a system and its root node."""
    ensure_station(db, "sta-a", "Station A", created_at=NOW, is_local=True)
    ensure_station(db, "sta-b", "Station B", created_at=NOW)
    ensure_system(db, "sys-1", created_at=NOW, entry_point="10.0.0.1")
    ensure_node(db, "nod-root", kind="system", address="", system_id="sys-1", created_at=NOW)
    return SimpleNamespace(now=NOW, station="sta-a", other_station="sta-b", system="sys-1")
