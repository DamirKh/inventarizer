"""Application configuration and per-user data locations.

The database lives outside the installation directory so that reinstalling or
upgrading the application never touches user data:

    Windows : %APPDATA%\\Inventarizer
    macOS   : ~/Library/Application Support/Inventarizer
    Linux   : $XDG_DATA_HOME/inventarizer (~/.local/share/inventarizer)

`IRT_DATA_DIR` overrides the location, which is what tests and portable
installations use.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path

APP_NAME = "Inventarizer"
APP_SLUG = "inventarizer"
DATA_DIR_ENV = "IRT_DATA_DIR"
CONFIG_NAME = "config.json"
DB_NAME = "inventarizer.db"


def default_data_dir() -> Path:
    """Return the per-user data directory, honouring the environment override."""
    override = os.environ.get(DATA_DIR_ENV)
    if override:
        return Path(override).expanduser()

    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / APP_NAME


def _default_station_name() -> str:
    try:
        return socket.gethostname() or "station"
    except OSError:
        return "station"


@dataclass(slots=True)
class Settings:
    """User settings persisted in ``config.json``."""

    data_dir: Path
    station_id: str
    station_name: str
    language: str = "ru"
    window: dict = field(default_factory=dict)

    # -- paths -------------------------------------------------------------
    @property
    def config_path(self) -> Path:
        return self.data_dir / CONFIG_NAME

    @property
    def db_path(self) -> Path:
        return self.data_dir / DB_NAME

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def sync_dir(self) -> Path:
        return self.data_dir / "sync"

    # -- persistence -------------------------------------------------------
    @classmethod
    def load(cls, data_dir: Path | str | None = None) -> Settings:
        directory = Path(data_dir).expanduser() if data_dir else default_data_dir()
        config = directory / CONFIG_NAME

        raw: dict = {}
        if config.exists():
            try:
                raw = json.loads(config.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raw = {}

        settings = cls(
            data_dir=directory,
            station_id=raw.get("station_id") or str(uuid.uuid4()),
            station_name=raw.get("station_name") or _default_station_name(),
            language=raw.get("language", "ru"),
            window=raw.get("window") or {},
        )
        settings.save()
        return settings

    def save(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "station_id": self.station_id,
            "station_name": self.station_name,
            "language": self.language,
            "window": self.window,
        }
        tmp = self.config_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.config_path)
