from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PyQt6")

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QHeaderView

from irt.config import Settings
from irt.db.apply import apply_scan
from irt.db.connect import connect
from irt.db.migrate import migrate
from irt.db.repo import ensure_station, ensure_system
from irt.domain.models import ChassisRecord
from irt.scan.base import RawNode, RawObservation, ScanResult
from irt.ui.filters import EMPTY_FILTER, NOT_EMPTY_FILTER
from irt.ui.main_window import MainWindow
from irt.ui.model import COLUMNS


@pytest.fixture
def window(tmp_path):
    os.environ["IRT_DATA_DIR"] = str(tmp_path / "data")
    settings = Settings.load()
    conn = connect(settings.db_path)
    migrate(conn)
    ensure_station(conn, "sta-a", "Station A", created_at=1, is_local=True)
    ensure_station(
        conn, settings.station_id, settings.station_name, created_at=1, is_local=True
    )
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


def _row_index(window, kind: str) -> int:
    for index in range(window.model.rowCount()):
        row = window.model.row_at(index)
        if row is not None and row["kind"] == kind:
            return index
    raise AssertionError(f"no {kind} row")


def test_chassis_name_has_its_own_column(window):
    chassis_index = _row_index(window, "chassis")
    chassis = window.model.row_at(chassis_index)
    window._set_declared("node", chassis["node_id"], "name", "RCH2_P0024")

    chassis_index = _row_index(window, "chassis")
    model = window.model
    assert model.data(model.index(chassis_index, COLUMNS.index("address"))) == "root"
    assert (
        model.data(model.index(chassis_index, COLUMNS.index("name"))) == "RCH2_P0024"
    )
    width = window.table.horizontalHeader().sectionSize(COLUMNS.index("name"))
    assert width >= window.table.fontMetrics().horizontalAdvance("RCH2_P0024") + 16


def test_chassis_name_is_not_matched_by_the_address_filter(window):
    chassis_index = _row_index(window, "chassis")
    chassis = window.model.row_at(chassis_index)
    window._set_declared("node", chassis["node_id"], "name", "RCH2_P0024")

    _set_filter(window, "address", "RCH2_P0024")
    assert window.proxy.rowCount() == 0

    _set_filter(window, "address", "")
    _set_filter(window, "name", "RCH2_P0024")
    assert window.proxy.rowCount() == 1
    assert window.proxy.data(window.proxy.index(0, COLUMNS.index("name"))) == "RCH2_P0024"


def test_physical_order_does_not_attach_virtual_modules_to_a_real_chassis(window):
    rows = window._annotate_chassis(
        [
            {
                "system": "S",
                "system_id": "s1",
                "address": "",
                "kind": "chassis",
                "name": "A",
            },
            {
                "system": "S",
                "system_id": "s1",
                "address": "bp/2",
                "kind": "module",
                "slot": 2,
                "model": "CN2R",
            },
            {
                "system": "S",
                "system_id": "s1",
                "address": "bp/2/cnet/25",
                "kind": "module",
                "model": "PCIC",
            },
            {
                "system": "S",
                "system_id": "s1",
                "address": "bp/2/cnet/25/bp/0",
                "kind": "module",
                "slot": 0,
                "model": "M",
            },
        ]
    )

    by_address = {row["address"]: row for row in rows}
    assert by_address["bp/2"]["chassis"] == "A"
    assert by_address["bp/2/cnet/25/bp/0"]["chassis"] == "bp/2/cnet/25/bp"
    assert by_address["bp/2/cnet/25"]["chassis"] == ""


def test_physical_order_action_toggles_without_explicit_argument(window):
    window.action_by_chassis.setChecked(True)
    window.toggle_physical_order()

    assert window.physical_order
    assert not window.table.isSortingEnabled()

    window.action_by_chassis.setChecked(False)
    window.toggle_physical_order()

    assert not window.physical_order
    assert window.table.isSortingEnabled()


