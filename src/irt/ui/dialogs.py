"""Dialogs: start a scan and review the difference between two scans."""

from __future__ import annotations

import json

from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLineEdit,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from irt.db.diff import DiffEntry
from irt.ui.i18n import tr


class ScanDialog(QDialog):
    def __init__(
        self,
        language: str,
        *,
        system_name: str = "",
        entry_point: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.language = language
        self.setWindowTitle(tr(language, "scan_title"))
        self.setMinimumWidth(360)

        self.system_edit = QLineEdit(system_name)
        self.entry_edit = QLineEdit(entry_point)
        self.slots_spin = QSpinBox()
        self.slots_spin.setRange(0, 254)
        self.slots_spin.setSpecialValueText("auto")

        form = QFormLayout()
        form.addRow(tr(language, "system_name"), self.system_edit)
        form.addRow(tr(language, "entry_point"), self.entry_edit)
        form.addRow(tr(language, "max_slots"), self.slots_spin)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(tr(language, "start"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr(language, "cancel"))

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def values(self) -> tuple[str, str, int | None]:
        slots = self.slots_spin.value() or None
        return self.system_edit.text().strip(), self.entry_edit.text().strip(), slots


class DiffDialog(QDialog):
    def __init__(
        self,
        language: str,
        entries: list[DiffEntry],
        *,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.language = language
        self.setWindowTitle(tr(language, "diff_title"))
        self.resize(760, 420)

        table = QTableWidget(len(entries), 4, self)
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

        for row, entry in enumerate(entries):
            table.setItem(row, 0, QTableWidgetItem(tr(language, entry.change)))
            table.setItem(row, 1, QTableWidgetItem(entry.address or tr(language, "system")))
            table.setItem(
                row, 2, QTableWidgetItem(_describe(entry.before, entry.area))
            )
            table.setItem(
                row, 3, QTableWidgetItem(_describe(entry.after, entry.area))
            )

        table.resizeColumnsToContents()

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText(tr(language, "close"))

        layout = QVBoxLayout(self)
        if not entries:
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
