"""The host registry is disposable. Discovery reads the actual run histories."""

import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from app.entrypoints.run import main
from app.storage.data_roots import register_data_root
from app.storage.ledger import Ledger
from app.storage.paths import SessionPaths, ensure_data_layout, ensure_run_layout


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return tmp_path / "state/gene-agent/roots.json"


def _session(root, session_id="same", *, hour=10, outcome="completed"):
    paths = SessionPaths(root, session_id)
    ensure_run_layout(paths)
    ledger = Ledger(paths.run_dir)
    with patch(
        "app.storage.ledger._now", return_value=f"2026-01-01T{hour}:00:00+00:00"
    ):
        ledger.create_session(session_id, "control/input_manifest.yaml")
        ledger.record_stage_completed(
            session_id, "assembly", workflow_step_id="step-001-assembly"
        )
        if outcome:
            ledger.record_session_terminal(session_id, outcome=outcome, stage="done")
    return paths


def _listing(capsys, *args, code=0):
    assert main(["list", "--json", *map(str, args)]) == code
    return json.loads(capsys.readouterr().out)


def test_discovery_uses_terminal_order_and_root_qualified_identity(
    tmp_path, registry, capsys
):
    old = _session(tmp_path / "A", hour=11)
    new = _session(tmp_path / "B", hour=14)
    for root in (old.data_root, new.data_root, old.data_root / ".." / "A"):
        register_data_root(root)
    assert json.loads(registry.read_text()) == {
        "roots": [str(old.data_root), str(new.data_root)]
    }
    # Neither a later write nor a conflicting terminal may promote the older run.
    events = old.ledger_events_path
    extra = json.loads(events.read_text().splitlines()[-1])
    extra.update(sequence=4, stage="base_polish", timestamp="2026-02-01T12:00:00Z")
    extra["summary"]["outcome"] = "failed"
    with events.open("a") as handle:
        handle.write(json.dumps(extra) + "\n")
    result = _listing(capsys)
    assert "conflicting_session_terminal" in str(result["warnings"])
    recent, previous = result["runs"]
    assert recent["session_id"] == previous["session_id"] == "same"
    assert [recent["run_dir"], previous["run_dir"]] == [
        str(new.run_dir),
        str(old.run_dir),
    ]
    assert previous["last_stage"] == "assembly"
    assert previous["finished_at"] == "2026-01-01T11:00:00+00:00"
    assert previous["status"] == "completed"


def test_explicit_roots_and_empty_history_are_read_only(tmp_path, registry, capsys):
    assert _listing(capsys) == {"runs": [], "warnings": []}
    root = tmp_path / "older project"
    ensure_data_layout(root)
    assert _listing(capsys, "--data-dir", root) == {"runs": [], "warnings": []}
    assert not (root / "runs").exists()
    paths = _session(root, "waiting", outcome=None)
    ensure_run_layout(SessionPaths(root, "draft"))
    # Listing never reads or repairs the artifact index.
    paths.artifact_index_path.write_text("bad index\n")
    before = {p: p.stat().st_mtime_ns for p in root.rglob("*")}
    result = _listing(capsys, "--data-dir", root, "--data-dir", root)
    (row,) = result["runs"]
    assert row["status"] == "unfinished" and row["finished_at"] is None
    assert row["sample_ids"] == []
    assert not result["warnings"]
    assert main(["list", "--data-dir", str(root)]) == 0
    assert "waiting" in capsys.readouterr().out
    assert before == {p: p.stat().st_mtime_ns for p in root.rglob("*")}
    assert not registry.parent.exists()


def test_unreadable_history_is_isolated_and_never_rewritten(tmp_path, registry, capsys):
    valid = _session(tmp_path / "ok", outcome="failed")
    broken = _session(valid.data_root, "broken")
    broken.ledger_events_path.write_text("bad ledger\n")
    register_data_root(tmp_path / "offline")
    register_data_root(valid.data_root)
    result = _listing(capsys)
    assert [row["status"] for row in result["runs"]] == ["failed"]
    assert len(result["warnings"]) == 2
    assert not (tmp_path / "offline").exists()
    assert _listing(capsys, "--data-dir", tmp_path / "offline", code=1)["error"]
    registry.write_text("bad registry")
    assert _listing(capsys, code=1)["error"]
    assert _listing(capsys, "--data-dir", valid.data_root)["runs"]
    with pytest.raises(ValueError):
        register_data_root(valid.data_root)
    assert registry.read_text() == "bad registry"


def test_concurrent_registration_keeps_each_root_once(tmp_path, registry):
    roots = [tmp_path / str(i) for i in range(8)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(register_data_root, roots * 2))
    assert sorted(json.loads(registry.read_text())["roots"]) == sorted(map(str, roots))


def test_state_path_defaults_to_user_home_without_an_absolute_xdg_path(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", "relative")
    monkeypatch.chdir(tmp_path)
    register_data_root(tmp_path / "project")
    assert (tmp_path / ".local/state/gene-agent/roots.json").is_file()
    assert not (tmp_path / "relative").exists()
