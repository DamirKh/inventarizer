"""Command line entry point.

    irt db init [--path PATH]     create or migrate the local database
    irt db info [--path PATH]     print schema version and row counts
    irt db rebuild [--path PATH]  recompute projections from events
    irt station                   print station and data locations
    irt scan --entry IP --system NAME [--dry-run]
                                  scan one chassis and store the delta
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from irt import SCHEMA_VERSION, __version__
from irt.config import Settings
from irt.db.apply import apply_scan
from irt.db.clock import load_clock, save_clock
from irt.db.connect import connect
from irt.db.migrate import migrate, schema_version
from irt.db.projections import rebuild
from irt.db.repo import ensure_station, ensure_system_named, find_system_by_name
from irt.domain.hlc import HLC

COUNTED_TABLES = (
    "system",
    "node",
    "device",
    "scan",
    "observation",
    "chassis_observation",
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


def cmd_migrate(args: argparse.Namespace) -> int:
    from irt.migrate.legacy import (
        LegacyFormatError,
        backfill_chassis,
        discover_snapshots,
        find_scan_by_file,
        load_main_config,
        load_snapshot,
        migrate_comments,
        migrate_snapshot,
        parse_comments,
    )

    source = Path(args.source).expanduser()
    snapshots = discover_snapshots(source, include_prev=args.with_history)
    config_dir = source if source.is_dir() else source.parent
    entry_points = load_main_config(config_dir / "main_prog.cfg")
    systems_only = bool(getattr(args, "systems_only", False))

    if systems_only:
        names = set(entry_points)
        names.update(
            path.stem.split(".", 1)[0]
            for path in snapshots
            if path.name != "global.data"
        )
        if not names:
            print(f"no system settings found in {args.source}", file=sys.stderr)
            return 1
        if args.dry_run:
            for name in sorted(names):
                print(f"{name}: {entry_points.get(name) or ''}")
            return 0
    elif not snapshots:
        print(f"no .data snapshots found in {args.source}", file=sys.stderr)
        return 1

    if args.dry_run:
        for path in snapshots:
            try:
                snapshot = load_snapshot(
                    path, entry_point=entry_points.get(path.stem.split(".", 1)[0])
                )
            except LegacyFormatError as exc:
                print(exc, file=sys.stderr)
                return 1
            print(
                f"{path.name}: system={snapshot.system_name!r} "
                f"entry={snapshot.entry_point} modules={len(snapshot.modules)} "
                f"empty={len(snapshot.empty_addresses)} taken_at={snapshot.taken_at}"
            )
            for warning in snapshot.warnings:
                print(f"  ! {warning}")
        return 0

    settings = Settings.load()
    db_path = _db_path(settings, args.path)
    conn = connect(db_path)
    migrate(conn)
    now = int(time.time() * 1000)
    station_id = f"legacy-{settings.station_id}"
    ensure_station(conn, station_id, "legacy CIP_IRT", created_at=now)
    rebuild(conn)

    if systems_only:
        systems_clock = HLC(settings.station_id)
        created = skipped = 0
        for name in sorted(names):
            if find_system_by_name(conn, name) is not None:
                skipped += 1
                continue
            ensure_system_named(
                conn,
                name,
                entry_point=entry_points.get(name),
                station_id=station_id,
                hlc=systems_clock.now(),
                created_at=now,
                author=settings.station_name,
            )
            created += 1
        rebuild(conn)
        print(f"systems: created={created} skipped={skipped} (settings only)")
        conn.close()
        return 0

    scan_clock = HLC(station_id)
    naming_clock = HLC(settings.station_id)
    failed = False
    imported = skipped = 0
    for path in snapshots:
        try:
            snapshot = load_snapshot(
                    path, entry_point=entry_points.get(path.stem.split(".", 1)[0])
                )
        except LegacyFormatError as exc:
            print(exc, file=sys.stderr)
            failed = True
            continue
        system_id = ensure_system_named(
            conn,
            snapshot.system_name,
            entry_point=snapshot.entry_point,
            station_id=station_id,
            hlc=naming_clock.now(),
            created_at=snapshot.taken_at or now,
            author=settings.station_name,
        )
        existing = find_scan_by_file(conn, system_id, path.name)
        if existing is not None:
            backfill_chassis(conn, snapshot, existing, system_id=system_id)
            skipped += 1
            continue
        report = migrate_snapshot(
            conn,
            snapshot,
            station_id=station_id,
            clock=scan_clock,
            author=settings.station_name,
            system_id=system_id,
            refresh_projections=False,
        )
        imported += 1
        if imported % 100 == 0:
            print(f"  ... {imported} snapshots imported", file=sys.stderr)
        for warning in report.warnings:
            print(f"  ! {warning}")

    from irt.db.migrate import backfill_chassis_assets

    backfill_chassis_assets(conn)
    rebuild(conn)
    from irt.db.topology import detect_redundancy_switches

    detect_redundancy_switches(conn)
    print(f"snapshots: imported={imported} skipped={skipped}")

    if args.comments:
        matched, unmatched = migrate_comments(
            conn,
            parse_comments(Path(args.comments)),
            station_id=station_id,
            clock=naming_clock,
            author=settings.station_name,
        )
        print(f"comments: matched={matched} unmatched={len(unmatched)}")
        for serial in unmatched:
            print(f"  ? {serial}")

    conn.close()
    return 1 if failed else 0


def cmd_gui(_: argparse.Namespace) -> int:
    try:
        from irt.ui.app import run
    except ImportError:  # pragma: no cover - depends on the installation
        print(
            "PyQt6 is not installed; install the gui extra:\n"
            "    pip install 'inventarizer[gui]'",
            file=sys.stderr,
        )
        return 1
    return run()


def _scan_transport(entry_point: str):
    try:
        from irt.scan.cip import Pycomm3Transport
    except ImportError:  # pragma: no cover - depends on the installation
        print(
            "pycomm3 is not installed; install the scan extra:\n"
            "    pip install 'inventarizer[scan]'",
            file=sys.stderr,
        )
        return None
    return Pycomm3Transport(entry_point)


def cmd_scan(args: argparse.Namespace) -> int:
    from irt.scan.tree import scan_tree

    settings = Settings.load()
    transport = _scan_transport(args.entry)
    if transport is None:
        return 1

    def progress(message: str) -> None:
        print(message, file=sys.stderr)

    if args.dry_run:
        result = scan_tree(
            transport,
            args.entry,
            system_id="dry-run",
            max_slots=args.max_slots,
            progress=progress,
        )
        for observation in result.observations:
            print(
                json.dumps(
                    {
                        "address": observation.address,
                        "kind": observation.kind,
                        "attrs": dict(observation.attrs),
                    },
                    ensure_ascii=False,
                )
            )
        print(
            f"status={result.status} stats={json.dumps(dict(result.stats), ensure_ascii=False)}",
            file=sys.stderr,
        )
        return 0 if result.status != "failed" else 3

    if not args.system:
        print("--system is required unless --dry-run is used", file=sys.stderr)
        return 2

    db_path = _db_path(settings, args.path)
    conn = connect(db_path)
    migrate(conn)
    now = int(time.time() * 1000)
    ensure_station(
        conn, settings.station_id, settings.station_name, created_at=now, is_local=True
    )
    rebuild(conn)

    clock = load_clock(conn, settings.station_id)
    system_id = ensure_system_named(
        conn,
        args.system,
        entry_point=args.entry,
        station_id=settings.station_id,
        hlc=clock.now(),
        created_at=now,
        author=settings.station_name,
    )
    rebuild(conn)

    result = scan_tree(
        transport,
        args.entry,
        system_id=system_id,
        max_slots=args.max_slots,
        progress=progress,
    )
    summary = apply_scan(
        conn,
        result,
        station_id=settings.station_id,
        system_id=system_id,
        clock=clock,
        author=settings.station_name,
    )
    save_clock(conn, clock)

    print(f"scan      : {summary.scan_id}")
    print(f"status    : {result.status}")
    print(f"written   : {summary.observations} (unchanged: {summary.unchanged})")
    print(f"devices   : +{summary.devices_created}")
    print(f"state     : {summary.state_changes} change(s)")
    print(f"placement : {summary.placement_changes} change(s)")
    print(f"conflicts : {summary.conflicts}")
    conn.close()
    return 0 if result.status != "failed" else 3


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

    gui = sub.add_parser("gui", help="open the desktop application")
    gui.set_defaults(handler=cmd_gui)

    scan = sub.add_parser("scan", help="scan one chassis and store the delta")
    scan.add_argument("--entry", required=True, help="entry point IP or CIP path")
    scan.add_argument("--system", help="system name (required unless --dry-run)")
    scan.add_argument("--dry-run", action="store_true", help="print observations, do not write")
    scan.add_argument("--max-slots", type=int, help="override the number of slots to probe")
    scan.add_argument("--path", help="database path override")
    scan.set_defaults(handler=cmd_scan)

    migrate = sub.add_parser("migrate", help="import data from legacy applications")
    migrate_sub = migrate.add_subparsers(dest="migrate_command", required=True)
    cip_irt = migrate_sub.add_parser("cip-irt", help="import CIP_IRT snapshots")
    cip_irt.add_argument("source", help="a .data file or a directory with them")
    cip_irt.add_argument("--comments", help="path to the legacy comments.txt")
    cip_irt.add_argument(
        "--with-history",
        action="store_true",
        help="also import every snapshot from prev/ (chronological)",
    )
    cip_irt.add_argument(
        "--systems-only",
        action="store_true",
        help="import only system names and entry points, no scans or devices",
    )
    cip_irt.add_argument("--dry-run", action="store_true", help="parse and report only")
    cip_irt.add_argument("--path", help="database path override")
    cip_irt.set_defaults(handler=cmd_migrate)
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
