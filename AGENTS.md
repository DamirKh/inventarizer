# AGENTS.md

## Project

Inventarizer (`irt`) is a Python 3.12+ / SQLite inventory tracker for ControlNet /
EtherNet-IP industrial networks. It is event-sourced: scans and human decisions append
immutable facts, current state lives in rebuildable `proj_*` tables. Code and database
identifiers are English; README and `docs/` are Russian; UI strings are in
`src/irt/ui/i18n.py` (ru + en).

## Setup and commands

```bash
uv venv
uv pip install -e ".[scan,gui,dev]"
uv run pytest
uv run ruff check .
uv run irt db init
```

CI uses pip instead of uv and runs `python -m pytest` on Python 3.12/3.13 plus
`ruff check .`. Ruff uses line length 100 and rules `E,F,I,UP,B,SIM,RUF`; there is no
formatter or typecheck step.

Focused verification:

```bash
uv run pytest tests/test_schema.py
uv run pytest tests/test_scan_tree.py::test_anonymized_p33jar_golden_topology
uv run pytest tests/test_ui_smoke.py -k filter
```

Core tests run with only the `dev` extra. PyQt tests are in `tests/test_ui_smoke.py` and
`tests/test_busy.py`; they use `pytest.importorskip("PyQt6")`, so a plain dev install
silently skips them. They set `QT_QPA_PLATFORM=offscreen` themselves; on Linux they need
`libegl1 libgl1 libxkbcommon0` (as in the CI `ui` job).

## Architecture

- Entrypoints: CLI `src/irt/__main__.py` (`irt` script), GUI `src/irt/ui/`, persistence
  `src/irt/db/`, domain `src/irt/domain/`, scanner `src/irt/scan/`, legacy import
  `src/irt/migrate/`.
- Third-party imports stay in their layers: `pycomm3` only in `irt/scan/cip.py`, PyQt6
  only in `irt/ui/`. Domain, DB, and CLI must work with the standard library alone.
- Use `irt.db.connect.connect()` (enables foreign keys, WAL, `sqlite3.Row`) and
  `irt.db.connect.transaction()` instead of raw `sqlite3.connect()`.
- Scan writes go through `irt.db.apply.apply_scan()` inside one transaction; it computes
  deltas and refreshes projections.
- Append-only tables (`station`, `system`, `node`, `device`, `scan`, `observation`,
  `device_state`, `placement`, `declared`, `chassis_observation`, `node_binding`,
  `topology_event`, `l5x_import`, `expectation`) cannot be `UPDATE`d or `DELETE`d;
  triggers abort. Append a newer event instead. Only `proj_*` caches are disposable.
- Event order comes from HLC (`src/irt/domain/hlc.py`), not wall time. Timestamps are
  Unix milliseconds; HLC strings sort lexicographically.
- Addresses are CIP paths without a system name and allow only `bp/<n>` and `cnet/<n>`;
  the parent address is derived. Unknown segments must raise, not guess.
- Physical slot identity is `slot_key` (`s:<chassis serial>:<slot>`, `a:<address>`
  fallback), not the address. Device movement is a `slot_key` change. Chassis names
  belong to the chassis `device`, not its node.
- `empty` and `no_response` are different facts and must not be conflated.
- Tests that call `Settings.load()` must set `IRT_DATA_DIR` to a `tmp_path` first; loading
  writes `config.json` and creates `logs/`. Never commit `*.db`, `config.json`, or
  `comments.txt`.

## Schema changes

`src/irt/db/schema.sql` is the executable truth, even though its header still says
version 1. Fresh databases execute the whole file as migration v1, then each numbered
migration in `MIGRATIONS` (`src/irt/db/migrate.py`) still runs. A schema change therefore
needs all of:

1. Update `src/irt/db/schema.sql` with the final shape.
2. Bump `SCHEMA_VERSION` in `src/irt/__init__.py`.
3. Add the next numbered migration in `MIGRATIONS`, guarded to be idempotent against
   `schema.sql` (`_has_column`, `IF NOT EXISTS`, or equivalent).
4. Update `tests/test_schema.py` (currently asserts v19), `docs/schema-history.md`, and
   any version/behavior claims in `docs/architecture.md` and `README.md`.

## Scanner and fixtures

Scanner behavior is tested with `FakeTransport` and the anonymized golden fixture
`tests/data/p33jar_topology.json`; CI has no live PLC or industrial network. Add
fake-transport cases in `tests/test_scan_tree.py` for scanner changes rather than
requiring hardware. Remote/nested chassis, Flex, PCIC/RN15S, and redundancy edge cases
are documented in `docs/scan-analysis.md`.

## Packaging

The Windows installer is built with PyInstaller + Inno Setup and cannot be cross-compiled.
Use `build_win.ps1` on Windows or the `v*` tag workflow
(`.github/workflows/build-windows.yml`); normal development and tests do not need it.
