"""Main window: tree on the left, composition table and detail on the right."""

from __future__ import annotations

import sqlite3
import time
from collections import defaultdict

from PyQt6.QtCore import Qt, QThread
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QGroupBox,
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
    QTextEdit,
    QToolBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from irt.config import Settings
from irt.db.clock import load_clock
from irt.db.diff import diff_last_scans
from irt.db.projections import rebuild
from irt.db.queries import (
    chassis_by_address,
    container_bindings,
    container_path,
    containers,
    device_comments,
    display_composition,
    inventory,
    list_systems,
    node_names,
    set_declared_value,
    system_nodes,
)
from irt.db.repo import bind_node, create_container
from irt.ui.dialogs import DiffDialog, MoveDialog, ScanDialog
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
        self.action_rack = self.toolbar.addAction("", self.add_rack)
        self.action_panel = self.toolbar.addAction("", self.add_panel)
        self.action_move = self.toolbar.addAction("", self.move_selected)
        self.toolbar.addSeparator()

        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.proxy.set_search)
        self.toolbar.addWidget(self.search)

        self.lang_combo = QComboBox()
        for code, label in LANGUAGES.items():
            self.lang_combo.addItem(label, code)
        self.lang_combo.currentIndexChanged.connect(self._language_changed)
        self.toolbar.addWidget(self.lang_combo)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(2)
        self.tree.setUniformRowHeights(True)
        self.tree.itemSelectionChanged.connect(self._tree_selection_changed)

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

        buttons = QHBoxLayout()
        buttons.addWidget(self.btn_rename)
        buttons.addWidget(self.btn_comment)
        buttons.addStretch(1)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.addWidget(self.table, 3)
        self.detail_box = QGroupBox()
        detail_layout = QVBoxLayout(self.detail_box)
        detail_layout.addWidget(self.detail, 1)
        detail_layout.addLayout(buttons)
        right_layout.addWidget(self.detail_box, 1)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self.tree)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        self.setCentralWidget(splitter)

        self.status_label = QLabel()
        self.statusBar().addWidget(self.status_label)

    # -- language -----------------------------------------------------------
    def _apply_language(self) -> None:
        tr_ = lambda key: tr(self.language, key)  # noqa: E731
        self.setWindowTitle(tr_("app_title"))
        self.action_refresh.setText(tr_("refresh"))
        self.action_scan.setText(tr_("scan"))
        self.action_diff.setText(tr_("diff"))
        self.action_rack.setText(tr_("add_rack"))
        self.action_panel.setText(tr_("add_panel"))
        self.action_move.setText(tr_("move_node"))
        self.search.setPlaceholderText(tr_("search"))
        self.tree.setHeaderLabels([tr_("node"), tr_("info")])
        self.detail_box.setTitle(tr_("detail"))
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
        rebuild(self.conn)
        systems = list_systems(self.conn)
        names = node_names(self.conn)
        comments = device_comments(self.conn)
        self._names = names
        self._comments = comments
        self._system_names = {summary.system_id: summary.name for summary in systems}
        self._nodes_by_system = {}
        self._bindings_by_system = {}
        self._container_labels = {}
        for summary in systems:
            nodes = system_nodes(self.conn, summary.system_id)
            self._nodes_by_system[summary.system_id] = {
                node["node_id"]: node for node in nodes
            }
            self._bindings_by_system[summary.system_id] = container_bindings(
                self.conn, summary.system_id
            )
            for container in containers(self.conn, summary.system_id):
                label = container_path(self.conn, container["node_id"])
                if label:
                    self._container_labels[container["node_id"]] = label
        self._chassis = {
            summary.system_id: chassis_by_address(self.conn, summary.system_id)
            for summary in systems
        }

        previous_system = self._system_id
        self.tree.blockSignals(True)
        self.tree.clear()
        for summary in systems:
            top = QTreeWidgetItem([summary.name, summary.entry_point or ""])
            top.setData(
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
            self.tree.addTopLevelItem(top)
            composition = {
                row["address"]: row
                for row in display_composition(inventory(self.conn, summary.system_id))
            }
            self._fill_children(top, summary.system_id, names, composition)
            top.setExpanded(True)
        self.tree.blockSignals(False)
        self.status_label.setText(
            f"{tr(self.language, 'systems')}: {len(systems)}   "
            f"{tr(self.language, 'devices')}: {sum(item.devices for item in systems)}"
        )

        self._restore_selection(previous_system)
        self._reload_table()
        self._update_detail()

    def _fill_children(
        self,
        parent_item: QTreeWidgetItem,
        system_id: str,
        names: dict,
        composition: dict,
    ) -> None:
        nodes = system_nodes(self.conn, system_id)
        bindings = self._bindings_by_system.get(system_id, {})
        by_parent: dict[str | None, list[sqlite3.Row]] = defaultdict(list)
        for node in nodes:
            parent = node["parent_id"]
            if node["kind"] in ("chassis", "segment") and node["node_id"] in bindings:
                parent = bindings[node["node_id"]]
            by_parent[parent].append(node)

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
        return self._with_containers(rows, self._system_id)

    def _with_containers(self, rows: list[dict], system_id: str) -> list[dict]:
        nodes = self._nodes_by_system.get(system_id, {})
        bindings = self._bindings_by_system.get(system_id, {})
        by_address = {node["address"]: node for node in nodes.values()}
        for row in rows:
            node_id = row.get("node_id")
            if not node_id:
                node = by_address.get(row.get("address"))
                node_id = node["node_id"] if node else None
            container_id = None
            seen: set[str] = set()
            while node_id and node_id not in seen:
                seen.add(node_id)
                node = nodes.get(node_id)
                if node is None:
                    break
                if node["kind"] in ("chassis", "segment"):
                    if node_id in bindings:
                        container_id = bindings[node_id]
                    break
                node_id = node["parent_id"]
            row["container"] = (
                self._container_labels.get(container_id, "") if container_id else ""
            )
        return rows

    def _reload_table(self) -> None:
        exact = self._current is not None and self._current.get("node_kind") == "slot"
        self.model.system_name = self._system_names.get(self._system_id or "", "")
        self.model.set_rows(self._composition(), self._node_prefix, exact=exact)
        self.table.resizeColumnsToContents()
        header = self.table.horizontalHeader()
        for index in range(self.model.columnCount()):
            header.setSectionResizeMode(index, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(
            COLUMNS.index("model"), QHeaderView.ResizeMode.Stretch
        )

    def _restore_selection(self, system_id: str | None) -> None:
        target = None
        for index in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(index)
            data = item.data(0, Qt.ItemDataRole.UserRole) or {}
            if system_id and data.get("system_id") == system_id:
                target = item
                break
            if target is None:
                target = item
        if target is not None:
            self.tree.setCurrentItem(target)

    # -- selection ----------------------------------------------------------
    def _tree_selection_changed(self) -> None:
        items = self.tree.selectedItems()
        if not items:
            return
        data = items[0].data(0, Qt.ItemDataRole.UserRole) or {}
        self._current = data
        self._system_id = data.get("system_id")
        self._node_prefix = "" if data.get("kind") == "system" else (data.get("address") or "")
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
        row = self._selected_row()
        self.btn_comment.setEnabled(row is not None and bool(row.get("device_id")))
        self.btn_rename.setEnabled(self._current is not None)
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
        if entity_type == "node":
            current = self._names.get(entity_id, "")
        elif entity_type == "system":
            for index in range(self.tree.topLevelItemCount()):
                item = self.tree.topLevelItem(index)
                data = item.data(0, Qt.ItemDataRole.UserRole) or {}
                if data.get("system_id") == entity_id:
                    current = item.text(0)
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

    def _location(self, node: dict) -> str:
        return f"{tr(self.language, 'address')}: {node.get('address') or ''}"

    def add_rack(self) -> None:
        if not self._system_id:
            QMessageBox.information(
                self, tr(self.language, "add_rack"), tr(self.language, "need_system")
            )
            return
        name, ok = QInputDialog.getText(
            self, tr(self.language, "add_rack"), tr(self.language, "container_name")
        )
        if not ok or not name.strip():
            return
        clock = self._clock()
        create_container(
            self.conn,
            system_id=self._system_id,
            kind="rack",
            name=name.strip(),
            parent_id=None,
            station_id=self.settings.station_id,
            hlc=clock.now(),
            created_at=int(time.time() * 1000),
            author=self.settings.station_name,
        )
        self.refresh()

    def add_panel(self) -> None:
        if not self._system_id:
            QMessageBox.information(
                self, tr(self.language, "add_panel"), tr(self.language, "need_system")
            )
            return
        racks = [
            item
            for item in containers(self.conn, self._system_id)
            if item["kind"] == "rack"
        ]
        if not racks:
            QMessageBox.information(
                self, tr(self.language, "add_panel"), tr(self.language, "need_rack")
            )
            return
        current = self._current or {}
        rack_id = None
        if current.get("node_kind") == "rack":
            rack_id = current["node_id"]
        elif current.get("node_kind") == "panel":
            parent_id = self._nodes_by_system[self._system_id].get(
                current["node_id"], {}
            )
            rack_id = parent_id["parent_id"] if parent_id else None
        rack_id = rack_id or racks[0]["node_id"]

        name, ok = QInputDialog.getText(
            self, tr(self.language, "add_panel"), tr(self.language, "container_name")
        )
        if not ok or not name.strip():
            return
        clock = self._clock()
        create_container(
            self.conn,
            system_id=self._system_id,
            kind="panel",
            name=name.strip(),
            parent_id=rack_id,
            station_id=self.settings.station_id,
            hlc=clock.now(),
            created_at=int(time.time() * 1000),
            author=self.settings.station_name,
        )
        self.refresh()

    def move_selected(self) -> None:
        current = self._current or {}
        if current.get("node_kind") not in ("chassis", "segment"):
            QMessageBox.information(
                self, tr(self.language, "move_node"), tr(self.language, "need_chassis")
            )
            return
        system_id = current.get("system_id")
        options: list[tuple[str | None, str]] = [
            (None, tr(self.language, "no_container"))
        ]
        for item in containers(self.conn, system_id):
            options.append(
                (item["node_id"], self._container_labels.get(item["node_id"], ""))
            )
        current_container = self._bindings_by_system.get(system_id, {}).get(
            current["node_id"]
        )
        dialog = MoveDialog(
            self.language, options, current=current_container, parent=self
        )
        if dialog.exec() != MoveDialog.DialogCode.Accepted:
            return
        clock = self._clock()
        bind_node(
            self.conn,
            node_id=current["node_id"],
            container_id=dialog.value(),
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
        DiffDialog(self.language, entries, parent=self).exec()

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
        return f"{address}: {text}" if address else text


def _unknown(language: str) -> str:
    return tr(language, "unknown")
