"""Background scan worker.

SQLite connections cannot be shared between threads, so the worker opens its
own connection and reports a plain dictionary back to the GUI thread.
"""

from __future__ import annotations

import time

from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot

from irt.config import Settings
from irt.db.apply import apply_scan
from irt.db.clock import load_clock, save_clock
from irt.db.connect import connect
from irt.db.migrate import migrate
from irt.db.projections import rebuild
from irt.db.repo import ensure_station, ensure_system_named


class ScanWorker(QObject):
    progress = pyqtSignal(str)
    finished = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(
        self,
        settings: Settings,
        system_name: str,
        entry_point: str,
        max_slots: int | None,
    ) -> None:
        super().__init__()
        self._settings = settings
        self._system_name = system_name
        self._entry_point = entry_point
        self._max_slots = max_slots

    @pyqtSlot()
    def run(self) -> None:
        try:
            from irt.scan.chassis import scan_chassis
            from irt.scan.cip import Pycomm3Transport
        except ImportError:
            self.failed.emit("pycomm3")
            return

        conn = None
        try:
            conn = connect(self._settings.db_path)
            migrate(conn)
            now = int(time.time() * 1000)
            ensure_station(
                conn,
                self._settings.station_id,
                self._settings.station_name,
                created_at=now,
                is_local=True,
            )
            rebuild(conn)
            clock = load_clock(conn, self._settings.station_id)
            system_id = ensure_system_named(
                conn,
                self._system_name,
                entry_point=self._entry_point,
                station_id=self._settings.station_id,
                hlc=clock.now(),
                created_at=now,
                author=self._settings.station_name,
            )
            rebuild(conn)

            result = scan_chassis(
                Pycomm3Transport(),
                self._entry_point,
                system_id=system_id,
                max_slots=self._max_slots,
                progress=self.progress.emit,
            )
            summary = apply_scan(
                conn,
                result,
                station_id=self._settings.station_id,
                system_id=system_id,
                clock=clock,
                author=self._settings.station_name,
            )
            save_clock(conn, clock)
            self.finished.emit(
                {
                    "system_id": system_id,
                    "system_name": self._system_name,
                    "status": result.status,
                    "observations": summary.observations,
                    "unchanged": summary.unchanged,
                    "devices": summary.devices_created,
                    "state": summary.state_changes,
                    "placement": summary.placement_changes,
                    "conflicts": summary.conflicts,
                }
            )
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            if conn is not None:
                conn.close()
