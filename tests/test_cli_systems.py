from __future__ import annotations

import pickle

from irt import __main__ as cli
from irt.config import Settings
from irt.db.connect import connect


def _write_config(path, items):
    with path.open("wb") as handle:
        pickle.dump(items, handle)


def test_systems_only_imports_names_and_entry_points(tmp_path, monkeypatch, capsys):
    source = tmp_path / "legacy"
    source.mkdir()
    _write_config(
        source / "main_prog.cfg",
        [
            {"system_name": "PlantA", "entry_point": "10.0.0.1"},
            {"system_name": "PlantB", "entry_point": "10.0.0.2"},
        ],
    )
    monkeypatch.setenv("IRT_DATA_DIR", str(tmp_path / "data"))

    assert cli.main(["migrate", "cip-irt", str(source), "--systems-only"]) == 0
    out = capsys.readouterr().out
    assert "created=2 skipped=0" in out

    settings = Settings.load()
    conn = connect(settings.db_path)
    rows = conn.execute(
        "SELECT value_json FROM proj_declared_latest "
        "WHERE entity_type = 'system' AND field = 'name' ORDER BY value_json"
    ).fetchall()
    names = [row["value_json"] for row in rows]
    assert names == ['"PlantA"', '"PlantB"']
    assert conn.execute("SELECT COUNT(*) FROM scan").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM device").fetchone()[0] == 0
    conn.close()

    assert cli.main(["migrate", "cip-irt", str(source), "--systems-only"]) == 0
    out = capsys.readouterr().out
    assert "created=0 skipped=2" in out


def test_systems_only_dry_run_does_not_create_a_database(tmp_path, monkeypatch, capsys):
    source = tmp_path / "legacy"
    source.mkdir()
    _write_config(
        source / "main_prog.cfg",
        [{"system_name": "PlantA", "entry_point": "10.0.0.1"}],
    )
    monkeypatch.setenv("IRT_DATA_DIR", str(tmp_path / "data"))

    assert (
        cli.main(["migrate", "cip-irt", str(source), "--systems-only", "--dry-run"])
        == 0
    )
    out = capsys.readouterr().out
    assert "PlantA: 10.0.0.1" in out
    assert not Settings.load().db_path.exists()
