from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PyQt6")

from PyQt6.QtWidgets import QApplication, QHeaderView

from irt.config import Settings
from irt.db.apply import apply_scan
from irt.db.connect import connect
from irt.db.migrate import migrate
from irt.db.repo import ensure_station, ensure_system
from irt.domain.models import ChassisRecord
from irt.scan.base import RawNode, RawObservation, ScanResult
from irt.ui.main_window import MainWindow
from irt.ui.model import COLUMNS


@pytest.fixture
def window(tmp_path):
    os.environ["IRT_DATA_DIR"] = str(tmp_path / "data")
    settings = Settings.load()
    conn = connect(settings.db_path)
    migrate(conn)
    ensure_station(conn, "sta-a", "Station A", created_at=1, is_local=True)
    ensure_system(conn, "sys-1", created_at=1, entry_point="10.0.0.1")
    result = ScanResult(
        system_id="sys-1",
        started_at=1,
        finished_at=2,
        observations=(
            RawObservation(
                address="",
                kind="present",
                attrs={
                    "vendor": 1,
                    "product_code": 28,
                    "serial": "AA",
                    "major": 2,
                    "minor": 1,
                    "status": "00",
                    "product_name": "1756-EN2T",
                },
            ),
        ),
        nodes=(RawNode(address="", kind="chassis"),),
        chassis=(ChassisRecord(address="", serial="000930e7", size=4),),
        stats={"entry_point": "10.0.0.1"},
    )
    from irt.domain.hlc import HLC

    apply_scan(
        conn,
        result,
        station_id="sta-a",
        system_id="sys-1",
        clock=HLC("sta-a"),
    )
    app = QApplication.instance() or QApplication([])
    main = MainWindow(settings, conn)
    yield main
    main.close()
    conn.close()
    _ = app


def test_window_shows_the_system_and_its_devices(window):
    assert window.windowTitle()
    assert window.tree.topLevelItemCount() == 1
    assert window.model.rowCount() == 2
    chassis = window.tree.topLevelItem(0).child(0)
    assert "4" in chassis.text(1)
    assert "S/N 000930e7" in chassis.text(1)


def test_language_switch_reloads_the_model(window):
    window.lang_combo.setCurrentIndex(window.lang_combo.findData("en"))
    assert window.windowTitle() == "Inventarizer"
    assert window.model.rowCount() == 2


def test_search_filters_rows(window):
    window.search.setText("1756-EN2T")
    assert window.proxy.rowCount() == 1
    window.search.setText("no-such-device")
    assert window.proxy.rowCount() == 0


def test_status_column_reads_the_device_status(window):
    index = COLUMNS.index("status")
    assert window.model.data(window.model.index(0, index)) == "00"


def test_type_column_stays_resizable(window):
    header = window.table.horizontalHeader()
    assert (
        header.sectionResizeMode(COLUMNS.index("kind"))
        == QHeaderView.ResizeMode.Interactive
    )
    assert (
        header.sectionResizeMode(COLUMNS.index("model"))
        == QHeaderView.ResizeMode.Stretch
    )


def test_locations_dialog_shows_a_freshly_created_room(window):
    from irt.db.clock import load_clock
    from irt.db.repo import create_container
    from irt.ui.dialogs import LocationsDialog

    clock = load_clock(window.conn, "sta-a")
    create_container(
        window.conn,
        system_id="sys-1",
        kind="room",
        name="Room X",
        parent_id=None,
        station_id="sta-a",
        hlc=clock.now(),
        created_at=1,
    )

    dialog = LocationsDialog("ru", window.conn, window.settings, "sys-1")
    labels = [
        dialog.tree.topLevelItem(index).text(0)
        for index in range(dialog.tree.topLevelItemCount())
    ]
    dialog.close()

    assert "Room X" in labels


def test_two_tree_views(window):
    assert window.tree_tabs.count() == 2
    system = window.tree_composition.topLevelItem(0)
    assert system is not None
    assert system.childCount() == 1
    chassis = system.child(0)
    assert chassis.childCount() == 0


def test_composition_view_keeps_the_same_system(window):
    window.tree_tabs.setCurrentIndex(1)
    system = window.tree_composition.topLevelItem(0)
    window.tree_composition.setCurrentItem(system)
    system_id = window._system_id
    window.tree_tabs.setCurrentIndex(0)
    assert window._system_id == system_id


def test_history_tab_shows_module_events(window):
    for row in range(window.proxy.rowCount()):
        if window.proxy.data(window.proxy.index(row, 3)) == "Модуль":
            window.table.selectRow(row)
            break
    else:  # pragma: no cover - fixture always has a module
        raise AssertionError("module row not found")
    assert window.history_table.rowCount() >= 1


def _chassis_row(window) -> int:
    for row in range(window.proxy.rowCount()):
        if window.proxy.data(window.proxy.index(row, 3)) == "Шасси":
            return row
    raise AssertionError("chassis row not found")


def test_root_chassis_address_falls_back_to_root(window):
    row = _chassis_row(window)
    assert window.proxy.data(window.proxy.index(row, 0)) == "root"


def test_chassis_name_is_stored_on_the_serial(window):
    from irt.db.clock import load_clock
    from irt.db.repo import append_declared
    from irt.domain.ids import new_id
    from irt.domain.models import DeclaredRecord

    device = window.conn.execute(
        "SELECT device_id FROM device WHERE kind = 'chassis'"
    ).fetchone()
    clock = load_clock(window.conn, "sta-a")
    append_declared(
        window.conn,
        DeclaredRecord(
            dec_id=new_id(),
            entity_type="device",
            entity_id=device["device_id"],
            field="name",
            value="A",
            hlc=clock.now(),
            station_id="sta-a",
            created_at=1,
        ),
    )
    window.refresh()

    row = _chassis_row(window)
    assert window.proxy.data(window.proxy.index(row, 0)) == "A"
