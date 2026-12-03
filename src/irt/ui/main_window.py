"""Main window: tree on the left, composition table and detail on the right."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import defaultdict

from PyQt6.QtCore import Qt, QThread, QTimer
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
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
    chassis_by_serial,
    device_comments,
    display_composition,
    inventory,
    list_systems,
    location_catalog,
    node_locations,
    node_names,
    redundancy_candidates,
    redundancy_groups,
    set_declared_value,
    system_nodes,
)
from irt.db.repo import ensure_system_named, find_system_by_name, set_node_location
from irt.db.topology import redundancy_events
from irt.domain.hardware import is_flex_adapter, is_virtual_backplane
from irt.domain.ids import new_id
from irt.ui.busy import busy
from irt.ui.dialogs import AddSystemDialog, DiffDialog, ScanDialog
from irt.ui.filters import (
    EMPTY_FILTER,
    NOT_EMPTY_FILTER,
    ColumnFilterBar,
)
from irt.ui.i18n import LANGUAGES, tr
from irt.ui.model import COLUMNS, ColumnFilterProxy, CompositionModel, chassis_container
from irt.ui.worker import ScanWorker

# Application-wide shortcuts. Alt+3..Alt+9 are reserved for future views.
SHORTCUT_TOGGLE_LEFT_PANEL = "Alt+1"
SHORTCUT_RESET_TABLE_FILTERS = "Alt+0"
SHORTCUT_PHYSICAL_ORDER = "Alt+2"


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
        self._suppressed_filter_item: QTreeWidgetItem | None = None
        self._location_system = ""
        self._left_panel_width: int | None = None
        self.physical_order = False
        self._unnamed_chassis = 0

        self.model = CompositionModel(self.language)
        self.proxy = ColumnFilterProxy(self)
        self.proxy.setSourceModel(self.model)

        self._build_ui()
        self._install_shortcuts()
        self._apply_language()
        self.refresh()

    # -- ui construction ----------------------------------------------------
    def _build_ui(self) -> None:
        self.toolbar = QToolBar()
        self.addToolBar(self.toolbar)

        self.action_refresh = self.toolbar.addAction("", self.refresh)
        self.action_add_system = self.toolbar.addAction("", self.add_system)
        self.action_scan = self.toolbar.addAction("", self.start_scan)
        self.action_diff = self.toolbar.addAction("", self.show_diff)
        self.toolbar.addSeparator()
        self.action_locations = self.toolbar.addAction("", self.manage_locations)
        self.action_redundancy = self.toolbar.addAction("", self.configure_redundancy)
        self.action_by_chassis = self.toolbar.addAction("", self.toggle_physical_order)
        self.action_by_chassis.setCheckable(True)
        self.action_by_chassis.setShortcut(QKeySequence(SHORTCUT_PHYSICAL_ORDER))
        self.toolbar.addSeparator()

        spacer = QWidget()
        spacer.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.toolbar.addWidget(spacer)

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

        self.left_panel = QWidget()
        left_layout = QVBoxLayout(self.left_panel)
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
        self.table.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self.table.customContextMenuRequested.connect(self._table_context_menu)
        self.table.selectionModel().selectionChanged.connect(self._table_selection_changed)

        self.filter_bar = ColumnFilterBar(COLUMNS, self.language)
        self.filter_bar.attach(self.table)
        self.filter_bar.changed.connect(self._filters_changed)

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
        right_layout.addWidget(self.filter_bar)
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

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.addWidget(self.left_panel)
        self.splitter.addWidget(right)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 3)
        self.setCentralWidget(self.splitter)

        self.status_label = QLabel()
        self.statusBar().addWidget(self.status_label)

    def _install_shortcuts(self) -> None:
        self.shortcut_toggle_left_panel = QShortcut(
            QKeySequence(SHORTCUT_TOGGLE_LEFT_PANEL), self
        )
        self.shortcut_toggle_left_panel.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.shortcut_toggle_left_panel.activated.connect(self.toggle_left_panel)

        self.shortcut_reset_table_filters = QShortcut(
            QKeySequence(SHORTCUT_RESET_TABLE_FILTERS), self
        )
        self.shortcut_reset_table_filters.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.shortcut_reset_table_filters.activated.connect(self.reset_table_filters)

    def toggle_left_panel(self) -> None:
        """Show or hide the tree panel, preserving its splitter width."""
        if self.left_panel.isHidden():
            self.left_panel.show()
            sizes = self.splitter.sizes()
            total = sum(sizes) or self.splitter.width() or 800
            width = self._left_panel_width or max(1, total // 4)
            width = min(max(1, width), max(1, total - 1))
            self.splitter.setSizes([width, max(1, total - width)])
            return

        sizes = self.splitter.sizes()
        if sizes and sizes[0] > 0:
            self._left_panel_width = sizes[0]
        focus = QApplication.focusWidget()
        focus_was_in_panel = focus is not None and self.left_panel.isAncestorOf(
            focus
        )
        self.left_panel.hide()
        if focus_was_in_panel:
            self.table.setFocus()

    def reset_table_filters(self) -> None:
        """Clear the column filters."""
        self.filter_bar.clear_filters()

    def _make_tree(self) -> QTreeWidget:
        tree = QTreeWidget()
        tree.setColumnCount(2)
        tree.setUniformRowHeights(True)
        tree.itemSelectionChanged.connect(self._tree_selection_changed)
        tree.itemChanged.connect(self._tree_item_changed)
        tree.itemClicked.connect(self._tree_item_clicked)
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
        self.action_add_system.setText(tr_("add_system"))
        self.action_scan.setText(tr_("scan"))
        self.action_diff.setText(tr_("diff"))
        self.action_locations.setText(tr_("locations"))
        self.action_redundancy.setText(tr_("redundancy_setup"))
        self.action_by_chassis.setText(tr_("by_chassis"))
        self.btn_save_location.setText(tr_("save_location"))
        self.system_filter.setPlaceholderText(tr_("system_filter"))
        self.filter_bar.set_language(self.language)
        self.filter_bar.reset_button.setToolTip(
            f"{tr_('reset_table_filters')} ({SHORTCUT_RESET_TABLE_FILTERS})"
        )
        self.tree_tabs.setToolTip(
            f"{tr_('tree_panel')} ({SHORTCUT_TOGGLE_LEFT_PANEL})"
        )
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

        self._restore_selection(previous_system)
        self._apply_system_filter(apply_selection=False)
        self._reload_table()
        if self._active_tree().selectedItems():
            self._apply_selection(self._active_tree())
        else:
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
            label = chassis["name"] if chassis is not None else ""
            label = label or names.get(node["node_id"])
            if not label:
                label = tr(self.language, "chassis")
                if node["address"]:
                    label = f"{label} {chassis_container(node['address'])}"
            item = QTreeWidgetItem(
                [
                    label,
                    self._chassis_text(
                        system_id, node["address"], include_path=False
                    ),
                ]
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

        virtual = {
            row.get("address") or ""
            for row in composition.values()
            if self._is_virtual_adapter(row)
        }
        flex = {
            row.get("address") or ""
            for row in composition.values()
            if self._is_flex_adapter(row)
        }

        def add(parent: QTreeWidgetItem, parent_id: str | None, depth: int) -> None:
            if depth > 8:
                return
            for node in sorted(by_parent.get(parent_id, []), key=lambda item: item["address"]):
                if node["kind"] == "slot":
                    parent_address = self._slot_parent(node["address"])
                    row = composition.get(node["address"])
                    if parent_address in virtual:
                        if row is None or row.get("observed_kind") != "present":
                            continue
                    elif parent_address in flex and (
                        row is None or row.get("observed_kind") == "empty"
                    ):
                        continue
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

    def _adapter_attrs(self, row: dict) -> dict:
        try:
            attrs = json.loads(row.get("attrs_json") or "{}")
        except json.JSONDecodeError:
            return {}
        return attrs if isinstance(attrs, dict) else {}

    def _is_virtual_adapter(self, row: dict) -> bool:
        attrs = self._adapter_attrs(row)
        return is_virtual_backplane(
            attrs.get("product_code"), attrs.get("product_name")
        )

    def _is_flex_adapter(self, row: dict) -> bool:
        attrs = self._adapter_attrs(row)
        return is_flex_adapter(
            attrs.get("product_code"), attrs.get("product_name")
        )

    def _slot_parent(self, address: str) -> str | None:
        parts = address.split("/")
        if len(parts) >= 2 and parts[-2] == "bp" and parts[-1].isdigit():
            return "/".join(parts[:-2])
        return None

    def _node_label(self, node: sqlite3.Row, names: dict) -> str:
        if node["kind"] in ("chassis", "segment"):
            chassis = self._chassis.get(node["system_id"], {}).get(node["address"])
            if chassis is not None and chassis["name"]:
                return chassis["name"]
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
        for summary in self._systems:
            rows.extend(self._rows_by_system.get(summary.system_id, ()))
        return rows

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
            row["system_id"] = system_id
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

    def _reload_table(self) -> None:
        self.model.system_name = self._system_names.get(self._system_id or "", "")
        rows = self._annotate_chassis(self._composition())
        self._unnamed_chassis = sum(
            1
            for row in rows
            if row.get("kind") == "chassis" and not row.get("name")
        )
        if self.physical_order:
            rows.sort(key=self._physical_sort_key)
        self.model.set_rows(rows)
        self._fit_columns(rows)
        header = self.table.horizontalHeader()
        for index in range(self.model.columnCount()):
            header.setSectionResizeMode(index, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(
            COLUMNS.index("model"), QHeaderView.ResizeMode.Stretch
        )
        self._update_status()

    def toggle_physical_order(self, checked: bool | None = None) -> None:
        """Group the table by logical chassis, then by slot."""
        if checked is None:
            checked = self.action_by_chassis.isChecked()
        self.physical_order = bool(checked)
        self.table.setSortingEnabled(False)
        self.proxy.sort(-1)
        self.table.horizontalHeader().setSortIndicator(
            -1, Qt.SortOrder.AscendingOrder
        )
        self.table.setSortingEnabled(not self.physical_order)
        self._reload_table()

    def _annotate_chassis(self, rows: list[dict]) -> list[dict]:
        by_system: dict[str, dict[str, dict]] = {}
        for row in rows:
            if row.get("kind") == "chassis":
                by_system.setdefault(row.get("system_id") or "", {})[
                    row.get("address") or ""
                ] = row
        for row in rows:
            row["chassis"] = ""
            row["_physical_key"] = self._orphan_key(row)
            if row.get("kind") == "chassis":
                row["_physical_key"] = self._chassis_row_key(row)
                continue
            parent = self._logical_parent(
                row.get("address") or "",
                by_system.get(row.get("system_id") or "", {}),
            )
            if parent is None:
                continue
            row["chassis"] = self._chassis_label(parent)
            row["_physical_key"] = self._module_key(row, parent)
        return rows

    def _chassis_row_key(self, row: dict) -> tuple:
        return (
            (row.get("system") or "").casefold(),
            *self._chassis_key(row),
            0,
            -1,
            (row.get("address") or "").casefold(),
            "",
            (row.get("serial") or "").casefold(),
        )

    def _logical_parent(
        self, address: str, chassis: dict[str, dict]
    ) -> dict | None:
        if not address:
            return None
        if address in chassis:
            return chassis[address]
        parts = address.split("/")
        if len(parts) >= 2 and parts[-2] == "bp" and parts[-1].isdigit():
            parent = "/".join(parts[:-2])
            return chassis.get(parent) or {"address": parent, "name": ""}
        return None

    def _chassis_label(self, chassis: dict) -> str:
        name = chassis.get("name") or ""
        if name:
            return name
        return chassis_container(chassis.get("address") or "")

    def _chassis_key(self, chassis: dict) -> tuple[int, str, str]:
        name = chassis.get("name") or ""
        if name:
            return (0, name.casefold(), chassis.get("address") or "")
        return (
            1,
            self._chassis_label(chassis).casefold(),
            chassis.get("address") or "",
        )

    def _module_key(self, row: dict, parent: dict) -> tuple:
        slot = row.get("slot")
        return (
            (row.get("system") or "").casefold(),
            *self._chassis_key(parent),
            1,
            slot if isinstance(slot, int) else 9999,
            (row.get("address") or "").casefold(),
            (row.get("model") or "").casefold(),
            (row.get("serial") or "").casefold(),
        )

    def _orphan_key(self, row: dict) -> tuple:
        return (
            (row.get("system") or "").casefold(),
            2,
            "",
            "",
            2 if row.get("kind") != "chassis" else 0,
            row.get("slot") if isinstance(row.get("slot"), int) else 9999,
            (row.get("address") or "").casefold(),
            (row.get("model") or "").casefold(),
            (row.get("serial") or "").casefold(),
        )

    def _physical_sort_key(self, row: dict) -> tuple:
        key = row.get("_physical_key")
        if key is not None:
            return key
        return self._orphan_key(row)

    def _fit_columns(self, rows: list[dict]) -> None:
        """Fit columns from a sample: resizing all 4000 rows is too slow."""
        header = self.table.horizontalHeader()
        metrics = self.table.fontMetrics()
        sample = min(len(rows), 300)
        name_column = COLUMNS.index("name")
        for column in range(self.model.columnCount()):
            title = self.model.headerData(column, Qt.Orientation.Horizontal) or ""
            width = metrics.horizontalAdvance(str(title)) + 24
            # Names exist only for a few chassis rows, so scan them all: a
            # sample of the first rows usually misses the chassis in big systems.
            limit = len(rows) if column == name_column else sample
            for row in range(limit):
                value = self.model.data(self.model.index(row, column)) or ""
                width = max(width, metrics.horizontalAdvance(str(value)) + 16)
            header.resizeSection(column, min(width, 360))

    def _restore_selection(self, system_id: str | None) -> None:
        for tree in (self.tree, self.tree_composition):
            target = None
            for index in range(tree.topLevelItemCount()):
                item = tree.topLevelItem(index)
                data = item.data(0, Qt.ItemDataRole.UserRole) or {}
                if system_id and data.get("system_id") == system_id:
                    target = item
                    break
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
        checked = len(self._checked_system_ids())
        devices = sum(summary.devices for summary in self._systems)
        shown = self.proxy.rowCount()
        total = self.model.rowCount()
        text = (
            f"{tr(self.language, 'systems')}: {len(self._systems)} "
            f"({tr(self.language, 'for_scan')} {checked})   "
            f"{tr(self.language, 'devices')}: {devices}   "
            f"{tr(self.language, 'shown')}: {shown}/{total}"
        )
        if self._unnamed_chassis:
            text += (
                f"   {tr(self.language, 'unnamed_chassis')}: "
                f"{self._unnamed_chassis}"
            )
        self.status_label.setText(text)

    def _filters_changed(self) -> None:
        self.proxy.set_column_filters(self.filter_bar.filters())
        self._update_status()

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
        self._update_status()

    def _set_system_checked(self, system_id: str, checked: bool) -> None:
        if checked:
            self._unchecked.discard(system_id)
        else:
            self._unchecked.add(system_id)
        self._save_unchecked()
        self._sync_checkboxes()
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
        # The checkbox click must not also add a table filter.
        self._suppressed_filter_item = item
        QTimer.singleShot(0, self._clear_suppressed_filter)

    def _clear_suppressed_filter(self) -> None:
        self._suppressed_filter_item = None

    def _tree_item_clicked(self, item: QTreeWidgetItem, column: int) -> None:
        if item is self._suppressed_filter_item:
            self._suppressed_filter_item = None
            return
        data = item.data(0, Qt.ItemDataRole.UserRole) or {}
        if data.get("kind") == "system":
            self.filter_bar.add_token("system", item.text(0))
            return
        if data.get("node_kind") not in ("chassis", "segment"):
            return
        system_name = self._system_names.get(data.get("system_id"), "")
        if system_name:
            self.filter_bar.add_token("system", system_name)
        address = data.get("address") or ""
        self.filter_bar.add_token("address", chassis_container(address))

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
        self.table.clearSelection()
        self._update_detail()

    def _table_selection_changed(self) -> None:
        self._update_detail()

    def _table_context_menu(self, pos) -> None:
        index = self.table.indexAt(pos)
        if not index.isValid():
            return
        self.table.selectRow(index.row())
        source = self.proxy.mapToSource(index)
        row = self.model.row_at(source.row()) or {}
        column = COLUMNS[index.column()]
        value = self.model.data(source)
        text = "" if value is None else str(value)

        menu = QMenu(self)
        if text:
            menu.addAction(
                tr(self.language, "filter_by_value"),
                lambda: self.filter_bar.set_filter(column, text),
            )
        menu.addAction(
            tr(self.language, "filter_empty"),
            lambda: self.filter_bar.set_filter(column, EMPTY_FILTER),
        )
        menu.addAction(
            tr(self.language, "filter_not_empty"),
            lambda: self.filter_bar.set_filter(column, NOT_EMPTY_FILTER),
        )
        menu.addSeparator()
        menu.addAction(
            tr(self.language, "clear_column_filter"),
            lambda: self.filter_bar.clear_filter(column),
        )
        if row.get("kind") == "chassis":
            menu.addSeparator()
            menu.addAction(
                tr(self.language, "rename_chassis"),
                lambda: self._rename_chassis_row(row),
            )
            redundancy = menu.addMenu(tr(self.language, "redundancy_setup"))
            redundancy.addAction(
                tr(self.language, "redundancy_a"),
                lambda: self._assign_redundancy(row, "A"),
            )
            redundancy.addAction(
                tr(self.language, "redundancy_b"),
                lambda: self._assign_redundancy(row, "B"),
            )
            redundancy.addAction(
                tr(self.language, "redundancy_clear"),
                lambda: self._assign_redundancy(row, None),
            )
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _assign_redundancy(self, row: dict, position: str | None) -> None:
        device_id = row.get("device_id") or ""
        if not device_id:
            return
        system_id = row.get("system_id") or ""
        clock = load_clock(self.conn, self.settings.station_id)

        def declare(field: str, value: str, target: str = device_id) -> None:
            set_declared_value(
                self.conn,
                entity_type="device",
                entity_id=target,
                field=field,
                value=value,
                station_id=self.settings.station_id,
                clock=clock,
                author=self.settings.station_name,
            )

        if position is None:
            declare("redundancy_position", "")
            declare("redundancy_group", "")
            self.refresh()
            return

        others = [
            item
            for item in self._rows_by_system.get(system_id, [])
            if item.get("kind") == "chassis"
            and item.get("device_id") != device_id
        ]
        same = next(
            (item for item in others if item.get("redundancy_position") == position),
            None,
        )
        opposite = "B" if position == "A" else "A"
        partner = next(
            (item for item in others if item.get("redundancy_position") == opposite),
            None,
        )
        group = (partner or {}).get("redundancy_group") or new_id()
        default = row.get("device_name") or row.get("node_name") or row.get("serial") or ""
        text, ok = QInputDialog.getText(
            self,
            tr(self.language, "redundancy_setup"),
            f"{tr(self.language, 'redundancy_name')} {position}",
            text=default,
        )
        if not ok:
            return
        if same is not None:
            declare(
                "redundancy_position", "", target=same.get("device_id") or ""
            )
            declare("redundancy_group", "", target=same.get("device_id") or "")
        if partner is not None and not partner.get("redundancy_group"):
            declare(
                "redundancy_group",
                group,
                target=partner.get("device_id") or "",
            )
        declare("redundancy_group", group)
        declare("redundancy_position", position)
        declare("name", text.strip())
        self.refresh()

    def _rename_chassis_row(self, row: dict) -> None:
        if row.get("redundancy_position"):
            entity_type = "device"
            entity_id = row.get("device_id") or ""
            current = row.get("device_name") or ""
        else:
            entity_type = "node"
            entity_id = row.get("node_id") or ""
            current = row.get("node_name") or ""
        if not entity_id:
            return
        text, ok = QInputDialog.getText(
            self,
            tr(self.language, "rename_chassis"),
            tr(self.language, "edit_name"),
            text=current,
        )
        if not ok:
            return
        self._set_declared(entity_type, entity_id, "name", text.strip())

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
        if kind == "chassis":
            address = chassis_container(row.get("address"))
        else:
            address = row.get("address") or self._system_names.get(
                row.get("system_id", ""), ""
            )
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
        program = row.get("program_name") or row.get("module_name")
        if program:
            lines.append(f"{tr(self.language, 'program_name')}: {program}")
        if row.get("cn_node") is not None:
            lines.append(f"{tr(self.language, 'cn_node')}: {row['cn_node']}")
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
    def _chassis_name_target(
        self, system_id: str | None, address: str
    ) -> tuple[str, str, str] | None:
        """Return (entity_type, entity_id, current_name) for a chassis name.

        Confirmed redundant chassis keep their name on the physical device,
        because the path cannot distinguish the upper and lower unit. All
        other chassis keep the name on the logical node, so a replacement
        inherits it.
        """
        chassis = self._chassis.get(system_id or "", {}).get(address)
        if chassis is None:
            return None
        if chassis.get("redundancy_position"):
            return (
                "device",
                chassis["device_id"],
                chassis.get("device_name") or "",
            )
        node_id = chassis.get("node_id") or chassis.get("chassis_node_id")
        if not node_id:
            return None
        return "node", node_id, chassis.get("node_name") or ""

    def rename_selected(self) -> None:
        target = self._current
        if not target:
            return
        entity_type = target["entity_type"]
        entity_id = target["entity_id"]
        current = ""
        node_kind = target.get("node_kind")
        if entity_type == "node" and node_kind in ("chassis", "segment"):
            name_target = self._chassis_name_target(
                target.get("system_id"), target.get("address", "")
            )
            if name_target is not None:
                entity_type, entity_id, current = name_target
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

    def add_system(self) -> None:
        dialog = AddSystemDialog(self.language, self)
        if dialog.exec() != AddSystemDialog.DialogCode.Accepted:
            return
        name, entry = dialog.values()
        if self._create_system(name, entry) is None:
            QMessageBox.warning(
                self, tr(self.language, "add_system"), tr(self.language, "system_exists")
            )

    def _create_system(self, name: str, entry_point: str) -> str | None:
        name = name.strip()
        if (
            not name
            or not AddSystemDialog.valid_ip(entry_point)
            or find_system_by_name(self.conn, name) is not None
        ):
            return None
        now = int(time.time() * 1000)
        clock = self._clock()
        system_id = ensure_system_named(
            self.conn,
            name,
            entry_point=entry_point.strip() or None,
            station_id=self.settings.station_id,
            hlc=clock.now(),
            created_at=now,
            author=self.settings.station_name,
        )
        self._system_id = system_id
        self.system_filter.clear()
        self.refresh()
        return system_id

    def configure_redundancy(self) -> None:
        """Confirm automatically detected redundant chassis pairs."""
        candidates = redundancy_candidates(self.conn)
        if not candidates:
            QMessageBox.information(
                self,
                tr(self.language, "redundancy_setup"),
                tr(self.language, "redundancy_none"),
            )
            return
        by_serial = chassis_by_serial(self.conn)
        confirmed = {
            item["device_id"]
            for items in redundancy_groups(self.conn).values()
            for item in items
        }
        handled = 0
        for first, second in candidates:
            row_a = by_serial.get(first)
            row_b = by_serial.get(second)
            if row_a is None or row_b is None:
                continue
            if (
                row_a["device_id"] in confirmed
                or row_b["device_id"] in confirmed
            ):
                continue
            labels = [
                f"{first} ({row_a['address'] or 'root'})",
                f"{second} ({row_b['address'] or 'root'})",
            ]
            answer = QMessageBox.question(
                self,
                tr(self.language, "redundancy_setup"),
                f"{tr(self.language, 'redundancy_confirm')}\n"
                + "\n".join(labels),
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                continue
            top, ok = QInputDialog.getItem(
                self,
                tr(self.language, "redundancy_setup"),
                tr(self.language, "redundancy_top"),
                labels,
                0,
                False,
            )
            if not ok:
                continue
            top_serial = first if top == labels[0] else second
            other_serial = second if top_serial == first else first
            names: dict[str, str] = {}
            for serial, position in ((top_serial, "A"), (other_serial, "B")):
                entry = row_a if serial == first else row_b
                chassis = self._chassis.get(entry["system_id"], {}).get(
                    entry["address"]
                )
                default = ""
                if chassis is not None:
                    default = chassis.get("device_name") or chassis.get("name") or ""
                text, ok = QInputDialog.getText(
                    self,
                    tr(self.language, "redundancy_setup"),
                    f"{tr(self.language, 'redundancy_name')} {position}",
                    text=default or serial,
                )
                if not ok:
                    break
                names[position] = text.strip()
            else:
                group = new_id()
                clock = load_clock(self.conn, self.settings.station_id)
                for serial, position in ((top_serial, "A"), (other_serial, "B")):
                    entry = row_a if serial == first else row_b
                    for field, value in (
                        ("redundancy_group", group),
                        ("redundancy_position", position),
                        ("name", names[position]),
                    ):
                        set_declared_value(
                            self.conn,
                            entity_type="device",
                            entity_id=entry["device_id"],
                            field=field,
                            value=value,
                            station_id=self.settings.station_id,
                            clock=clock,
                            author=self.settings.station_name,
                        )
                    confirmed.add(entry["device_id"])
                handled += 1
        if handled:
            self.refresh()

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

    def _location_scope(self) -> tuple[str, str | None]:
        row = self._selected_row()
        if row is not None and row.get("kind") == "chassis":
            system_id = row.get("system_id") or self._system_id or ""
            node = self._node_for_address(row.get("address"), system_id)
            return system_id, node["node_id"] if node else None
        current = self._current or {}
        if current.get("node_kind") in ("chassis", "segment"):
            return (
                current.get("system_id") or self._system_id or "",
                current.get("node_id"),
            )
        return self._system_id or "", None

    def _location_target(self) -> str | None:
        return self._location_scope()[1]

    def _node_for_address(self, address: str | None, system_id: str | None = None):
        nodes = self._nodes_by_system.get(system_id or self._system_id or "", {})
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
        system_id, target = self._location_scope()
        self._location_system = system_id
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

    def _node_for_id(self, node_id: str | None, system_id: str | None = None):
        if not node_id:
            return None
        return self._nodes_by_system.get(
            system_id or self._location_system or self._system_id or "", {}
        ).get(node_id)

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
            self._location_system or self._system_id or "",
            self.room_combo.currentData(),
            None,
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


    def _chassis_text(
        self, system_id: str, address: str, *, include_path: bool = True
    ) -> str:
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
        return (
            f"{chassis_container(address)}: {text}"
            if address and include_path
            else text
        )


def _unknown(language: str) -> str:
    return tr(language, "unknown")
