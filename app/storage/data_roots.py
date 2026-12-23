"""Per-user discovery hints. All run facts remain in the run directories."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def _registry_path() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME", ""))
    if not base.is_absolute():
        base = Path.home() / ".local" / "state"
    return base / "gene-agent" / "roots.json"


def registered_data_roots() -> list[str]:
    """Read without creating files or probing possibly offline mounts."""
    path = _registry_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    roots = payload.get("roots") if isinstance(payload, dict) else None
    if not isinstance(roots, list) or not all(
        isinstance(root, str) and Path(root).is_absolute() and "\x00" not in root
        for root in roots
    ):
        raise ValueError(f"invalid data root registry: {path}")
    return list(dict.fromkeys(roots))


def register_data_root(data_root: Path) -> None:
    """Serialize writers on a stable lock, publishing a complete snapshot."""
    path = _registry_path()
    root = str(data_root.resolve())
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        roots = registered_data_roots()
        if root in roots:
            return
        roots.append(root)
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as tmp:
            temporary = Path(tmp.name)
            try:
                json.dump({"roots": roots}, tmp, ensure_ascii=False, indent=2)
                tmp.write("\n")
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
