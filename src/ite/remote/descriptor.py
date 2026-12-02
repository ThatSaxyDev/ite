from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ite.remote.security import remote_storage_dir


def descriptor_path() -> Path:
    """Where a loopback runtime advertises itself to local clients."""
    return remote_storage_dir() / "local.json"


def write_runtime_descriptor(
    info: dict[str, Any],
    *,
    workspace: Path,
    roots: tuple[Path, ...] | None = None,
    project_id: str = "",
    project_name: str = "",
) -> Path:
    """Write the discovery file for ``ite serve``, readable only by the user."""
    project_roots = [str(Path(item)) for item in (roots or (workspace,))]
    payload = {
        "protocol_version": info.get("protocol_version"),
        "transport": info.get("transport"),
        "exposure_mode": info.get("exposure_mode"),
        "host": info.get("display_host") or info.get("host"),
        "port": info.get("port"),
        "pair_code": info.get("pair_code"),
        "pair_code_expires_at": info.get("pair_code_expires_at"),
        "fingerprint": info.get("fingerprint"),
        "runtime_id": info.get("runtime_id"),
        "connect_uri": info.get("connect_uri"),
        "workspace": str(workspace),
        "roots": project_roots,
        "project_id": project_id,
        "project_name": project_name,
        "pid": os.getpid(),
        "updated_at": datetime.now(UTC).isoformat(),
    }
    path = descriptor_path()
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def read_runtime_descriptor() -> dict[str, Any] | None:
    try:
        return json.loads(descriptor_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def remove_runtime_descriptor() -> None:
    try:
        descriptor_path().unlink()
    except OSError:
        pass
