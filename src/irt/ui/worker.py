"""Background scan worker.

SQLite connections cannot be shared between threads, so the worker opens its
own connection and reports a plain dictionary back to the GUI thread.

One run scans a list of systems sequentially: each system keeps its own entry
point, scan header and delta, while a single HLC orders all of them.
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
from irt.db.repo import ensure_station


def make_transport(entry_point: str):
    """Import pycomm3 lazily so the GUI extras alone can still run tests."""
    from irt.scan.cip import Pycomm3Transport

    return Pycomm3Transport(entry_point)


class ChassisTestWorker(QObject):
    """Read-only probe used by the Add System wizard."""

    finished = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, entry_point: str) -> None:
        super().__init__()
        self._entry_point = entry_point

    @pyqtSlot()
    def run(self) -> None:
        try:
            from irt.scan.cip import Pycomm3Transport
            from irt.scan.probe import probe_chassis
        except ImportError:
            self.failed.emit("pycomm3")
            return
        transport = None
        try:
            transport = Pycomm3Transport(self._entry_point)
            self.finished.emit(probe_chassis(transport, self._entry_point))
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            if transport is not None:
                transport.close()


class ScanWorker(QObject):
    progress = pyqtSignal(str)
    finished = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(
        self,
        settings: Settings,
        targets: list[tuple[str, str, str]],
        max_slots: int | None,
    ) -> None:
        super().__init__()
        self._settings = settings
        self._targets = targets
        self._max_slots = max_slots

    @pyqtSlot()
    def run(self) -> None:
        try:
            from irt.scan.tree import scan_tree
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

            results: list[dict] = []
            failed: list[str] = []
            total_observations = 0
            total = len(self._targets)

            for index, (system_id, system_name, entry) in enumerate(
                self._targets, start=1
            ):
                prefix = f"[{index}/{total}] {system_name}: "

                def report(message: str, prefix: str = prefix) -> None:
                    self.progress.emit(prefix + message)

                report(f"identify {entry}")
                try:
                    transport = make_transport(entry)
                except ImportError:
                    self.failed.emit("pycomm3")
                    return
                try:
                    result = scan_tree(
                        transport,
                        entry,
                        system_id=system_id,
                        max_slots=self._max_slots,
                        progress=report,
                    )
                    summary = apply_scan(
                        conn,
                        result,
                        station_id=self._settings.station_id,
                        system_id=system_id,
                        clock=clock,
                        author=self._settings.station_name,
                    )
                except Exception as exc:  # one bad system must not stop the rest
                    failed.append(f"{system_name}: {exc}")
                    continue
                finally:
                    # Even a failed system may have consumed HLC ticks.
                    save_clock(conn, clock)

                total_observations += summary.observations
                results.append(
                    {
                        "system_id": system_id,
                        "system_name": system_name,
                        "status": result.status,
                        "observations": summary.observations,
                        "unchanged": summary.unchanged,
                        "devices": summary.devices_created,
                        "state": summary.state_changes,
                        "placement": summary.placement_changes,
                        "conflicts": summary.conflicts,
                    }
                )
                if result.status == "failed":
                    failed.append(f"{system_name}: no response")

            self.finished.emit(
                {
                    "systems": results,
                    "failed": failed,
                    "observations": total_observations,
                    "scanned": len(results),
                    "requested": total,
                }
            )
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            if conn is not None:
                conn.close()
