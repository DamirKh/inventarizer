"""Main window: tree on the left, composition table and detail on the right."""

from __future__ import annotations

import sqlite3
import time
from collections import defaultdict

from PyQt6.QtCore import Qt, QThread
from PyQt6.QtWidgets import (
    QAbstractItemView,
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

        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSortingEnabled(True)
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
        splitter.addWidget(self.tree_tabs)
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
            data = item.data(0, Qt.ItemDataRole.UserRole) or {}
            if self._system_id and data.get("system_id") == self._system_id:
                target = item
                break
        if target is None and tree.topLevelItemCount():
            target = tree.topLevelItem(0)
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
        for tree in (self.tree, self.tree_composition):
            tree.setHeaderLabels([tr_("node"), tr_("info")])
        self.tree_tabs.setTabText(0, tr_("structure"))
        self.tree_tabs.setTabText(1, tr_("composition"))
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
        for summary in systems:
            top = self._system_item(summary)
            self.tree.addTopLevelItem(top)
            composition = {
                row["address"]: row
                for row in display_composition(inventory(self.conn, summary.system_id))
            }
            self._fill_children(top, summary.system_id, names, composition)
            top.setExpanded(True)

            composition_top = self._system_item(summary)
            self.tree_composition.addTopLevelItem(composition_top)
            self._fill_composition(composition_top, summary.system_id, names)
            composition_top.setExpanded(True)
        for tree in (self.tree, self.tree_composition):
            tree.blockSignals(False)

        self.status_label.setText(
            f"{tr(self.language, 'systems')}: {len(systems)}   "
            f"{tr(self.language, 'devices')}: {sum(item.devices for item in systems)}"
        )

        self._restore_selection(previous_system)
        if self._active_tree().selectedItems():
            self._apply_selection(self._active_tree())
        else:
            self._rebuild_location_filter()
            self._reload_table()
            self._update_detail()

    def _system_item(self, summary) -> QTreeWidgetItem:
        item = QTreeWidgetItem([summary.name, summary.entry_point or ""])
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
        if self._system_id is None:
            return []
        rows = display_composition(inventory(self.conn, self._system_id))
        rows = self._with_locations(rows, self._system_id)
        return self._filter_locations(rows)

    def _with_locations(self, rows: list[dict], system_id: str) -> list[dict]:
        nodes = self._nodes_by_system.get(system_id, {})
        locations = self._locations_by_system.get(system_id, {})
        catalog = {
            item["node_id"]: item
            for item in self._catalog_by_system.get(system_id, ())
        }
        by_address = {node["address"]: node for node in nodes.values()}
        for row in rows:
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
        self.table.resizeColumnsToContents()
        header = self.table.horizontalHeader()
        for index in range(self.model.columnCount()):
            header.setSectionResizeMode(index, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(
            COLUMNS.index("model"), QHeaderView.ResizeMode.Stretch
        )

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
        self.table.resizeColumnsToContents()
        header = self.table.horizontalHeader()
        for index in range(self.model.columnCount()):
            header.setSectionResizeMode(index, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(
            COLUMNS.index("model"), QHeaderView.ResizeMode.Stretch
        )

    def _restore_selection(self, system_id: str | None) -> None:
        for tree in (self.tree, self.tree_composition):
            target = None
            for index in range(tree.topLevelItemCount()):
                item = tree.topLevelItem(index)
                data = item.data(0, Qt.ItemDataRole.UserRole) or {}
                if system_id and data.get("system_id") == system_id:
                    target = item
                    break
                if target is None:
                    target = item
            if target is not None:
                tree.blockSignals(True)
                tree.setCurrentItem(target)
                tree.blockSignals(False)

    # -- selection ----------------------------------------------------------
    def _tree_selection_changed(self) -> None:
        tree = self.sender() if isinstance(self.sender(), QTreeWidget) else None
        self._apply_selection(tree or self._active_tree())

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
        catalog = self._catalog_by_system.get(self._system_id or "", ())
        names = self._names
        rooms = sorted(
            (item for item in catalog if item["kind"] == "room"),
            key=lambda item: names.get(item["node_id"], "").lower(),
        )
        racks = [item for item in catalog if item["kind"] == "rack"]
        previous = self.location_combo.currentData() or ("all", None, None)

        self.location_combo.blockSignals(True)
        self.location_combo.clear()
        self.location_combo.addItem(
            tr(self.language, "all_locations"), ("all", None, None)
        )
        for room in rooms:
            room_id = room["node_id"]
            room_name = names.get(room_id) or tr(self.language, "room")
            self.location_combo.addItem(room_name, ("room", room_id, None))
            for rack in racks:
                if rack["parent_id"] != room_id:
                    continue
                rack_name = names.get(rack["node_id"]) or tr(self.language, "rack")
                self.location_combo.addItem(
                    f"    {rack_name}", ("rack", room_id, rack["node_id"])
                )
        for rack in racks:
            if any(room["node_id"] == rack["parent_id"] for room in rooms):
                continue
            rack_name = names.get(rack["node_id"]) or tr(self.language, "rack")
            self.location_combo.addItem(
                f"    {rack_name}", ("rack", None, rack["node_id"])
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
        current = self._current or {}
        summary = next(
            (item for item in list_systems(self.conn) if item.system_id == self._system_id),
            None,
        )
        dialog = ScanDialog(
            self.language,
            system_name=summary.name if summary else "",
            entry_point=summary.entry_point if summary else "",
            parent=self,
        )
        if dialog.exec() != ScanDialog.DialogCode.Accepted:
            return
        system_name, entry, max_slots = dialog.values()
        if not system_name or not entry:
            QMessageBox.warning(
                self, tr(self.language, "error"), tr(self.language, "entry_point")
            )
            return
        _ = current

        self.action_scan.setEnabled(False)
        self.status_label.setText(tr(self.language, "scan_running"))
        self._thread = QThread(self)
        self._worker = ScanWorker(self.settings, system_name, entry, max_slots)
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

    def _clear_thread(self) -> None:
        thread = self._thread
        self._thread = None
        self._worker = None
        if thread is not None:
            thread.deleteLater()
        self.action_scan.setEnabled(True)

    def _scan_finished(self, summary: dict) -> None:
        self.status_label.setText(
            f"{tr(self.language, 'scan_done')}: {summary.get('status')} "
            f"({summary.get('observations')} obs)"
        )
        self._system_id = summary.get("system_id") or self._system_id
        self._node_prefix = ""
        self.refresh()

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
