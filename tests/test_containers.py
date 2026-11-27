from __future__ import annotations

from irt.db.clock import load_clock
from irt.db.connect import connect
from irt.db.migrate import migrate
from irt.db.queries import container_bindings, container_path, containers
from irt.db.repo import bind_node, create_container, ensure_node, ensure_station, ensure_system


def test_rack_and_panel_are_created_with_names_and_paths(db, env, clock):
    rack = create_container(
        db,
        system_id=env.system,
        kind="rack",
        name="Rack A",
        parent_id=None,
        station_id=env.station,
        hlc=clock.now(),
        created_at=env.now,
    )
    panel = create_container(
        db,
        system_id=env.system,
        kind="panel",
        name="Panel 1",
        parent_id=rack,
        station_id=env.station,
        hlc=clock.now(),
        created_at=env.now,
    )
    from irt.db.projections import rebuild

    rebuild(db)

    assert {item["kind"] for item in containers(db, env.system)} == {"rack", "panel"}
    assert container_path(db, panel) == "Rack A / Panel 1"


def test_binding_moves_a_chassis_between_containers(db, env, clock):
    rack = create_container(
        db, system_id=env.system, kind="rack", name="Rack A", parent_id=None,
        station_id=env.station, hlc=clock.now(), created_at=env.now,
    )
    bind_node(
        db,
        node_id="nod-root",
        container_id=rack,
        station_id=env.station,
        hlc=clock.now(),
        created_at=env.now,
    )
    assert container_bindings(db, env.system) == {"nod-root": rack}

    bind_node(
        db,
        node_id="nod-root",
        container_id=None,
        station_id=env.station,
        hlc=clock.now(),
        created_at=env.now,
    )
    assert container_bindings(db, env.system) == {"nod-root": None}


def test_migration_v10_allows_rack_and_panel_nodes(tmp_path):
    conn = connect(tmp_path / "v10.db")
    migrate(conn, target=10)
    ensure_station(conn, "sta", "Station", created_at=0)
    ensure_system(conn, "sys", created_at=0)
    ensure_node(conn, "r1", kind="rack", address="rack:1", system_id="sys", created_at=0)
    ensure_node(
        conn, "p1", kind="panel", address="panel:1", system_id="sys",
        parent_id="r1", created_at=0,
    )
    count = conn.execute(
        "SELECT COUNT(*) FROM node WHERE kind IN ('rack','panel')"
    ).fetchone()[0]
    assert count == 2
    conn.close()


def test_clock_is_not_required_for_container_queries(db, env):
    assert load_clock(db, env.station) is not None
