"""Table model for the current composition."""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from PyQt6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QSortFilterProxyModel,
    Qt,
)

from irt.ui.i18n import tr

COLUMNS = (
    "system",
    "address",
    "room",
    "rack",
    "kind",
    "model",
    "serial",
    "size",
    "firmware",
    "status",
    "vendor",
    "seen",
)
_NO_INDEX = QModelIndex()


class CompositionModel(QAbstractTableModel):
    def __init__(self, language: str, parent=None) -> None:
        super().__init__(parent)
        self.language = language
        self.system_name = ""
        self._rows: list[dict[str, Any]] = []

    # -- data ---------------------------------------------------------------
    def set_rows(
        self, rows: list[sqlite3.Row], prefix: str = "", *, exact: bool = False
    ) -> None:
        self.beginResetModel()
        if exact:
            self._rows = [dict(row) for row in rows if row["address"] == prefix]
        elif prefix:
            self._rows = [dict(row) for row in rows if _matches_prefix(row["address"], prefix)]
        else:
            self._rows = [dict(row) for row in rows]
        self.endResetModel()

    def row_at(self, index: int) -> dict[str, Any] | None:
        if 0 <= index < len(self._rows):
            return self._rows[index]
        return None

    # -- Qt API -------------------------------------------------------------
    def rowCount(self, parent=_NO_INDEX) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=_NO_INDEX) -> int:
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            return tr(self.language, COLUMNS[section])
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (
            Qt.ItemDataRole.DisplayRole,
            Qt.ItemDataRole.UserRole,
        ):
            return None
        row = self._rows[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return row
        column = COLUMNS[index.column()]
        if column == "seen":
            return _format_time(row.get("observed_at"))
        if column == "kind":
            return tr(self.language, row.get("kind") or "module")
        if column == "address" and row.get("kind") == "chassis":
            return (
                row.get("name")
                or ("root" if not row.get("address") else row.get("address"))
            )
        if column == "firmware" and row.get("kind") == "chassis":
            return row.get("hw_rev") or ""
        if column == "size":
            size = row.get("size")
            return str(size) if size else ""
        if column == "status":
            return str(row.get("device_status") or "")
        if column == "model":
            value = row.get("model")
            if value:
                return value
            if row.get("kind") == "chassis":
                return ""
            return _kind_label(self.language, row.get("observed_kind"))
        return str(row.get(column) or "")


def _matches_prefix(address: str, prefix: str) -> bool:
    if not prefix:
        return True
    return address == prefix or address.startswith(prefix + "/")


def _format_time(value: int | None) -> str:
    if not value:
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(value / 1000))


def _kind_label(language: str, kind: str | None) -> str:
    if kind in ("empty", "no_response"):
        return tr(language, kind)
    return ""


class SearchProxy(QSortFilterProxyModel):
    """Case-insensitive search over the visible composition fields."""

    _FIELDS = (
        "system",
        "address",
        "room",
        "rack",
        "kind",
        "model",
        "serial",
        "firmware",
        "status",
        "vendor",
    )

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._needle = ""

    def set_search(self, text: str) -> None:
        self._needle = text.strip().lower()
        self.invalidateFilter()

    def filterAcceptsRow(self, source_row, source_parent) -> bool:
        if not self._needle:
            return True
        model = self.sourceModel()
        index = model.index(source_row, 0, source_parent)
        row = model.data(index, Qt.ItemDataRole.UserRole) or {}
        haystack = " ".join(str(row.get(field) or "") for field in self._FIELDS).lower()
        return self._needle in haystack