def test_slot_column_shows_the_number_and_filters_rows(window):
    window.model.set_rows(
        [
            {"address": "bp/2", "kind": "module", "slot": 2},
            {"address": "bp/10", "kind": "module", "slot": 10},
            {"address": "bp/0", "kind": "module", "slot": 0},
            {"address": "bp/2/cnet/12", "kind": "chassis", "slot": None},
        ]
    )
    column = COLUMNS.index("slot")
    assert window.model.headerData(column, Qt.Orientation.Horizontal) == "Слот"
    assert window.model.data(window.model.index(0, column)) == 2
    assert window.model.data(window.model.index(2, column)) == 0
    assert window.model.data(window.model.index(3, column)) == ""

    _set_filter(window, "slot", "10")
    assert window.proxy.rowCount() == 1

    _set_filter(window, "slot", "0")
    assert window.proxy.rowCount() == 1
    assert (
        window.proxy.data(window.proxy.index(0, COLUMNS.index("address"))) == "bp/0"
    )


def test_empty_and_not_empty_filters(window):
    window.model.set_rows(
        [
            {"address": "bp/1", "kind": "module", "slot": 1, "model": "A"},
            {"address": "bp/2", "kind": "module", "slot": None, "model": ""},
        ]
    )

    _set_filter(window, "slot", EMPTY_FILTER)
    assert window.proxy.rowCount() == 1
    assert window.proxy.data(window.proxy.index(0, COLUMNS.index("address"))) == "bp/2"

    _set_filter(window, "slot", NOT_EMPTY_FILTER)
    assert window.proxy.rowCount() == 1
    assert window.proxy.data(window.proxy.index(0, COLUMNS.index("address"))) == "bp/1"

    _set_filter(window, "slot", "")
    assert window.proxy.rowCount() == 2


def test_context_menu_filters_by_the_cell_value(window, monkeypatch):
    from PyQt6.QtWidgets import QMenu

    window.resize(1000, 700)
    window.show()
    window.model.set_rows(
        [
            {"address": "bp/1", "kind": "module", "system": "Plant A"},
            {"address": "bp/2", "kind": "module", "system": "Plant B"},
        ]
    )
    column = COLUMNS.index("system")
    index = window.proxy.index(0, column)
    position = window.table.visualRect(index).center()

    def trigger_filter(menu, *_args):
        for action in menu.actions():
            if action.text() == "Фильтр по значению":
                action.trigger()
                return

    monkeypatch.setattr(QMenu, "exec", trigger_filter)
    window._table_context_menu(position)

    assert window.filter_bar.filters()["system"] == ["Plant A"]
    assert window.proxy.rowCount() == 1


def test_physical_order_groups_chassis_then_slots(window):
    rows = window._annotate_chassis(
        [
            {
                "system": "S",
                "system_id": "s1",
                "address": "bp/2",
                "kind": "module",
                "slot": 2,
                "model": "M2",
            },
            {
                "system": "S",
                "system_id": "s1",
                "address": "",
                "kind": "chassis",
                "name": "B",
            },
            {
                "system": "S",
                "system_id": "s1",
                "address": "bp/2/cnet/3/bp/1",
                "kind": "module",
                "slot": 1,
                "model": "M3",
            },
            {
                "system": "S",
                "system_id": "s1",
                "address": "bp/2/cnet/3",
                "kind": "chassis",
                "name": "A",
            },
            {
                "system": "S",
                "system_id": "s1",
                "address": "bp/1",
                "kind": "module",
                "slot": 1,
                "model": "M1",
            },
        ]
    )
    rows.sort(key=window._physical_sort_key)

    assert [row["address"] for row in rows] == [
        "bp/2/cnet/3",
        "bp/2/cnet/3/bp/1",
        "",
        "bp/1",
        "bp/2",
    ]
    assert rows[1]["chassis"] == "A"
    assert rows[2]["chassis"] == ""
    assert rows[3]["chassis"] == "B"

    window.model.set_rows(rows)
    column = COLUMNS.index("chassis")
    assert window.model.data(window.model.index(1, column)) == "A"
    assert window.model.data(window.model.index(3, column)) == "B"


def test_language_selector_is_right_aligned_in_the_toolbar(window):
    window.resize(1000, 700)
    window.show()
    QApplication.processEvents()

    combo = window.lang_combo
    toolbar = window.toolbar
    right_gap = toolbar.width() - (combo.x() + combo.width())

    assert combo.x() > 0
    assert 0 <= right_gap <= 4


