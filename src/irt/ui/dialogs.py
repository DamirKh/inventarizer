"""Dialogs: start a scan and review the difference between two scans."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence

from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from irt.db.diff import DiffEntry
from irt.ui.i18n import tr


class ScanDialog(QDialog):
    """Confirm a scan of the systems checked in the tree.

    Only the maximum slot count is configurable: every system keeps its own
    entry point, which is shown read-only so the user sees what will be
    contacted.
    """

    def __init__(
        self,
        language: str,
        targets: Sequence[tuple[str, str, str]],
        *,
        missing: Sequence[str] = (),
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.language = language
        self.targets = list(targets)
        self.setWindowTitle(tr(language, "scan_title"))
        self.setMinimumWidth(460)

        table = QTableWidget(len(self.targets), 2)
        table.setHorizontalHeaderLabels(
            [tr(language, "system"), tr(language, "entry_point")]
        )
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        for row, (_, name, entry) in enumerate(self.targets):
            table.setItem(row, 0, QTableWidgetItem(name))
            table.setItem(row, 1, QTableWidgetItem(entry))
        table.resizeColumnsToContents()
        table.horizontalHeader().setStretchLastSection(True)
        table.setMinimumHeight(160)
        table.setMaximumHeight(320)

        self.slots_spin = QSpinBox()
        self.slots_spin.setRange(0, 254)
        self.slots_spin.setSpecialValueText("auto")

        form = QFormLayout()
        form.addRow(tr(language, "max_slots"), self.slots_spin)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(tr(language, "start"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr(language, "cancel"))
        buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(bool(self.targets))

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr(language, "scan_systems")))
        layout.addWidget(table)
        if missing:
            note = QLabel(
                f"{tr(language, 'scan_missing')}: " + ", ".join(missing)
            )
            note.setWordWrap(True)
            layout.addWidget(note)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def max_slots(self) -> int | None:
        return self.slots_spin.value() or None


class AddSystemDialog(QDialog):
    """Create a new system name and entry point."""

    def __init__(self, language: str, parent=None) -> None:
        super().__init__(parent)
        self.language = language
        self.setWindowTitle(tr(language, "add_system"))
        self.setMinimumWidth(380)

        self.name_edit = QLineEdit()
        self.name_edit.setClearButtonEnabled(True)
        self.entry_edit = QLineEdit()
        self.entry_edit.setClearButtonEnabled(True)
        self.entry_edit.setPlaceholderText("10.0.0.10")

        form = QFormLayout()
        form.addRow(tr(language, "system_name"), self.name_edit)
        form.addRow(tr(language, "entry_point"), self.entry_edit)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_button.setText(tr(language, "add"))
        self.ok_button.setEnabled(False)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            tr(language, "cancel")
        )
        self.name_edit.textChanged.connect(self._name_changed)
        self.name_edit.setFocus()

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def _name_changed(self) -> None:
        self.ok_button.setEnabled(bool(self.name_edit.text().strip()))

    def values(self) -> tuple[str, str]:
        return self.name_edit.text().strip(), self.entry_edit.text().strip()


class DiffDialog(QDialog):
    def __init__(
        self,
        language: str,
        entries: list[DiffEntry],
        *,
        events: list[dict] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.language = language
        self.setWindowTitle(tr(language, "diff_title"))
        self.resize(760, 420)
        events = events or []

        table = QTableWidget(len(entries) + len(events), 4, self)
        table.setHorizontalHeaderLabels(
            [
                tr(language, "change"),
                tr(language, "address"),
                tr(language, "before"),
                tr(language, "after"),
            ]
        )
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)

        row = 0
        for event in events:
            for pair in event.get("pairs", []):
                a = pair.get("a", {})
                b = pair.get("b", {})
                table.setItem(row, 0, QTableWidgetItem(tr(language, "event_switch")))
                table.setItem(
                    row, 1, QTableWidgetItem(f'{a.get("serial")} <-> {b.get("serial")}')
                )
                table.setItem(row, 2, QTableWidgetItem(str(a.get("from") or "root")))
                table.setItem(row, 3, QTableWidgetItem(str(a.get("to") or "root")))
                row += 1

        for entry in entries:
            table.setItem(row, 0, QTableWidgetItem(tr(language, entry.change)))
            table.setItem(row, 1, QTableWidgetItem(entry.address or tr(language, "system")))
            table.setItem(
                row, 2, QTableWidgetItem(_describe(entry.before, entry.area))
            )
            table.setItem(
                row, 3, QTableWidgetItem(_describe(entry.after, entry.area))
            )
            row += 1

        table.resizeColumnsToContents()

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText(tr(language, "close"))

        layout = QVBoxLayout(self)
        if not entries and not events:
            table.setRowCount(1)
            table.setSpan(0, 0, 1, 4)
            table.setItem(0, 0, QTableWidgetItem(tr(language, "no_diff")))
        layout.addWidget(table)
        layout.addWidget(buttons)


def _describe(row, area: str = "module") -> str:
    if row is None:
        return "—"
    if area == "chassis":
        parts = []
        if row["size"]:
            parts.append(f"{row['size']} slots")
        if row["serial"]:
            parts.append(f"S/N {row['serial']}")
        if row["major_rev"] is not None and row["minor_rev"] is not None:
            parts.append(f"rev {row['major_rev']}.{row['minor_rev']}")
        return " · ".join(parts) or "chassis"
    try:
        attrs = json.loads(row["attrs_json"] or "{}")
    except json.JSONDecodeError:
        attrs = {}
    if row["kind"] != "present":
        return f"{row['kind']}"
    model = attrs.get("product_name") or ""
    serial = attrs.get("serial") or ""
    major = attrs.get("major")
    minor = attrs.get("minor")
    firmware = f" {major}.{minor}" if major is not None and minor is not None else ""
    return f"{model} {serial}{firmware}".strip()


class MoveDialog(QDialog):
    """Choose a rack/panel for a chassis, or remove it from any container."""

    def __init__(
        self,
        language: str,
        options: list[tuple[str | None, str]],
        *,
        current: str | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.language = language
        self.setWindowTitle(tr(language, "move_node"))
        self.setMinimumWidth(360)

        self.combo = QComboBox()
        for container_id, label in options:
            self.combo.addItem(label, container_id)
        index = self.combo.findData(current)
        if index >= 0:
            self.combo.setCurrentIndex(index)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(tr(language, "save"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            tr(language, "cancel")
        )

        layout = QVBoxLayout(self)
        layout.addWidget(self.combo)
        layout.addWidget(buttons)

    def value(self) -> str | None:
        return self.combo.currentData()


class LocationsDialog(QDialog):
    """Manage the room/rack directory. Panels are not exposed any more."""

    def __init__(self, language, conn, settings, system_id: str, parent=None) -> None:
        super().__init__(parent)
        self.language = language
        self.conn = conn
        self.settings = settings
        self.system_id = system_id

        self.setWindowTitle(tr(language, "locations"))
        self.resize(420, 460)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels([tr(language, "locations")])

        self.btn_add_room = QPushButton(tr(language, "add_room"))
        self.btn_add_rack = QPushButton(tr(language, "add_rack"))
        self.btn_rename = QPushButton(tr(language, "rename_location"))
        self.btn_move = QPushButton(tr(language, "move_rack"))
        self.btn_add_room.clicked.connect(self.add_room)
        self.btn_add_rack.clicked.connect(self.add_rack)
        self.btn_rename.clicked.connect(self.rename_selected)
        self.btn_move.clicked.connect(self.move_rack)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText(
            tr(language, "close")
        )

        actions = QHBoxLayout()
        actions.addWidget(self.btn_add_room)
        actions.addWidget(self.btn_add_rack)
        actions.addWidget(self.btn_rename)
        actions.addWidget(self.btn_move)
        actions.addStretch(1)

        layout = QVBoxLayout(self)
        layout.addWidget(self.tree, 1)
        layout.addLayout(actions)
        layout.addWidget(buttons)

        self.reload()

    def reload(self) -> None:
        from irt.ui.busy import busy

        with busy(self):
            self._reload()

    def _reload(self) -> None:
        from irt.db.projections import rebuild
        from irt.db.queries import location_catalog

        # Declared values are read through a projection: refresh it, otherwise
        # a freshly created room has no name and cannot be picked.
        rebuild(self.conn)
        items = location_catalog(self.conn, self.system_id)
        rooms = [item for item in items if item["kind"] == "room"]
        racks = [item for item in items if item["kind"] == "rack"]

        self.tree.clear()
        room_items: dict[str, QTreeWidgetItem] = {}
        for room in rooms:
            label = room["name"] or tr(self.language, "room")
            item = QTreeWidgetItem([label])
            item.setData(0, 0x0100, {"node_id": room["node_id"], "kind": "room"})
            self.tree.addTopLevelItem(item)
            room_items[room["node_id"]] = item
        orphan: QTreeWidgetItem | None = None
        for rack in racks:
            label = rack["name"] or tr(self.language, "rack")
            item = QTreeWidgetItem([label])
            item.setData(0, 0x0100, {"node_id": rack["node_id"], "kind": "rack"})
            parent = room_items.get(rack["room_id"] or "")
            if parent is not None:
                parent.addChild(item)
            else:
                if orphan is None:
                    orphan = QTreeWidgetItem([tr(self.language, "no_room")])
                    self.tree.addTopLevelItem(orphan)
                orphan.addChild(item)
        self.tree.expandAll()

    def _selected(self) -> dict | None:
        items = self.tree.selectedItems()
        return items[0].data(0, 0x0100) if items else None

    def _clock(self):
        from irt.db.clock import load_clock

        return load_clock(self.conn, self.settings.station_id)

    def add_room(self) -> None:
        from irt.db.repo import create_container

        name, ok = QInputDialog.getText(
            self, tr(self.language, "add_room"), tr(self.language, "container_name")
        )
        if not ok or not name.strip():
            return
        from irt.ui.busy import busy

        clock = self._clock()
        with busy(self):
            create_container(
                self.conn,
                system_id=self.system_id,
                kind="room",
                name=name.strip(),
                parent_id=None,
                station_id=self.settings.station_id,
                hlc=clock.now(),
                created_at=int(time.time() * 1000),
                author=self.settings.station_name,
            )
            self.reload()

    def add_rack(self) -> None:
        from irt.db.repo import create_container

        selected = self._selected()
        if selected is None or selected["kind"] != "room":
            QMessageBox.information(
                self, tr(self.language, "add_rack"), tr(self.language, "need_room")
            )
            return
        name, ok = QInputDialog.getText(
            self, tr(self.language, "add_rack"), tr(self.language, "container_name")
        )
        if not ok or not name.strip():
            return
        from irt.ui.busy import busy

        clock = self._clock()
        with busy(self):
            create_container(
                self.conn,
                system_id=self.system_id,
                kind="rack",
                name=name.strip(),
                parent_id=selected["node_id"],
                station_id=self.settings.station_id,
                hlc=clock.now(),
                created_at=int(time.time() * 1000),
                author=self.settings.station_name,
            )
            self.reload()

    def rename_selected(self) -> None:
        from irt.db.repo import append_declared
        from irt.domain.ids import new_id
        from irt.domain.models import DeclaredRecord

        selected = self._selected()
        if selected is None:
            return
        items = self.tree.selectedItems()
        current = items[0].text(0)
        name, ok = QInputDialog.getText(
            self, tr(self.language, "rename_location"), tr(self.language, "container_name"),
            text=current,
        )
        if not ok or not name.strip():
            return
        from irt.ui.busy import busy

        clock = self._clock()
        with busy(self):
            append_declared(
                self.conn,
                DeclaredRecord(
                    dec_id=new_id(),
                    entity_type="node",
                    entity_id=selected["node_id"],
                    field="name",
                    value=name.strip(),
                    hlc=clock.now(),
                    station_id=self.settings.station_id,
                    created_at=int(time.time() * 1000),
                    author=self.settings.station_name,
                ),
            )
            self.reload()


    def move_rack(self) -> None:
        from irt.db.queries import location_catalog
        from irt.db.repo import set_rack_room

        selected = self._selected()
        if selected is None or selected["kind"] != "rack":
            return
        catalog = location_catalog(self.conn, self.system_id)
        options = [(None, tr(self.language, "no_room"))]
        for item in catalog:
            if item["kind"] == "room":
                options.append(
                    (item["node_id"], item["name"] or tr(self.language, "room"))
                )
        labels = [label for _, label in options]
        label, ok = QInputDialog.getItem(
            self,
            tr(self.language, "move_rack"),
            tr(self.language, "room"),
            labels,
            0,
            False,
        )
        if not ok:
            return
        from irt.ui.busy import busy

        room_id = options[labels.index(label)][0]
        clock = self._clock()
        with busy(self):
            set_rack_room(
                self.conn,
                rack_id=selected["node_id"],
                room_id=room_id,
                station_id=self.settings.station_id,
                hlc=clock.now(),
                created_at=int(time.time() * 1000),
                author=self.settings.station_name,
            )
            self.reload()
