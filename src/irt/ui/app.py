"""Desktop entry point."""

from __future__ import annotations

import sys
import time

from irt.config import Settings
from irt.db.connect import connect
from irt.db.migrate import migrate
from irt.db.projections import rebuild
from irt.db.repo import ensure_station


def run(argv: list[str] | None = None) -> int:
    from PyQt6.QtWidgets import QApplication

    from irt.ui.main_window import MainWindow

    settings = Settings.load()
    conn = connect(settings.db_path)
    migrate(conn)
    now = int(time.time() * 1000)
    ensure_station(
        conn, settings.station_id, settings.station_name, created_at=now, is_local=True
    )
    rebuild(conn)

    app = QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName("Inventarizer")
    window = MainWindow(settings, conn)
    window.resize(1200, 760)
    window.show()
    try:
        return app.exec()
    finally:
        conn.close()