def test_search_filters_rows(window):
    window.filter_bar.edits[COLUMNS.index("model")].setText("1756-EN2T")
    assert window.proxy.rowCount() == 1
    window.filter_bar.edits[COLUMNS.index("model")].setText("no-such-device")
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
        if window.proxy.data(window.proxy.index(row, COLUMNS.index("kind"))) == "Модуль":
            window.table.selectRow(row)
            break
    else:  # pragma: no cover - fixture always has a module
        raise AssertionError("module row not found")
    assert window.history_table.rowCount() >= 1


def _chassis_row(window) -> int:
    for row in range(window.proxy.rowCount()):
        if window.proxy.data(window.proxy.index(row, COLUMNS.index("kind"))) == "Шасси":
            return row
    raise AssertionError("chassis row not found")


def test_root_chassis_address_falls_back_to_root(window):
    row = _chassis_row(window)
    assert window.proxy.data(window.proxy.index(row, COLUMNS.index("address"))) == "root"


def test_chassis_name_is_stored_on_the_logical_node(window):
    from irt.db.clock import load_clock
    from irt.db.repo import append_declared
    from irt.domain.ids import new_id
    from irt.domain.models import DeclaredRecord

    node = window.conn.execute(
        "SELECT node_id FROM node WHERE kind = 'chassis' AND address = ''"
    ).fetchone()
    device = window.conn.execute(
        "SELECT device_id FROM device WHERE kind = 'chassis'"
    ).fetchone()
    clock = load_clock(window.conn, "sta-a")
    for entity_type, entity_id, value in (
        ("node", node["node_id"], "A"),
        ("device", device["device_id"], "OLD_DEVICE_NAME"),
    ):
        append_declared(
            window.conn,
            DeclaredRecord(
                dec_id=new_id(),
                entity_type=entity_type,
                entity_id=entity_id,
                field="name",
                value=value,
                hlc=clock.now(),
                station_id="sta-a",
                created_at=1,
            ),
        )
    window.refresh()

    row = _chassis_row(window)
    assert window.proxy.data(window.proxy.index(row, COLUMNS.index("address"))) == "root"
    assert window.proxy.data(window.proxy.index(row, COLUMNS.index("name"))) == "A"


def test_confirmed_redundant_chassis_uses_the_device_name(window):
    chassis_index = _row_index(window, "chassis")
    chassis = window.model.row_at(chassis_index)
    window._set_declared("node", chassis["node_id"], "name", "NODE_NAME")
    window._set_declared("device", chassis["device_id"], "name", "RED_A")
    window._set_declared(
        "device", chassis["device_id"], "redundancy_position", "A"
    )

    chassis_index = _row_index(window, "chassis")
    model = window.model
    assert (
        model.data(model.index(chassis_index, COLUMNS.index("name"))) == "RED_A"
    )


def _add_system(window, name: str, entry_point: str, serial: str) -> str:
    from irt.db.clock import load_clock
    from irt.db.repo import ensure_system_named

    clock = load_clock(window.conn, "sta-a")
    system_id = ensure_system_named(
        window.conn,
        name,
        entry_point=entry_point,
        station_id="sta-a",
        hlc=clock.now(),
        created_at=1,
    )
    result = ScanResult(
        system_id=system_id,
        started_at=3,
        finished_at=4,
        observations=(
            RawObservation(
                address="",
                kind="present",
                attrs={
                    "vendor": 1,
                    "product_code": 29,
                    "serial": serial,
                    "major": 2,
                    "minor": 1,
                    "status": "00",
                    "product_name": "1756-EN2T",
                },
            ),
        ),
        nodes=(RawNode(address="", kind="chassis"),),
        chassis=(ChassisRecord(address="", serial=f"000{serial}", size=4),),
        stats={"entry_point": entry_point},
    )
    apply_scan(
        window.conn,
        result,
        station_id="sta-a",
        system_id=system_id,
        clock=clock,
    )
    window.refresh()
    return system_id


