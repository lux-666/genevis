"""Read-only run discovery, without opening checkpoints or result artifacts."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.storage.data_roots import registered_data_roots
from app.storage.frozen_inputs import read_frozen_manifest
from app.storage.ledger import Ledger, project_session_terminal
from app.storage.paths import SessionPaths, validate_data_layout


def _timestamp(event: dict[str, Any]) -> str:
    instant = datetime.fromisoformat(event["timestamp"])
    if instant.tzinfo is None:
        raise ValueError("Ledger timestamp has no time zone")
    return instant.astimezone(timezone.utc).isoformat()


def _run_summary(paths: SessionPaths, warnings: list[str]) -> dict[str, Any] | None:
    if paths.ledger_dir.is_symlink() or paths.ledger_events_path.is_symlink():
        raise ValueError("linked Ledger path")
    events = Ledger(paths.run_dir).read_event_rows(paths.session_id)
    created = next((e for e in events if e["event_type"] == "session_created"), None)
    if not created:
        if events:
            raise ValueError("Ledger has no session_created event")
        return None

    terminal = project_session_terminal(events)
    row = terminal["canonical"] if terminal else None
    last_stage = None
    status = "unfinished"
    finished_at = None
    if row is not None:
        status = row["summary"].get("outcome")
        if status not in ("completed", "failed"):
            raise ValueError("invalid session terminal outcome")
        finished_at = _timestamp(row)
        last_stage = row.get("stage")
    if terminal and terminal["terminal_integrity"]:
        warnings.append(f"{paths.run_dir}: {terminal['terminal_integrity']['kind']}")
    if not last_stage or last_stage == "done":
        last_stage = next(
            (
                e["stage"]
                for e in reversed(events)
                if e["workflow_step_id"]
                and e["stage"]
                and (row is None or e["sequence"] < row["sequence"])
            ),
            None,
        )

    samples: list[str] = []
    if paths.frozen_inputs_path.exists():
        try:
            _, manifest = read_frozen_manifest(paths)
            ids = [manifest.sample_id, *(a.sample_id for a in manifest.assets)]
            samples = list(dict.fromkeys(sample for sample in ids if sample))
        except (OSError, ValueError):
            warnings.append(f"{paths.run_dir}: cannot verify sample information")
    return {
        "data_root": str(paths.data_root),
        "run_dir": str(paths.run_dir),
        "session_id": paths.session_id,
        "status": status,
        "created_at": _timestamp(created),
        "finished_at": finished_at,
        "last_stage": last_stage,
        "sample_ids": samples,
    }


def list_runs(data_dirs: list[str] | None = None) -> dict[str, Any]:
    """Read only the requested roots, or the user registry if none were given."""
    runs: list[dict[str, Any]] = []
    warnings: list[str] = []
    result: dict[str, Any] = {"runs": runs, "warnings": warnings}
    try:
        directories = data_dirs if data_dirs is not None else registered_data_roots()
    except (OSError, ValueError, RuntimeError) as exc:
        return {**result, "error": f"cannot read data root registry: {exc}"}

    visited: set[Path] = set()
    for directory in directories:
        try:
            if not directory.strip():
                raise ValueError("empty data root")
            root = Path(directory).expanduser().resolve()
            if root in visited:
                continue
            validate_data_layout(root)
            runs_dir = root / "runs"
            if runs_dir.is_symlink():
                raise ValueError("linked runs directory")
            try:
                children = sorted(runs_dir.iterdir())
            except FileNotFoundError:
                # A valid layout can predate its first session.
                children = []
        except (OSError, ValueError, RuntimeError) as exc:
            warnings.append(f"{directory}: {exc}")
            continue
        visited.add(root)
        for child in children:
            try:
                if child.is_symlink() or not child.is_dir():
                    continue
                run = _run_summary(SessionPaths(root, child.name), warnings)
                if run:
                    runs.append(run)
            except (OSError, ValueError, TypeError, OverflowError) as exc:
                warnings.append(f"{child}: {exc}")

    if directories and not visited:
        result["error"] = "no readable data roots"
    runs.sort(key=lambda r: (r["data_root"], r["session_id"]))
    runs.sort(key=lambda r: r["finished_at"] or r["created_at"], reverse=True)
    return result
