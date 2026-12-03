"""Fixed filter row above the composition table.

One line edit per table column. The row lives outside the table viewport so
vertical scrolling never hides it; horizontal position and section widths are
copied from the table header on every layout change.
"""

from __future__ import annotations

from collections.abc import Sequence

from PyQt6.QtCore import QEvent, QTimer, pyqtSignal
from PyQt6.QtWidgets import QLineEdit, QTableView, QToolButton, QWidget

from irt.ui.i18n import tr

EMPTY_FILTER = "∅"
NOT_EMPTY_FILTER = "!∅"


def parse_filter(text: str) -> list[str]:
    """Split a column filter into values; an empty text has no values."""
    return [part.strip() for part in text.split(";") if part.strip()]


class ColumnFilterBar(QWidget):
    changed = pyqtSignal()

    def __init__(
        self, columns: Sequence[str], language: str, parent=None
    ) -> None:
        super().__init__(parent)
        self.columns = tuple(columns)
        self.language = language
        self._table: QTableView | None = None
        self._suppressed = False
        self.setFixedHeight(26)
        self.setObjectName("columnFilterBar")

        self.edits: list[QLineEdit] = []
        for _ in self.columns:
            edit = QLineEdit(self)
            edit.setClearButtonEnabled(True)
            edit.textChanged.connect(self._on_changed)
            edit.show()
            self.edits.append(edit)

        self.reset_button = QToolButton(self)
        self.reset_button.setText("*")
        self.reset_button.setAutoRaise(True)
        self.reset_button.setToolTip(tr(language, "clear_filters"))
        self.reset_button.clicked.connect(self.clear_filters)
        self.reset_button.show()

        self.set_language(language)

    # -- wiring -------------------------------------------------------------
    def attach(self, table: QTableView) -> None:
        self._table = table
        header = table.horizontalHeader()
        header.sectionResized.connect(self._relayout)
        header.sectionMoved.connect(self._relayout)
        header.geometriesChanged.connect(self._relayout)
        table.horizontalScrollBar().valueChanged.connect(self._relayout)
        table.horizontalScrollBar().rangeChanged.connect(self._relayout)
        table.verticalScrollBar().rangeChanged.connect(self._relayout)
        table.viewport().installEventFilter(self)
        QTimer.singleShot(0, self._relayout)

    def eventFilter(self, obj, event):
        if (
            self._table is not None
            and obj is self._table.viewport()
            and event.type() in (QEvent.Type.Resize, QEvent.Type.Show)
        ):
            self._relayout()
        return super().eventFilter(obj, event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._relayout()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._relayout)

    # -- filters ------------------------------------------------------------
    def filters(self) -> dict[str, list[str]]:
        return {
            name: parse_filter(edit.text())
            for name, edit in zip(self.columns, self.edits, strict=True)
        }

    def add_token(self, column: str | int, value: str) -> None:
        value = value.strip()
        if not value:
            return
        index = self.columns.index(column) if isinstance(column, str) else column
        if not 0 <= index < len(self.edits):
            return
        edit = self.edits[index]
        tokens = parse_filter(edit.text())
        if value.casefold() in {token.casefold() for token in tokens}:
            return
        tokens.append(value)
        self._suppressed = True
        edit.setText("; ".join(tokens))
        self._suppressed = False
        self.changed.emit()

    def clear_filters(self) -> None:
        self._suppressed = True
        for edit in self.edits:
            edit.clear()
        self._suppressed = False
        self.changed.emit()

    def set_filter(self, column: str, text: str) -> None:
        index = self.columns.index(column)
        self.edits[index].setText(text)

    def clear_filter(self, column: str) -> None:
        index = self.columns.index(column)
        self.edits[index].clear()

    def set_language(self, language: str) -> None:
        self.language = language
        for name, edit in zip(self.columns, self.edits, strict=True):
            edit.setPlaceholderText(tr(language, name))
            edit.setToolTip(tr(language, name))
        self.reset_button.setToolTip(tr(language, "clear_filters"))

    def _on_changed(self) -> None:
        if not self._suppressed:
            self.changed.emit()

    # -- geometry -----------------------------------------------------------
    def _relayout(self) -> None:
        if self._table is None or not self.isVisible():
            return
        header = self._table.horizontalHeader()
        offset = self._table.frameWidth()
        reset = self.reset_button.width() + 2
        limit = min(
            self.width() - reset,
            offset + header.width(),
        )
        for column, edit in enumerate(self.edits):
            if header.isSectionHidden(column):
                edit.hide()
                continue
            x = offset + header.sectionViewportPosition(column)
            width = header.sectionSize(column)
            left = max(x, offset)
            right = min(x + width - 1, limit)
            if right <= left:
                edit.hide()
                continue
            edit.setGeometry(left, 1, right - left, self.height() - 2)
            edit.show()
        self.reset_button.setGeometry(
            self.width() - reset, 2, reset - 2, self.height() - 4
        )
        self.reset_button.raise_()