def _system_item(window, system_id: str, tree=None):
    tree = tree or window.tree
    for index in range(tree.topLevelItemCount()):
        item = tree.topLevelItem(index)
        data = item.data(0, Qt.ItemDataRole.UserRole) or {}
        if data.get("system_id") == system_id:
            return item
    raise AssertionError("system item not found")


def test_system_items_have_checkboxes(window):
    item = window.tree.topLevelItem(0)
    assert item.flags() & Qt.ItemFlag.ItemIsUserCheckable
    assert item.checkState(0) == Qt.CheckState.Checked


def test_unchecking_a_system_does_not_hide_its_rows(window):
    item = window.tree.topLevelItem(0)
    item.setCheckState(0, Qt.CheckState.Unchecked)
    assert window.model.rowCount() == 2
    assert window._scan_targets() == ([], [])
    assert "sys-1" in window.settings.window["unchecked_systems"]

    item.setCheckState(0, Qt.CheckState.Checked)
    assert window.model.rowCount() == 2
    assert "sys-1" not in window.settings.window["unchecked_systems"]


def test_table_shows_all_systems_regardless_of_checkboxes(window):
    second = _add_system(window, "Plant B", "10.0.0.2", "BB")
    assert window.model.rowCount() == 4
    column = COLUMNS.index("system")
    names = {
        window.model.data(window.model.index(row, column))
        for row in range(window.model.rowCount())
    }
    assert names == {"sys-1", "Plant B"}

    _system_item(window, second).setCheckState(0, Qt.CheckState.Unchecked)
    assert window.model.rowCount() == 4

    targets, missing = window._scan_targets()
    assert [target[0] for target in targets] == ["sys-1"]
    assert missing == []

    _system_item(window, second).setCheckState(0, Qt.CheckState.Checked)
    targets, missing = window._scan_targets()
    assert {target[0] for target in targets} == {"sys-1", second}
    assert missing == []


def test_check_all_toggle_only_changes_scan_targets(window):
    second = _add_system(window, "Plant B", "10.0.0.2", "BB")
    assert window.model.rowCount() == 4

    window.check_all.setChecked(False)
    assert window.model.rowCount() == 4
    assert window._scan_targets()[0] == []

    window.check_all.setChecked(True)
    assert window.model.rowCount() == 4
    assert {target[0] for target in window._scan_targets()[0]} == {"sys-1", second}


def test_systems_without_an_entry_point_are_reported(window):
    from irt.db.clock import load_clock
    from irt.db.repo import ensure_system_named

    clock = load_clock(window.conn, "sta-a")
    ensure_system_named(
        window.conn,
        "No IP",
        entry_point=None,
        station_id="sta-a",
        hlc=clock.now(),
        created_at=1,
    )
    window.refresh()

    targets, missing = window._scan_targets()
    assert [target[0] for target in targets] == ["sys-1"]
    assert missing == ["No IP"]


def test_clicking_a_system_adds_a_system_filter(window):
    second = _add_system(window, "Plant B", "10.0.0.2", "BB")
    item = _system_item(window, second)

    window.tree.itemClicked.emit(item, 0)
    assert window.filter_bar.filters()["system"] == ["Plant B"]
    assert window.proxy.rowCount() == 2


def test_scan_dialog_lists_only_checked_systems(window):
    from irt.ui.dialogs import ScanDialog

    dialog = ScanDialog(
        "ru",
        [("sys-1", "Plant A", "10.0.0.1"), ("sys-2", "Plant B", "10.0.0.2")],
        missing=["No IP"],
    )
    assert dialog.slots_spin.value() == 0
    assert dialog.max_slots() is None
    assert len(dialog.targets) == 2
    dialog.close()


