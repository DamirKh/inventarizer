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


def chassis_container(address: str | None) -> str:
    """Path of a chassis container in CIP_IRT style.

    Stored chassis addresses have no trailing segment: a remote chassis is
    ``bp/2/cnet/1`` and its slots are ``bp/2/cnet/1/bp/<n>``. For display and
    filtering the container is ``bp/2/cnet/1/bp`` so that a filter matches the
    chassis and its slots without also matching ``bp/2/cnet/10``.
    """
    text = (address or "").strip().rstrip("/")
    if not text:
        return "root"
    if text.endswith("/bp"):
        return text
    return f"{text}/bp"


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
            return row.get("name") or chassis_container(row.get("address"))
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


class ColumnFilterProxy(QSortFilterProxyModel):
    """Global search plus OR-within / AND-between column filters."""

    _FIELDS = (
        "system",
        "address",
        "name",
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
        self._column_filters: dict[int, list[str]] = {}

    def set_search(self, text: str) -> None:
        self._needle = text.strip().casefold()
        self.invalidateFilter()

    def set_column_filters(self, filters: dict[str, list[str]]) -> None:
        self._column_filters = {}
        for name, tokens in filters.items():
            if name not in COLUMNS:
                continue
            cleaned = [token.strip().casefold() for token in tokens if token.strip()]
            if cleaned:
                self._column_filters[COLUMNS.index(name)] = cleaned
        self.invalidateFilter()

    def filterAcceptsRow(self, source_row, source_parent) -> bool:
        model = self.sourceModel()
        index = model.index(source_row, 0, source_parent)
        row = model.data(index, Qt.ItemDataRole.UserRole) or {}
        if self._needle:
            haystack = " ".join(
                str(row.get(field) or "") for field in self._FIELDS
            ).casefold()
            if self._needle not in haystack:
                return False
        for column, tokens in self._column_filters.items():
            if not any(
                self._matches(model, source_row, source_parent, row, column, token)
                for token in tokens
            ):
                return False
        return True

    def _matches(self, model, source_row, source_parent, row, column, token) -> bool:
        name = COLUMNS[column]
        index = model.index(source_row, column, source_parent)
        display = str(model.data(index, Qt.ItemDataRole.DisplayRole) or "")
        if name == "address":
            raw = str(row.get("address") or "")
            folded = raw.casefold()
            token = token.rstrip("/")
            if token == "root":
                # The root chassis row and its own bp/<n> slots, not remote
                # chassis behind ControlNet.
                return raw == "" or (raw.startswith("bp/") and raw[3:].isdigit())
            if token.endswith("/bp"):
                # CIP_IRT-style container path: the chassis itself plus every
                # slot below .../bp/. This keeps bp/2/cnet/1 apart from
                # bp/2/cnet/10.
                base = token[:-3].rstrip("/").casefold()
                return (
                    folded in (base, token)
                    or folded.startswith(token + "/")
                )
            haystack = " ".join(
                (display, raw, str(row.get("name") or ""))
            ).casefold()
            return token in haystack
        if name == "kind":
            raw = str(row.get("kind") or "")
            haystack = " ".join(
                (display, raw, tr("ru", raw), tr("en", raw))
            ).casefold()
            return token in haystack
        return token in display.casefold()
