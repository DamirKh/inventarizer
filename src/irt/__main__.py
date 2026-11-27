"""Command line entry point.

    irt db init [--path PATH]     create or migrate the local database
    irt db info [--path PATH]     print schema version and row counts
    irt db rebuild [--path PATH]  recompute projections from events
    irt station                   print station and data locations
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from irt import SCHEMA_VERSION, __version__
from irt.config import Settings
from irt.db.connect import connect
from irt.db.migrate import migrate, schema_version
from irt.db.projections import rebuild
from irt.db.repo import ensure_station

COUNTED_TABLES = (
    "system",
    "node",
    "device",
    "scan",
    "observation",
    "device_state",
    "placement",
    "declared",
)


def _db_path(settings: Settings, path: str | None) -> Path:
    return Path(path).expanduser() if path else settings.db_path


def cmd_db_init(args: argparse.Namespace) -> int:
    settings = Settings.load()
    db_path = _db_path(settings, args.path)
    conn = connect(db_path)
    version = migrate(conn)
    now = int(time.time() * 1000)
    ensure_station(
        conn, settings.station_id, settings.station_name, created_at=now, is_local=True
    )
    rebuild(conn)
    print(f"database : {db_path}")
    print(f"schema   : v{version} (supported v{SCHEMA_VERSION})")
    print(f"station  : {settings.station_name} [{settings.station_id}]")
    conn.close()
    return 0


def cmd_db_info(args: argparse.Namespace) -> int:
    settings = Settings.load()
    db_path = _db_path(settings, args.path)
    if not db_path.exists():
        print(f"database not found: {db_path}", file=sys.stderr)
        return 1
    conn = connect(db_path)
    print(f"database : {db_path}")
    print(f"schema   : v{schema_version(conn)}")
    for table in COUNTED_TABLES:
        count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        print(f"{table:<12}: {count}")
    conn.close()
    return 0


def cmd_db_rebuild(args: argparse.Namespace) -> int:
    settings = Settings.load()
    db_path = _db_path(settings, args.path)
    conn = connect(db_path)
    migrate(conn)
    rebuild(conn)
    print(f"projections rebuilt in {db_path}")
    conn.close()
    return 0


def cmd_station(_: argparse.Namespace) -> int:
    settings = Settings.load()
    print(f"data dir : {settings.data_dir}")
    print(f"database : {settings.db_path}")
    print(f"sync dir : {settings.sync_dir}")
    print(f"station  : {settings.station_name} [{settings.station_id}]")
    print(f"language : {settings.language}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="irt", description="Inventarizer")
    parser.add_argument("--version", action="version", version=f"irt {__version__}")
    sub = parser.add_subparsers(dest="command")

    db = sub.add_parser("db", help="database maintenance")
    db_sub = db.add_subparsers(dest="db_command", required=True)
    for name, handler, help_text in (
        ("init", cmd_db_init, "create or migrate the local database"),
        ("info", cmd_db_info, "print schema version and row counts"),
        ("rebuild", cmd_db_rebuild, "recompute projections from events"),
    ):
        child = db_sub.add_parser(name, help=help_text)
        child.add_argument("--path", help="database path override")
        child.set_defaults(handler=handler)

    station = sub.add_parser("station", help="print station and data locations")
    station.set_defaults(handler=cmd_station)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 2
    return handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