def test_scan_worker_scans_every_target_and_keeps_going(tmp_path, monkeypatch):
    from irt.db.repo import ensure_station, ensure_system
    from irt.scan.base import ScanResult
    from irt.ui.worker import ScanWorker

    monkeypatch.setenv("IRT_DATA_DIR", str(tmp_path / "data"))
    settings = Settings.load()
    conn = connect(settings.db_path)
    migrate(conn)
    ensure_station(conn, "sta-a", "Station A", created_at=1, is_local=True)
    ensure_system(conn, "sys-1", created_at=1, entry_point="10.0.0.1")
    ensure_system(conn, "sys-2", created_at=1, entry_point="10.0.0.2")
    conn.close()

    calls: list[str] = []

    def fake_scan(transport, entry, *, system_id, **kwargs):
        calls.append(entry)
        if entry == "10.0.0.2":
            raise RuntimeError("boom")
        kwargs["progress"]("ok")
        return ScanResult(
            system_id=system_id,
            started_at=1,
            finished_at=2,
            status="ok",
            stats={"entry_point": entry},
        )

    monkeypatch.setattr("irt.scan.tree.scan_tree", fake_scan)
    monkeypatch.setattr("irt.ui.worker.make_transport", lambda entry: object())

    worker = ScanWorker(
        settings,
        [("sys-1", "One", "10.0.0.1"), ("sys-2", "Two", "10.0.0.2")],
        None,
    )
    result: dict = {}
    failed: list[str] = []
    worker.finished.connect(result.update)
    worker.failed.connect(failed.append)
    worker.run()

    assert calls == ["10.0.0.1", "10.0.0.2"]
    assert failed == []
    assert result["scanned"] == 1
    assert result["requested"] == 2
    assert result["failed"] == ["Two: boom"]


def test_unchecked_systems_survive_refresh(window):
    window.tree.topLevelItem(0).setCheckState(0, Qt.CheckState.Unchecked)
    window.refresh()

    item = window.tree.topLevelItem(0)
    assert item.checkState(0) == Qt.CheckState.Unchecked
    assert window.model.rowCount() == 2


def test_system_filter_hides_non_matching_systems(window):
    second = _add_system(window, "Plant B", "10.0.0.2", "BB")
    first_item = _system_item(window, "sys-1")
    second_item = _system_item(window, second)
    window.tree.setCurrentItem(first_item)

    window.system_filter.setText("PLANT B")
    assert first_item.isHidden()
    assert not second_item.isHidden()
    assert window.tree.currentItem() is second_item
    assert _system_item(window, "sys-1", window.tree_composition).isHidden()
    assert not _system_item(window, second, window.tree_composition).isHidden()

    # The filter only navigates; checkboxes and their rows are unchanged.
    assert first_item.checkState(0) == Qt.CheckState.Checked
    assert window.model.rowCount() == 4

    window.system_filter.clear()
    assert not first_item.isHidden()
    assert not _system_item(window, "sys-1", window.tree_composition).isHidden()


def test_system_filter_without_matches_hides_everything(window):
    window.system_filter.setText("no-such-system")
    for index in range(window.tree.topLevelItemCount()):
        assert window.tree.topLevelItem(index).isHidden()

    window.system_filter.clear()
    assert not window.tree.topLevelItem(0).isHidden()


def test_system_filter_survives_refresh(window):
    second = _add_system(window, "Plant B", "10.0.0.2", "BB")
    window.system_filter.setText("plant b")
    window.refresh()

    assert _system_item(window, "sys-1").isHidden()
    assert not _system_item(window, second).isHidden()
    assert window.tree.currentItem() is _system_item(window, second)


def _set_filter(window, column: str, text: str) -> None:
    window.filter_bar.edits[COLUMNS.index(column)].setText(text)


def _table_systems(window) -> list[str]:
    column = COLUMNS.index("system")
    return [
        window.proxy.data(window.proxy.index(row, column))
        for row in range(window.proxy.rowCount())
    ]


def test_filter_bar_has_a_field_for_every_column(window):
    assert len(window.filter_bar.edits) == len(COLUMNS)
    assert window.filter_bar.reset_button.text() == "*"


def test_column_filters_are_or_within_and_and_between(window):
    _add_system(window, "Plant B", "10.0.0.2", "BB")

    _set_filter(window, "system", "sys-1; Plant B")
    assert window.proxy.rowCount() == 4

    _set_filter(window, "system", "sys-1")
    _set_filter(window, "address", "root")
    assert window.proxy.rowCount() == 2
    assert set(_table_systems(window)) == {"sys-1"}


