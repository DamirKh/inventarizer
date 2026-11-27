from __future__ import annotations

from irt.db.projections import declared_value, rebuild
from irt.db.repo import (
    append_declared,
    append_device_state,
    append_placement,
    ensure_device,
    ensure_node,
    record_scan,
)
from irt.domain.identity import resolve_identity
from irt.domain.ids import new_id
from irt.domain.models import (
    DeclaredRecord,
    DeviceStateRecord,
    ObservationDraft,
    PlacementRecord,
    ScanRecord,
)


def make_device(db, env, serial="AA"):
    identity = resolve_identity(vendor=1, product_code="1C", serial=serial)
    return ensure_device(
        db, identity, created_at=env.now, first_seen_at=env.now, model="1756-EN2T"
    ), identity


def make_scan(scan_id: str, env, status: str = "ok") -> ScanRecord:
    return ScanRecord(
        scan_id=scan_id,
        station_id=env.station,
        system_id=env.system,
        started_at=env.now,
        finished_at=env.now,
        status=status,
    )


def test_observation_projection_keeps_the_latest_fact(db, env, clock):
    device_id, identity = make_device(db, env)

    record_scan(
        db,
        make_scan("scn-1", env),
        [
            ObservationDraft(
                address="bp/0",
                kind="present",
                device_key=identity.key,
                attrs={"serial": "AA"},
            )
        ],
        clock=clock,
    )
    record_scan(
        db,
        make_scan("scn-2", env),
        [
            ObservationDraft(
                address="bp/0",
                kind="present",
                device_key=identity.key,
                attrs={"serial": "AA", "firmware": "2.1"},
            )
        ],
        clock=clock,
    )
    rebuild(db)

    rows = db.execute("SELECT * FROM proj_observed_current").fetchall()
    assert len(rows) == 1
    assert rows[0]["device_id"] == device_id
    assert '"firmware":"2.1"' in rows[0]["attrs_json"]


def test_device_current_uses_the_greatest_hlc(db, env):
    device_id, _ = make_device(db, env)
    append_device_state(
        db,
        DeviceStateRecord(
            device_id=device_id,
            hlc="000000000000001-000000",
            valid_from=1,
            firmware="1.0",
            source="scan",
        ),
    )
    append_device_state(
        db,
        DeviceStateRecord(
            device_id=device_id,
            hlc="000000000000002-000000",
            valid_from=2,
            firmware="2.0",
            source="scan",
        ),
    )
    rebuild(db)

    row = db.execute(
        "SELECT * FROM proj_device_current WHERE device_id = ?", (device_id,)
    ).fetchone()
    assert row["firmware"] == "2.0"
    assert row["source"] == "scan"


def test_stale_placements_may_share_a_location(db, env):
    first, _ = make_device(db, env, serial="AA")
    second, _ = make_device(db, env, serial="BB")
    ensure_node(db, "nod-slot-0", kind="slot", address="bp/0", system_id=env.system,
                parent_id="nod-root", created_at=env.now)

    append_placement(
        db,
        PlacementRecord(
            device_id=first,
            hlc="000000000000001-000000",
            valid_from=1,
            location_id="nod-slot-0",
            life_status="in_service",
            source="scan",
        ),
    )
    append_placement(
        db,
        PlacementRecord(
            device_id=second,
            hlc="000000000000002-000000",
            valid_from=2,
            location_id="nod-slot-0",
            life_status="in_service",
            source="scan",
        ),
    )

    rebuild(db)

    rows = db.execute(
        "SELECT device_id, location_id FROM proj_placement_current "
        "WHERE location_id = 'nod-slot-0'"
    ).fetchall()
    assert len(rows) == 2


def test_a_device_moving_to_the_warehouse_frees_its_slot(db, env):
    device_id, _ = make_device(db, env)
    ensure_node(db, "nod-slot-0", kind="slot", address="bp/0", system_id=env.system,
                parent_id="nod-root", created_at=env.now)
    ensure_node(db, "nod-wh", kind="warehouse", address="warehouse-1", created_at=env.now)

    append_placement(
        db,
        PlacementRecord(
            device_id=device_id,
            hlc="000000000000001-000000",
            valid_from=1,
            location_id="nod-slot-0",
            life_status="in_service",
            source="scan",
        ),
    )
    append_placement(
        db,
        PlacementRecord(
            device_id=device_id,
            hlc="000000000000002-000000",
            valid_from=2,
            location_id="nod-wh",
            life_status="spare",
            source="manual",
        ),
    )
    rebuild(db)

    row = db.execute(
        "SELECT * FROM proj_placement_current WHERE device_id = ?", (device_id,)
    ).fetchone()
    assert row["location_id"] == "nod-wh"
    assert row["life_status"] == "spare"


def test_declared_values_are_resolved_by_hlc_then_station(db, env):
    append_declared(
        db,
        DeclaredRecord(
            dec_id=new_id(),
            entity_type="node",
            entity_id="nod-root",
            field="name",
            value="Old name",
            hlc="000000000000001-000000",
            station_id=env.station,
            created_at=env.now,
        ),
    )
    append_declared(
        db,
        DeclaredRecord(
            dec_id=new_id(),
            entity_type="node",
            entity_id="nod-root",
            field="name",
            value="New name",
            hlc="000000000000002-000000",
            station_id=env.station,
            created_at=env.now,
        ),
    )
    append_declared(
        db,
        DeclaredRecord(
            dec_id=new_id(),
            entity_type="node",
            entity_id="nod-root",
            field="name",
            value="Tie from station B",
            hlc="000000000000002-000000",
            station_id=env.other_station,
            created_at=env.now,
        ),
    )
    rebuild(db)

    assert declared_value(db, "node", "nod-root", "name") == "Tie from station B"


def test_rebuild_is_idempotent(db, env, clock):
    device_id, identity = make_device(db, env)
    record_scan(
        db,
        make_scan("scn-1", env),
        [ObservationDraft(address="bp/0", kind="present", device_key=identity.key)],
        clock=clock,
    )
    append_device_state(
        db,
        DeviceStateRecord(device_id=device_id, hlc="000000000000001-000000", valid_from=1,
                          firmware="1.0", source="scan"),
    )

    rebuild(db)
    snapshot = [tuple(row) for row in db.execute(
        "SELECT * FROM proj_observed_current ORDER BY address")]
    rebuild(db)
    assert snapshot == [tuple(row) for row in db.execute(
        "SELECT * FROM proj_observed_current ORDER BY address")]


def test_ensure_device_reuses_a_known_identity(db, env):
    first, identity = make_device(db, env, serial="AA")
    second = ensure_device(db, identity, created_at=env.now + 1, first_seen_at=env.now + 1)
    assert first == second
    assert db.execute("SELECT COUNT(*) FROM device").fetchone()[0] == 1
