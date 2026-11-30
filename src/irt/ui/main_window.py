"""Main window: tree on the left, composition table and detail on the right."""

from __future__ import annotations

import sqlite3
import time
from collections import defaultdict

from PyQt6.QtCore import Qt, QThread
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QToolBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from irt.config import Settings
from irt.db.clock import load_clock
from irt.db.diff import diff_last_scans, latest_scan_id
from irt.db.history import device_timeline
from irt.db.projections import rebuild
from irt.db.queries import (
    chassis_by_address,
    device_comments,
    device_names,
    display_composition,
    inventory,
    list_systems,
    location_catalog,
    node_locations,
    node_names,
    set_declared_value,
    system_nodes,
)
from irt.db.repo import set_node_location
from irt.db.topology import redundancy_events
from irt.ui.busy import busy
from irt.ui.dialogs import DiffDialog, ScanDialog
from irt.ui.i18n import LANGUAGES, tr
from irt.ui.model import COLUMNS, CompositionModel, SearchProxy
from irt.ui.worker import ScanWorker


class MainWindow(QMainWindow):
    def __init__(self, settings: Settings, conn: sqlite3.Connection) -> None:
        super().__init__()
        self.settings = settings
        self.conn = conn
        self.language = settings.language
        self._current: dict | None = None
        self._thread: QThread | None = None
        self._worker: ScanWorker | None = None
        self._system_id: str | None = None
        self._node_prefix = ""
        self._systems: list = []
        self._unchecked: set[str] = set()
        self._rows_by_system: dict[str, list[dict]] = {}
        self._syncing_checks = False

        self.model = CompositionModel(self.language)
        self.proxy = SearchProxy(self)
        self.proxy.setSourceModel(self.model)

        self._build_ui()
        self._apply_language()
        self.refresh()

    # -- ui construction ----------------------------------------------------
    def _build_ui(self) -> None:
        self.toolbar = QToolBar()
        self.addToolBar(self.toolbar)

        self.action_refresh = self.toolbar.addAction("", self.refresh)
        self.action_scan = self.toolbar.addAction("", self.start_scan)
        self.action_diff = self.toolbar.addAction("", self.show_diff)
        self.toolbar.addSeparator()
        self.action_locations = self.toolbar.addAction("", self.manage_locations)
        self.toolbar.addSeparator()

        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.proxy.set_search)
        self.toolbar.addWidget(self.search)

        self.location_combo = QComboBox()
        self.location_combo.currentIndexChanged.connect(self._location_changed)
        self.toolbar.addWidget(self.location_combo)

        self.lang_combo = QComboBox()
        for code, label in LANGUAGES.items():
            self.lang_combo.addItem(label, code)
        self.lang_combo.currentIndexChanged.connect(self._language_changed)
        self.toolbar.addWidget(self.lang_combo)

        self.tree = self._make_tree()
        self.tree_composition = self._make_tree()
        self.tree_tabs = QTabWidget()
        self.tree_tabs.addTab(self.tree, "")
        self.tree_tabs.addTab(self.tree_composition, "")
        self.tree_tabs.currentChanged.connect(self._tree_tab_changed)
        self.tree_tabs.setCurrentIndex(
            1 if self.settings.window.get("tree_mode") == "composition" else 0
        )

        self.check_all = QCheckBox()
        self.check_all.stateChanged.connect(self._check_all_changed)

        self.system_filter = QLineEdit()
        self.system_filter.setClearButtonEnabled(True)
        self.system_filter.textChanged.connect(self._system_filter_changed)

        filters = QHBoxLayout()
        filters.addWidget(self.check_all)
        filters.addWidget(self.system_filter, 1)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addLayout(filters)
        left_layout.addWidget(self.tree_tabs, 1)

        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(-1, Qt.SortOrder.AscendingOrder)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().setVisible(False)
        self.table.selectionModel().selectionChanged.connect(self._table_selection_changed)

        self.detail = QTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setMinimumHeight(110)
        self.btn_rename = QPushButton()
        self.btn_comment = QPushButton()
        self.btn_rename.clicked.connect(self.rename_selected)
        self.btn_comment.clicked.connect(self.comment_selected)

        self.room_combo = QComboBox()
        self.rack_combo = QComboBox()
        self.btn_save_location = QPushButton()
        self.btn_save_location.clicked.connect(self.save_location)
        self.room_combo.currentIndexChanged.connect(self._room_changed)
        self.location_row = QHBoxLayout()
        self.location_row.addWidget(self.room_combo)
        self.location_row.addWidget(self.rack_combo)
        self.location_row.addWidget(self.btn_save_location)
        self.location_row.addStretch(1)

        buttons = QHBoxLayout()
        buttons.addWidget(self.btn_rename)
        buttons.addWidget(self.btn_comment)
        buttons.addStretch(1)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.addWidget(self.table, 3)
        card = QWidget()
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.addWidget(self.detail, 1)
        card_layout.addLayout(self.location_row)
        card_layout.addLayout(buttons)

        self.history_table = QTableWidget(0, 3)
        self.history_table.verticalHeader().setVisible(False)
        self.history_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.history_table.horizontalHeader().setStretchLastSection(True)

        self.detail_tabs = QTabWidget()
        self.detail_tabs.addTab(card, "")
        self.detail_tabs.addTab(self.history_table, "")
        right_layout.addWidget(self.detail_tabs, 1)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        self.setCentralWidget(splitter)

        self.status_label = QLabel()
        self.statusBar().addWidget(self.status_label)

    def _make_tree(self) -> QTreeWidget:
        tree = QTreeWidget()
        tree.setColumnCount(2)
        tree.setUniformRowHeights(True)
        tree.itemSelectionChanged.connect(self._tree_selection_changed)
        tree.itemChanged.connect(self._tree_item_changed)
        return tree

    def _active_tree(self) -> QTreeWidget:
        return self.tree_tabs.currentWidget()

    def _tree_tab_changed(self, index: int) -> None:
        mode = "composition" if index == 1 else "structure"
        self.settings.window["tree_mode"] = mode
        self.settings.save()
        tree = self.tree_composition if index == 1 else self.tree
        target = None
        for index in range(tree.topLevelItemCount()):
            item = tree.topLevelItem(index)
            if item.isHidden():
                continue
            data = item.data(0, Qt.ItemDataRole.UserRole) or {}
            if self._system_id and data.get("system_id") == self._system_id:
                target = item
                break
        if target is None:
            target = self._first_visible_item(tree)
        if target is not None:
            tree.setCurrentItem(target)
        self._apply_selection(tree)

    # -- language -----------------------------------------------------------
    def _apply_language(self) -> None:
        tr_ = lambda key: tr(self.language, key)  # noqa: E731
        self.setWindowTitle(tr_("app_title"))
        self.action_refresh.setText(tr_("refresh"))
        self.action_scan.setText(tr_("scan"))
        self.action_diff.setText(tr_("diff"))
        self.action_locations.setText(tr_("locations"))
        self.btn_save_location.setText(tr_("save_location"))
        self.search.setPlaceholderText(tr_("search"))
        self.system_filter.setPlaceholderText(tr_("system_filter"))
        for tree in (self.tree, self.tree_composition):
            tree.setHeaderLabels([tr_("node"), tr_("info")])
        self.tree_tabs.setTabText(0, tr_("structure"))
        self.tree_tabs.setTabText(1, tr_("composition"))
        self._sync_all_check()
        self.detail_tabs.setTabText(0, tr_("card"))
        self.detail_tabs.setTabText(1, tr_("history"))
        self.history_table.setHorizontalHeaderLabels(
            [tr_("time"), tr_("event"), tr_("value")]
        )
        self.btn_rename.setText(tr_("edit_name"))
        self.btn_comment.setText(tr_("edit_comment"))
        self.model.language = self.language
        self.model.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, len(COLUMNS) - 1)
        index = self.lang_combo.findData(self.language)
        if index >= 0 and index != self.lang_combo.currentIndex():
            self.lang_combo.blockSignals(True)
            self.lang_combo.setCurrentIndex(index)
            self.lang_combo.blockSignals(False)

    def _language_changed(self) -> None:
        code = self.lang_combo.currentData()
        if not code or code == self.language:
            return
        self.language = code
        self.settings.language = code
        self.settings.save()
        self._apply_language()
        self.refresh()

    # -- data ---------------------------------------------------------------
    def refresh(self) -> None:
        with busy(self):
            self._refresh_now()

    def _refresh_now(self) -> None:
        rebuild(self.conn)
        systems = list_systems(self.conn)
        names = node_names(self.conn)
        comments = device_comments(self.conn)
        self._names = names
        self._device_names = device_names(self.conn)
        self._comments = comments
        self._system_names = {summary.system_id: summary.name for summary in systems}
        self._systems = systems
        unchecked = set(self.settings.window.get("unchecked_systems") or ())
        known = {summary.system_id for summary in systems}
        self._unchecked = unchecked & known
        if self._unchecked != unchecked:
            self.settings.window["unchecked_systems"] = sorted(self._unchecked)
            self.settings.save()
        self._nodes_by_system = {}
        self._locations_by_system = {}
        self._catalog_by_system = {}
        for summary in systems:
            nodes = system_nodes(self.conn, summary.system_id)
            self._nodes_by_system[summary.system_id] = {
                node["node_id"]: node for node in nodes
            }
            self._locations_by_system[summary.system_id] = node_locations(
                self.conn, summary.system_id
            )
            self._catalog_by_system[summary.system_id] = location_catalog(
                self.conn, summary.system_id
            )
        self._chassis = {
            summary.system_id: chassis_by_address(self.conn, summary.system_id)
            for summary in systems
        }

        previous_system = self._system_id
        for tree in (self.tree, self.tree_composition):
            tree.blockSignals(True)
            tree.clear()
        self._rows_by_system = {}
        for summary in systems:
            checked = summary.system_id not in self._unchecked
            rows = display_composition(inventory(self.conn, summary.system_id))
            self._rows_by_system[summary.system_id] = self._with_locations(
                rows, summary.system_id
            )
            composition = {row["address"]: row for row in rows}

            top = self._system_item(summary, checked)
            self.tree.addTopLevelItem(top)
            self._fill_children(top, summary.system_id, names, composition)
            top.setExpanded(True)

            composition_top = self._system_item(summary, checked)
            self.tree_composition.addTopLevelItem(composition_top)
            self._fill_composition(composition_top, summary.system_id, names)
            composition_top.setExpanded(True)
        for tree in (self.tree, self.tree_composition):
            tree.blockSignals(False)

        self._sync_all_check()
        self._update_status()

        self._restore_selection(previous_system)
        self._apply_system_filter(apply_selection=False)
        self._rebuild_location_filter()
        if self._active_tree().selectedItems():
            self._apply_selection(self._active_tree())
        else:
            self._reload_table()
            self._update_detail()

    def _system_item(self, summary, checked: bool) -> QTreeWidgetItem:
        item = QTreeWidgetItem([summary.name, summary.entry_point or ""])
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(
            0,
            Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked,
        )
        item.setData(
            0,
            Qt.ItemDataRole.UserRole,
            {
                "kind": "system",
                "system_id": summary.system_id,
                "entity_type": "system",
                "entity_id": summary.system_id,
                "address": "",
            },
        )
        return item

    def _fill_composition(
        self, parent_item: QTreeWidgetItem, system_id: str, names: dict
    ) -> None:
        for node in sorted(system_nodes(self.conn, system_id), key=lambda n: n["address"]):
            if node["kind"] not in ("chassis", "segment"):
                continue
            chassis = self._chassis.get(system_id, {}).get(node["address"])
            label = (
                self._device_names.get(chassis["device_id"])
                if chassis is not None
                else None
            ) or names.get(node["node_id"])
            if not label:
                label = tr(self.language, "chassis")
                if node["address"]:
                    label = f"{label} {node['address']}"
            item = QTreeWidgetItem(
                [label, self._chassis_text(system_id, node["address"])]
            )
            item.setData(
                0,
                Qt.ItemDataRole.UserRole,
                {
                    "kind": "node",
                    "system_id": system_id,
                    "node_id": node["node_id"],
                    "node_kind": node["kind"],
                    "address": node["address"],
                    "entity_type": "node",
                    "entity_id": node["node_id"],
                },
            )
            parent_item.addChild(item)

    def _fill_children(
        self,
        parent_item: QTreeWidgetItem,
        system_id: str,
        names: dict,
        composition: dict,
    ) -> None:
        nodes = system_nodes(self.conn, system_id)
        by_parent: dict[str | None, list[sqlite3.Row]] = defaultdict(list)
        for node in nodes:
            if node["kind"] in ("room", "rack", "panel"):
                # Physical directory, not part of the logical tree.
                continue
            by_parent[node["parent_id"]].append(node)

        def add(parent: QTreeWidgetItem, parent_id: str | None, depth: int) -> None:
            if depth > 8:
                return
            for node in sorted(by_parent.get(parent_id, []), key=lambda item: item["address"]):
                label = self._node_label(node, names)
                info = self._node_info(node, composition)
                item = QTreeWidgetItem([label, info])
                item.setData(
                    0,
                    Qt.ItemDataRole.UserRole,
                    {
                        "kind": "node",
                        "system_id": system_id,
                        "node_id": node["node_id"],
                        "node_kind": node["kind"],
                        "address": node["address"],
                        "entity_type": "node",
                        "entity_id": node["node_id"],
                    },
                )
                parent.addChild(item)
                add(item, node["node_id"], depth + 1)

        add(parent_item, None, 0)

    def _node_label(self, node: sqlite3.Row, names: dict) -> str:
        if node["kind"] in ("chassis", "segment"):
            chassis = self._chassis.get(node["system_id"], {}).get(node["address"])
            if chassis is not None:
                device_name = self._device_names.get(chassis["device_id"])
                if device_name:
                    return device_name
        custom = names.get(node["node_id"])
        if custom:
            return custom
        address = node["address"]
        if node["kind"] == "chassis":
            return tr(self.language, "chassis")
        if node["kind"] == "segment":
            return f"ControlNet {address.rsplit('/', 1)[-1]}"
        if node["kind"] == "slot":
            return f"{tr(self.language, 'slot')} {address.rsplit('/', 1)[-1]}"
        if node["kind"] in ("rack", "panel"):
            return tr(self.language, node["kind"])
        return address or tr(self.language, "system")

    def _node_info(self, node: sqlite3.Row, composition: dict) -> str:
        if node["kind"] in ("rack", "panel"):
            return ""
        if node["kind"] != "slot":
            return self._chassis_text(node["system_id"], node["address"])
        row = composition.get(node["address"])
        if row is None:
            return "—"
        if row["model"]:
            return f"{row['model']}  {row['serial'] or ''}".strip()
        return tr(self.language, "empty") if row["observed_kind"] == "empty" else tr(
            self.language, "no_response"
        )

    def _composition(self) -> list[dict]:
        rows: list[dict] = []
        for system_id in self._checked_system_ids():
            rows.extend(self._rows_by_system.get(system_id, ()))
        return self._filter_locations(rows)

    def _with_locations(self, rows: list[dict], system_id: str) -> list[dict]:
        nodes = self._nodes_by_system.get(system_id, {})
        locations = self._locations_by_system.get(system_id, {})
        catalog = {
            item["node_id"]: item
            for item in self._catalog_by_system.get(system_id, ())
        }
        by_address = {node["address"]: node for node in nodes.values()}
        system_name = self._system_names.get(system_id, "")
        for row in rows:
            row["system"] = system_name
            node_id = row.get("node_id")
            if not node_id:
                node = by_address.get(row.get("address"))
                node_id = node["node_id"] if node else None
            chassis_id = None
            seen: set[str] = set()
            while node_id and node_id not in seen:
                seen.add(node_id)
                node = nodes.get(node_id)
                if node is None:
                    break
                if node["kind"] in ("chassis", "segment"):
                    chassis_id = node_id
                    break
                node_id = node["parent_id"]

            rack_id = locations.get(chassis_id) if chassis_id else None
            rack = catalog.get(rack_id) if rack_id else None
            room_id = rack["room_id"] if rack is not None else None
            row["_rack_id"] = rack_id
            row["_room_id"] = room_id
            row["rack"] = self._names.get(rack_id, "") if rack_id else ""
            row["room"] = self._names.get(room_id, "") if room_id else ""
        return rows

    def _filter_locations(self, rows: list[dict]) -> list[dict]:
        selected = self.location_combo.currentData() or ("all", None, None)
        kind, room_id, rack_id = selected
        if kind == "room":
            return [row for row in rows if row.get("_room_id") == room_id]
        if kind == "rack":
            return [row for row in rows if row.get("_rack_id") == rack_id]
        return rows

    def _reload_table(self) -> None:
        self.model.system_name = self._system_names.get(self._system_id or "", "")
        rows = self._scope_rows(self._composition(), self._current)
        self.model.set_rows(rows)
        self._fit_columns(rows)
        header = self.table.horizontalHeader()
        for index in range(self.model.columnCount()):
            header.setSectionResizeMode(index, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(
            COLUMNS.index("model"), QHeaderView.ResizeMode.Stretch
        )

    def _fit_columns(self, rows: list[dict]) -> None:
        """Fit columns from a sample: resizing all 4000 rows is too slow."""
        header = self.table.horizontalHeader()
        metrics = self.table.fontMetrics()
        sample = min(len(rows), 300)
        for column in range(self.model.columnCount()):
            title = self.model.headerData(column, Qt.Orientation.Horizontal) or ""
            width = metrics.horizontalAdvance(str(title)) + 24
            for row in range(sample):
                value = self.model.data(self.model.index(row, column)) or ""
                width = max(width, metrics.horizontalAdvance(str(value)) + 16)
            header.resizeSection(column, min(width, 360))

    def _scope_rows(self, rows: list[dict], current: dict | None) -> list[dict]:
        current = current or {}
        if current.get("kind") == "system":
            return rows
        node_kind = current.get("node_kind")
        address = current.get("address") or ""
        if node_kind == "slot":
            return [row for row in rows if row["address"] == address]
        if node_kind in ("chassis", "segment"):
            # Only the chassis itself and modules in its own slots, not the
            # remote chassis reachable through its ControlNet adapters.
            scoped: list[dict] = []
            if address == "":
                for row in rows:
                    if row["address"] == "":
                        scoped.append(row)
                    elif row["address"].startswith("bp/"):
                        tail = row["address"][3:]
                        if tail.isdigit():
                            scoped.append(row)
                return scoped
            prefix = f"{address}/bp/"
            for row in rows:
                if row["address"] == address:
                    scoped.append(row)
                elif row["address"].startswith(prefix):
                    tail = row["address"][len(prefix):]
                    if tail.isdigit():
                        scoped.append(row)
            return scoped
        return rows

    def _restore_selection(self, system_id: str | None) -> None:
        checked = set(self._checked_system_ids())
        for tree in (self.tree, self.tree_composition):
            fallback = None
            target = None
            for index in range(tree.topLevelItemCount()):
                item = tree.topLevelItem(index)
                data = item.data(0, Qt.ItemDataRole.UserRole) or {}
                item_id = data.get("system_id")
                if item_id in checked and fallback is None:
                    fallback = item
                if system_id and item_id == system_id and item_id in checked:
                    target = item
                    break
            if target is None:
                target = fallback
            if target is None and tree.topLevelItemCount():
                target = tree.topLevelItem(0)
            if target is not None:
                tree.blockSignals(True)
                tree.setCurrentItem(target)
                tree.blockSignals(False)

    # -- checked systems ----------------------------------------------------
    def _checked_system_ids(self) -> list[str]:
        return [
            summary.system_id
            for summary in self._systems
            if summary.system_id not in self._unchecked
        ]

    def _update_status(self) -> None:
        checked = set(self._checked_system_ids())
        devices = sum(
            summary.devices
            for summary in self._systems
            if summary.system_id in checked
        )
        self.status_label.setText(
            f"{tr(self.language, 'systems')}: {len(self._systems)} "
            f"({tr(self.language, 'checked')} {len(checked)})   "
            f"{tr(self.language, 'devices')}: {devices}"
        )

    def _sync_all_check(self) -> None:
        total = len(self._systems)
        checked = len(self._checked_system_ids())
        self._syncing_checks = True
        self.check_all.blockSignals(True)
        self.check_all.setChecked(total > 0 and checked == total)
        self.check_all.blockSignals(False)
        self.check_all.setText(
            f"{tr(self.language, 'all_systems')} ({checked}/{total})"
        )
        self._syncing_checks = False

    def _system_filter_changed(self) -> None:
        self._apply_system_filter()

    def _apply_system_filter(self, *, apply_selection: bool = True) -> None:
        needle = self.system_filter.text().strip().casefold()
        for tree in (self.tree, self.tree_composition):
            tree.blockSignals(True)
            for index in range(tree.topLevelItemCount()):
                item = tree.topLevelItem(index)
                item.setHidden(
                    bool(needle) and needle not in item.text(0).casefold()
                )
            tree.blockSignals(False)

        tree = self._active_tree()
        current = tree.currentItem()
        if current is not None and not current.isHidden():
            return
        fallback = self._first_visible_item(tree)
        if fallback is None:
            return
        tree.blockSignals(True)
        tree.setCurrentItem(fallback)
        tree.blockSignals(False)
        if apply_selection:
            self._apply_selection(tree)

    def _first_visible_item(self, tree) -> QTreeWidgetItem | None:
        for index in range(tree.topLevelItemCount()):
            item = tree.topLevelItem(index)
            if not item.isHidden():
                return item
        return None

    def _check_all_changed(self, state) -> None:
        if self._syncing_checks:
            return
        self._set_all_checked(
            getattr(state, "value", state) == Qt.CheckState.Checked.value
        )

    def _set_all_checked(self, checked: bool) -> None:
        if checked:
            self._unchecked = set()
        else:
            self._unchecked = {summary.system_id for summary in self._systems}
        self._save_unchecked()
        self._sync_checkboxes()
        self._rebuild_location_filter()
        self._reload_table()
        self._update_status()

    def _set_system_checked(
        self, system_id: str, checked: bool, *, reload: bool = True
    ) -> None:
        if checked:
            self._unchecked.discard(system_id)
        else:
            self._unchecked.add(system_id)
        self._save_unchecked()
        self._sync_checkboxes()
        if reload:
            self._rebuild_location_filter()
            self._reload_table()
        self._update_status()

    def _save_unchecked(self) -> None:
        self.settings.window["unchecked_systems"] = sorted(self._unchecked)
        self.settings.save()

    def _sync_checkboxes(self) -> None:
        self._syncing_checks = True
        for tree in (self.tree, self.tree_composition):
            tree.blockSignals(True)
            for index in range(tree.topLevelItemCount()):
                item = tree.topLevelItem(index)
                data = item.data(0, Qt.ItemDataRole.UserRole) or {}
                if data.get("kind") != "system":
                    continue
                state = (
                    Qt.CheckState.Unchecked
                    if data.get("system_id") in self._unchecked
                    else Qt.CheckState.Checked
                )
                item.setCheckState(0, state)
            tree.blockSignals(False)
        self._syncing_checks = False
        self._sync_all_check()

    def _tree_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if column != 0 or self._syncing_checks:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole) or {}
        if data.get("kind") != "system":
            return
        system_id = data.get("system_id")
        if not system_id:
            return
        self._set_system_checked(
            system_id, item.checkState(0) == Qt.CheckState.Checked
        )

    # -- selection ----------------------------------------------------------
    def _tree_selection_changed(self) -> None:
        tree = self.sender() if isinstance(self.sender(), QTreeWidget) else None
        target = tree or self._active_tree()
        items = target.selectedItems()
        if items:
            data = items[0].data(0, Qt.ItemDataRole.UserRole) or {}
            system_id = data.get("system_id")
            if system_id and system_id in self._unchecked:
                # Clicking a system that is filtered out brings it back into
                # view; unchecking it again is a deliberate separate click.
                self._set_system_checked(system_id, True, reload=False)
        self._apply_selection(target)


    def _apply_selection(self, tree) -> None:
        items = tree.selectedItems() if tree is not None else []
        if not items:
            return
        data = items[0].data(0, Qt.ItemDataRole.UserRole) or {}
        self._current = data
        self._system_id = data.get("system_id")
        self._node_prefix = "" if data.get("kind") == "system" else (data.get("address") or "")
        self._rebuild_location_filter()
        self._reload_table()
        self._update_detail()

    def _table_selection_changed(self) -> None:
        self._update_detail()

    def _selected_row(self) -> dict | None:
        selection = self.table.selectionModel().selection()
        if selection.isEmpty():
            return None
        index = self.proxy.mapToSource(selection.indexes()[0])
        return self.model.row_at(index.row())

    def _update_detail(self) -> None:
        self._refresh_location_editors()
        row = self._selected_row()
        self.btn_comment.setEnabled(row is not None and bool(row.get("device_id")))
        self.btn_rename.setEnabled(self._current is not None)
        self._show_history(self._history_device_id())
        if row is None:
            current = self._current or {}
            if current.get("node_kind") in ("chassis", "segment"):
                self.detail.setPlainText(
                    self._chassis_text(
                        current.get("system_id", ""), current.get("address", "")
                    )
                )
            else:
                self.detail.setPlainText(tr(self.language, "select_device"))
            return
        kind = row.get("kind") or "module"
        address = row.get("address") or self._system_names.get(row.get("system_id", ""), "")
        lines = [
            f"{tr(self.language, 'kind')}: {tr(self.language, kind)}",
            f"{tr(self.language, 'address')}: {address or tr(self.language, 'system')}",
            f"{tr(self.language, 'model')}: {row.get('model') or _unknown(self.language)}",
            f"{tr(self.language, 'serial')}: {row.get('serial') or '—'}",
        ]
        if kind == "chassis":
            if row.get("size"):
                lines.append(f"{tr(self.language, 'size')}: {row['size']}")
            lines.append(f"{tr(self.language, 'firmware')}: {row.get('hw_rev') or '—'}")
        else:
            lines.append(f"{tr(self.language, 'firmware')}: {row.get('firmware') or '—'}")
        lines.append(f"{tr(self.language, 'status')}: {row.get('device_status') or '—'}")
        room = row.get("room") or ""
        rack = row.get("rack") or ""
        if room or rack:
            lines.append(
                f"{tr(self.language, 'location')}: "
                + " / ".join(part for part in (room, rack) if part)
            )
        if row.get("device_id"):
            comment = self._comments.get(row["device_id"])
            if comment:
                lines.append(f"{tr(self.language, 'comment')}: {comment}")
        self.detail.setPlainText("\n".join(lines))

    # -- actions ------------------------------------------------------------
    def rename_selected(self) -> None:
        target = self._current
        if not target:
            return
        entity_type = target["entity_type"]
        entity_id = target["entity_id"]
        current = ""
        node_kind = target.get("node_kind")
        if entity_type == "node" and node_kind in ("chassis", "segment"):
            chassis = self._chassis.get(target.get("system_id"), {}).get(
                target.get("address", "")
            )
            if chassis is not None:
                entity_type = "device"
                entity_id = chassis["device_id"]
                current = self._device_names.get(entity_id, "")
        if entity_type == "node" and not current:
            current = self._names.get(entity_id, "")
        elif entity_type == "system":
            for tree in (self.tree, self.tree_composition):
                for index in range(tree.topLevelItemCount()):
                    item = tree.topLevelItem(index)
                    data = item.data(0, Qt.ItemDataRole.UserRole) or {}
                    if data.get("system_id") == entity_id:
                        current = item.text(0)
                        break
                if current:
                    break
        text, ok = QInputDialog.getText(
            self, tr(self.language, "edit_name"), tr(self.language, "edit_name"), text=current
        )
        if not ok:
            return
        self._set_declared(entity_type, entity_id, "name", text.strip())

    def comment_selected(self) -> None:
        row = self._selected_row()
        if not row or not row.get("device_id"):
            return
        current = self._comments.get(row["device_id"], "")
        text, ok = QInputDialog.getMultiLineText(
            self, tr(self.language, "edit_comment"), tr(self.language, "comment"), current
        )
        if not ok:
            return
        self._set_declared("device", row["device_id"], "comment", text)

    def _history_device_id(self) -> str | None:
        row = self._selected_row()
        if row is not None and row.get("device_id"):
            return row["device_id"]
        current = self._current or {}
        if current.get("node_kind") in ("chassis", "segment"):
            chassis = self._chassis.get(current.get("system_id"), {}).get(
                current.get("address")
            )
            if chassis is not None:
                return chassis["device_id"]
        return None

    def _show_history(self, device_id: str | None) -> None:
        table = self.history_table
        table.setRowCount(0)
        if not device_id:
            return
        entries = device_timeline(self.conn, device_id)
        if not entries:
            table.setRowCount(1)
            table.setSpan(0, 0, 1, 3)
            table.setItem(0, 0, QTableWidgetItem(tr(self.language, "no_history")))
            return
        table.setRowCount(len(entries))
        for row, entry in enumerate(entries):
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(entry.when / 1000))
            table.setItem(row, 0, QTableWidgetItem(when))
            table.setItem(
                row, 1, QTableWidgetItem(tr(self.language, f"event_{entry.kind}"))
            )
            table.setItem(row, 2, QTableWidgetItem(entry.value))
        table.resizeColumnsToContents()

    def _set_declared(self, entity_type: str, entity_id: str, field: str, value: str) -> None:
        clock = load_clock(self.conn, self.settings.station_id)
        set_declared_value(
            self.conn,
            entity_type=entity_type,
            entity_id=entity_id,
            field=field,
            value=value,
            station_id=self.settings.station_id,
            clock=clock,
            author=self.settings.station_name,
        )
        self.refresh()

    def _clock(self):
        from irt.db.clock import load_clock

        return load_clock(self.conn, self.settings.station_id)

    def manage_locations(self) -> None:
        if not self._system_id:
            QMessageBox.information(
                self, tr(self.language, "locations"), tr(self.language, "need_system")
            )
            return
        from irt.ui.dialogs import LocationsDialog

        dialog = LocationsDialog(
            self.language, self.conn, self.settings, self._system_id, self
        )
        dialog.exec()
        self.refresh()

    def _rebuild_location_filter(self) -> None:
        names = self._names
        checked = self._checked_system_ids()
        labelled = len(checked) > 1
        previous = self.location_combo.currentData() or ("all", None, None)

        self.location_combo.blockSignals(True)
        self.location_combo.clear()
        self.location_combo.addItem(
            tr(self.language, "all_locations"), ("all", None, None)
        )
        for system_id in checked:
            catalog = self._catalog_by_system.get(system_id, ())
            rooms = sorted(
                (item for item in catalog if item["kind"] == "room"),
                key=lambda item: names.get(item["node_id"], "").lower(),
            )
            racks = [item for item in catalog if item["kind"] == "rack"]
            prefix = (
                f"{self._system_names.get(system_id, '')}: " if labelled else ""
            )
            for room in rooms:
                room_id = room["node_id"]
                room_name = names.get(room_id) or tr(self.language, "room")
                self.location_combo.addItem(
                    f"{prefix}{room_name}", ("room", room_id, None)
                )
                for rack in racks:
                    if rack["parent_id"] != room_id:
                        continue
                    rack_name = names.get(rack["node_id"]) or tr(self.language, "rack")
                    self.location_combo.addItem(
                        f"    {prefix}{rack_name}",
                        ("rack", room_id, rack["node_id"]),
                    )
            for rack in racks:
                if any(room["node_id"] == rack["parent_id"] for room in rooms):
                    continue
                rack_name = names.get(rack["node_id"]) or tr(self.language, "rack")
                self.location_combo.addItem(
                    f"    {prefix}{rack_name}",
                    ("rack", None, rack["node_id"]),
                )

        for index in range(self.location_combo.count()):
            if self.location_combo.itemData(index) == previous:
                self.location_combo.setCurrentIndex(index)
                break
        self.location_combo.blockSignals(False)

    def _location_changed(self) -> None:
        self._reload_table()

    def _location_target(self) -> str | None:
        current = self._current or {}
        if current.get("node_kind") in ("chassis", "segment"):
            return current.get("node_id")
        row = self._selected_row()
        if row is not None and row.get("kind") == "chassis":
            node = self._node_for_address(row.get("address"))
            return node["node_id"] if node else None
        return None

    def _node_for_address(self, address: str | None):
        nodes = self._nodes_by_system.get(self._system_id or "", {})
        for node in nodes.values():
            if node["address"] == (address or ""):
                return node
        return None

    def _rooms_for(self, system_id: str) -> list[sqlite3.Row]:
        return [
            item
            for item in self._catalog_by_system.get(system_id, ())
            if item["kind"] == "room"
        ]

    def _racks_for(self, system_id: str, room_id: str | None) -> list[sqlite3.Row]:
        return [
            item
            for item in self._catalog_by_system.get(system_id, ())
            if item["kind"] == "rack"
            and (room_id is None or item["room_id"] == room_id)
        ]

    def _refresh_location_editors(self) -> None:
        system_id = self._system_id or ""
        target = self._location_target()
        enabled = target is not None
        self.room_combo.setEnabled(enabled)
        self.rack_combo.setEnabled(enabled)
        self.btn_save_location.setEnabled(enabled)
        if not enabled:
            self.room_combo.blockSignals(True)
            self.room_combo.clear()
            self.room_combo.blockSignals(False)
            self.rack_combo.blockSignals(True)
            self.rack_combo.clear()
            self.rack_combo.blockSignals(False)
            return

        locations = self._locations_by_system.get(system_id, {})
        rack_id = locations.get(target)
        rack = self._node_for_id(rack_id)
        room_id = rack["parent_id"] if rack is not None else None

        self.room_combo.blockSignals(True)
        self.room_combo.clear()
        self.room_combo.addItem(tr(self.language, "no_location"), None)
        for room in self._rooms_for(system_id):
            self.room_combo.addItem(
                self._names.get(room["node_id"]) or tr(self.language, "room"),
                room["node_id"],
            )
        index = self.room_combo.findData(room_id)
        self.room_combo.setCurrentIndex(index if index >= 0 else 0)
        self.room_combo.blockSignals(False)

        self._populate_racks(system_id, self.room_combo.currentData(), rack_id)

    def _node_for_id(self, node_id: str | None):
        if not node_id:
            return None
        return self._nodes_by_system.get(self._system_id or "", {}).get(node_id)

    def _populate_racks(
        self, system_id: str, room_id: str | None, selected: str | None
    ) -> None:
        self.rack_combo.blockSignals(True)
        self.rack_combo.clear()
        self.rack_combo.addItem(tr(self.language, "no_location"), None)
        for rack in self._racks_for(system_id, room_id):
            self.rack_combo.addItem(
                self._names.get(rack["node_id"]) or tr(self.language, "rack"),
                rack["node_id"],
            )
        index = self.rack_combo.findData(selected)
        self.rack_combo.setCurrentIndex(index if index >= 0 else 0)
        self.rack_combo.blockSignals(False)

    def _room_changed(self) -> None:
        self._populate_racks(
            self._system_id or "", self.room_combo.currentData(), None
        )

    def save_location(self) -> None:
        target = self._location_target()
        if target is None:
            return
        clock = self._clock()
        set_node_location(
            self.conn,
            node_id=target,
            rack_id=self.rack_combo.currentData(),
            station_id=self.settings.station_id,
            hlc=clock.now(),
            created_at=int(time.time() * 1000),
            author=self.settings.station_name,
        )
        self.refresh()

    def show_diff(self) -> None:
        if not self._system_id:
            QMessageBox.information(
                self, tr(self.language, "diff_title"), tr(self.language, "select_system")
            )
            return
        _, _, entries = diff_last_scans(self.conn, self._system_id)
        scan_id = latest_scan_id(self.conn, self._system_id)
        events = (
            redundancy_events(self.conn, self._system_id, scan_id) if scan_id else []
        )
        DiffDialog(self.language, entries, events=events, parent=self).exec()

    def start_scan(self) -> None:
        if self._thread is not None:
            return
        if not self._checked_system_ids():
            QMessageBox.information(
                self,
                tr(self.language, "scan_title"),
                tr(self.language, "no_checked_systems"),
            )
            return

        targets, missing = self._scan_targets()
        if not targets:
            QMessageBox.warning(
                self,
                tr(self.language, "scan_title"),
                tr(self.language, "no_entry_points"),
            )
            return

        dialog = ScanDialog(
            self.language, targets, missing=missing, parent=self
        )
        if dialog.exec() != ScanDialog.DialogCode.Accepted:
            return
        max_slots = dialog.max_slots()

        self.action_scan.setEnabled(False)
        self.status_label.setText(tr(self.language, "scan_running"))
        self._thread = QThread(self)
        self._worker = ScanWorker(self.settings, targets, max_slots)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self.status_label.setText)
        self._worker.finished.connect(self._scan_finished)
        self._worker.failed.connect(self._scan_failed)
        self._worker.finished.connect(self._thread.quit)
        self._worker.failed.connect(self._thread.quit)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.finished.connect(self._clear_thread)
        self._thread.start()

    def _scan_targets(self) -> tuple[list[tuple[str, str, str]], list[str]]:
        checked = set(self._checked_system_ids())
        targets: list[tuple[str, str, str]] = []
        missing: list[str] = []
        for summary in self._systems:
            if summary.system_id not in checked:
                continue
            entry = (summary.entry_point or "").strip()
            if entry:
                targets.append((summary.system_id, summary.name, entry))
            else:
                missing.append(summary.name)
        return targets, missing

    def _clear_thread(self) -> None:
        thread = self._thread
        self._thread = None
        self._worker = None
        if thread is not None:
            thread.deleteLater()
        self.action_scan.setEnabled(True)

    def _scan_finished(self, summary: dict) -> None:
        systems = summary.get("systems") or []
        if len(systems) == 1:
            self._system_id = systems[0].get("system_id") or self._system_id
        self._node_prefix = ""
        self.refresh()
        scanned = summary.get("scanned", len(systems))
        requested = summary.get("requested", scanned)
        self.status_label.setText(
            f"{tr(self.language, 'scan_done')}: "
            f"{tr(self.language, 'scan_systems_done')} {scanned}/{requested} "
            f"({summary.get('observations', 0)} obs)"
        )
        failed = summary.get("failed") or []
        if failed:
            QMessageBox.warning(
                self,
                tr(self.language, "scan_failed_systems"),
                "\n".join(failed),
            )

    def _scan_failed(self, message: str) -> None:
        self.status_label.setText(tr(self.language, "status_ready"))
        if message == "pycomm3":
            message = tr(self.language, "pycomm3_missing")
        QMessageBox.critical(self, tr(self.language, "scan_failed"), message)


    def _chassis_text(self, system_id: str, address: str) -> str:
        chassis = self._chassis.get(system_id, {}).get(address)
        if chassis is None:
            return address or tr(self.language, "unknown")
        parts: list[str] = []
        if chassis["size"]:
            parts.append(f"{chassis['size']} {tr(self.language, 'slots')}")
        if chassis["serial"]:
            parts.append(f"S/N {chassis['serial']}")
        if chassis["major_rev"] is not None and chassis["minor_rev"] is not None:
            parts.append(f"rev {chassis['major_rev']}.{chassis['minor_rev']}")
        if not parts:
            return address or tr(self.language, "unknown")
        text = " · ".join(parts)
        node = self._node_for_address(address) if system_id == self._system_id else None
        rack_id = (
            self._locations_by_system.get(system_id, {}).get(node["node_id"])
            if node is not None
            else None
        )
        if rack_id:
            rack = self._node_for_id(rack_id)
            room_id = rack["parent_id"] if rack is not None else None
            label = " / ".join(
                part
                for part in (
                    self._names.get(room_id, "") if room_id else "",
                    self._names.get(rack_id, ""),
                )
                if part
            )
            if label:
                text = f"{text} · {label}"
        return f"{address}: {text}" if address else text


def _unknown(language: str) -> str:
    return tr(language, "unknown")