def test_column_filters_are_case_insensitive(window):
    _add_system(window, "Plant B", "10.0.0.2", "BB")
    _set_filter(window, "system", "PLANT b")
    assert window.proxy.rowCount() == 2
    assert set(_table_systems(window)) == {"Plant B"}


def test_clicking_a_chassis_adds_system_and_address(window):
    _add_system(window, "Plant B", "10.0.0.2", "BB")
    top = _system_item(window, "sys-1", window.tree_composition)
    chassis = top.child(0)

    window.tree_composition.itemClicked.emit(chassis, 0)

    assert window.filter_bar.filters()["system"] == ["sys-1"]
    assert window.filter_bar.filters()["address"] == ["root"]
    assert window.proxy.rowCount() == 2
    assert set(_table_systems(window)) == {"sys-1"}


def test_clicking_a_chassis_does_not_duplicate_tokens(window):
    _add_system(window, "Plant B", "10.0.0.2", "BB")
    top = _system_item(window, "sys-1", window.tree_composition)
    chassis = top.child(0)

    window.tree_composition.itemClicked.emit(chassis, 0)
    window.tree_composition.itemClicked.emit(chassis, 0)

    assert window.filter_bar.filters()["system"] == ["sys-1"]
    assert window.filter_bar.filters()["address"] == ["root"]


def test_checkbox_click_is_not_added_to_the_filters(window):
    item = window.tree.topLevelItem(0)
    item.setCheckState(0, Qt.CheckState.Unchecked)
    window.tree.itemClicked.emit(item, 0)

    assert window.filter_bar.filters()["system"] == []
    assert item.checkState(0) == Qt.CheckState.Unchecked


def test_reset_button_clears_all_column_filters(window):
    _add_system(window, "Plant B", "10.0.0.2", "BB")
    _set_filter(window, "system", "Plant B")
    _set_filter(window, "kind", "Шасси")
    assert window.proxy.rowCount() == 1

    window.filter_bar.reset_button.click()

    assert all(not tokens for tokens in window.filter_bar.filters().values())
    assert window.proxy.rowCount() == 4


def test_column_filters_survive_refresh(window):
    _add_system(window, "Plant B", "10.0.0.2", "BB")
    _set_filter(window, "system", "Plant B")

    window.refresh()

    assert window.filter_bar.filters()["system"] == ["Plant B"]
    assert window.proxy.rowCount() == 2


def test_tree_name_filter_does_not_touch_the_table(window):
    _add_system(window, "Plant B", "10.0.0.2", "BB")
    window.system_filter.setText("Plant B")

    assert window.proxy.rowCount() == 4
    assert window.filter_bar.filters()["system"] == []


def test_clicking_a_remote_chassis_adds_its_address(window):
    from PyQt6.QtWidgets import QTreeWidgetItem

    item = QTreeWidgetItem(["Шасси bp/1/cnet/2", ""])
    item.setData(
        0,
        Qt.ItemDataRole.UserRole,
        {
            "kind": "node",
            "system_id": "sys-1",
            "node_id": "remote",
            "node_kind": "segment",
            "address": "bp/1/cnet/2",
            "entity_type": "node",
            "entity_id": "remote",
        },
    )
    top = _system_item(window, "sys-1", window.tree_composition)
    top.addChild(item)

    window.tree_composition.itemClicked.emit(item, 0)

    assert window.filter_bar.filters()["system"] == ["sys-1"]
    assert window.filter_bar.filters()["address"] == ["bp/1/cnet/2/bp"]


def test_every_column_filter_has_a_clear_button(window):
    assert all(edit.isClearButtonEnabled() for edit in window.filter_bar.edits)


def test_chassis_container_path_is_cip_irt_style(window):
    from irt.ui.model import chassis_container

    assert chassis_container("") == "root"
    assert chassis_container("bp/2/cnet/1") == "bp/2/cnet/1/bp"
    assert chassis_container("bp/2/cnet/1/bp") == "bp/2/cnet/1/bp"
    _ = window


