from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PyQt6")

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QWidget

from irt.ui.busy import busy


def test_busy_disables_input_and_restores_state():
    app = QApplication.instance() or QApplication([])
    widget = QWidget()
    widget.show()

    with busy(widget):
        assert not widget.isEnabled()
        assert QApplication.overrideCursor() is not None
        assert QApplication.overrideCursor().shape() == Qt.CursorShape.WaitCursor
        with busy(widget):
            assert not widget.isEnabled()
        assert not widget.isEnabled()

    assert widget.isEnabled()
    assert QApplication.overrideCursor() is None
    _ = app
