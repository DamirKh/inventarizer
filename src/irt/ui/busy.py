"""Busy mode: wait cursor and input blocking for synchronous operations.

Rebuilding projections and the tree takes long enough for a user to click
again; queued clicks would then replay after the operation and apply
unintended edits. Disabling the window drops those events instead.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QWidget

_depth = 0


@contextmanager
def busy(widget: QWidget | None = None) -> Iterator[None]:
    """Show a wait cursor and disable ``widget`` until the block finishes.

    Nested calls are safe: only the outermost one changes the cursor and the
    enabled state.
    """
    global _depth
    outermost = _depth == 0
    if outermost:
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        if widget is not None:
            widget.setEnabled(False)
        QApplication.processEvents()
    _depth += 1
    try:
        yield
    finally:
        _depth -= 1
        if _depth == 0:
            if widget is not None:
                widget.setEnabled(True)
            QApplication.restoreOverrideCursor()
            QApplication.processEvents()