def test_container_filter_does_not_match_a_longer_cnet_number(window):
    from irt.ui.model import ColumnFilterProxy, CompositionModel

    model = CompositionModel("ru")
    model.set_rows(
        [
            {"address": "bp/2/cnet/1", "kind": "chassis", "system": "S"},
            {"address": "bp/2/cnet/1/bp/0", "kind": "module", "system": "S"},
            {"address": "bp/2/cnet/10", "kind": "chassis", "system": "S"},
            {"address": "bp/2/cnet/10/bp/0", "kind": "module", "system": "S"},
        ]
    )
    proxy = ColumnFilterProxy()
    proxy.setSourceModel(model)
    proxy.set_column_filters({"address": ["bp/2/cnet/1/bp"]})

    addresses = [
        proxy.data(proxy.index(row, COLUMNS.index("address")))
        for row in range(proxy.rowCount())
    ]
    assert addresses == ["bp/2/cnet/1/bp", "bp/2/cnet/1/bp/0"]
    _ = window


def test_add_system_dialog_requires_a_name_and_valid_ip(window):
    from irt.ui.dialogs import AddSystemDialog

    dialog = AddSystemDialog("ru")
    assert not dialog.ok_button.isEnabled()
    assert not dialog.test_button.isEnabled()

    dialog.name_edit.setText("Plant C")
    assert not dialog.ok_button.isEnabled()

    dialog.entry_edit.setText("999.1.1.1")
    assert not dialog.ok_button.isEnabled()
    assert dialog.entry_hint.text()

    dialog.entry_edit.setText("10.0.0.3")
    assert dialog.ok_button.isEnabled()
    assert dialog.test_button.isEnabled()
    dialog.close()


def test_create_system_adds_and_selects_it(window):
    system_id = window._create_system("Plant C", "10.0.0.3")

    assert system_id is not None
    assert window._system_id == system_id
    item = _system_item(window, system_id)
    assert item.text(0) == "Plant C"
    assert item.text(1) == "10.0.0.3"
    assert window._create_system("Plant C", "10.0.0.3") is None
    assert window._create_system("Plant D", "not-an-ip") is None


def _press_alt(window, key: Qt.Key) -> None:
    window.show()
    window.activateWindow()
    QApplication.processEvents()
    target = QApplication.focusWidget() or window
    QTest.keyClick(target, key, Qt.KeyboardModifier.AltModifier)
    QApplication.processEvents()


def test_alt_1_toggles_the_left_panel(window):
    _press_alt(window, Qt.Key.Key_1)
    assert window.left_panel.isHidden()

    _press_alt(window, Qt.Key.Key_1)
    assert not window.left_panel.isHidden()


def test_alt_1_restores_the_left_panel_width(window):
    window.resize(1000, 700)
    window.show()
    window.splitter.setSizes([300, 700])
    QApplication.processEvents()
    before = window.splitter.sizes()[0]

    _press_alt(window, Qt.Key.Key_1)
    _press_alt(window, Qt.Key.Key_1)

    assert abs(window.splitter.sizes()[0] - before) <= 2


def test_alt_1_moves_focus_out_of_the_hidden_panel(window):
    window.show()
    window.system_filter.setFocus()
    QApplication.processEvents()
    assert window.system_filter.hasFocus()

    _press_alt(window, Qt.Key.Key_1)

    assert window.left_panel.isHidden()
    assert window.table.hasFocus()


def test_alt_0_clears_table_filters(window):
    _add_system(window, "Plant B", "10.0.0.2", "BB")
    _set_filter(window, "system", "Plant B")
    assert window.proxy.rowCount() == 2

    _press_alt(window, Qt.Key.Key_0)

    assert all(not tokens for tokens in window.filter_bar.filters().values())
    assert window.proxy.rowCount() == window.model.rowCount()


def test_alt_0_leaves_tree_filter_and_checkboxes_alone(window):
    window.system_filter.setText("sys-1")
    item = window.tree.topLevelItem(0)
    item.setCheckState(0, Qt.CheckState.Unchecked)

    _press_alt(window, Qt.Key.Key_0)

    assert window.system_filter.text() == "sys-1"
    assert item.checkState(0) == Qt.CheckState.Unchecked
