"""Session persistence for the headless runtime.

The desktop and the TUI share one on-disk session store, so these tests pin the
seam: a headless turn must leave a snapshot behind, `serve --resume` must find
it, and a switch must refuse a session from another workspace.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ite.agent import session_manager as session_manager_module
from ite.agent.session_manager import SessionManager, SessionSnapshot
from ite.client.response import TokenUsage
from ite.remote.host import HeadlessRuntimeHost


def _host(workspace: Path, *, session_id: str = "active", turn_count: int = 2) -> HeadlessRuntimeHost:
    host = HeadlessRuntimeHost(
        config=SimpleNamespace(model_name="test-model", cwd=workspace),
        cwd=workspace,
    )
    host._session = SimpleNamespace(  # noqa: SLF001 - stands in for a live Session
        session_id=session_id,
        name="Active thread",
        turn_count=turn_count,
    )
    return host


def _snapshot(session_id: str, workspace: Path, *, turn_count: int = 1) -> SessionSnapshot:
    now = datetime.now()
    return SessionSnapshot(
        session_id=session_id,
        created_at=now,
        updated_at=now,
        turn_count=turn_count,
        messages=[{"role": "user", "content": "hello"}],
        total_usage=TokenUsage(),
        workspace_path=str(workspace),
        name=f"thread {session_id}",
    )


def test_restore_session_picks_the_latest_saved_thread(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(session_manager_module, "get_data_dir", lambda: tmp_path / "data")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manager = SessionManager()
    manager.save_session(_snapshot("older", workspace, turn_count=1))
    manager.save_session(_snapshot("newer", workspace, turn_count=3))

    host = _host(workspace)

    snapshot = host._load_session_snapshot()  # noqa: SLF001
    assert snapshot is not None
    assert snapshot.session_id == "newer"

    explicit = host._load_session_snapshot("older")  # noqa: SLF001
    assert explicit is not None
    assert explicit.session_id == "older"


def test_restore_session_ignores_threads_from_another_workspace(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import asyncio

    monkeypatch.setattr(session_manager_module, "get_data_dir", lambda: tmp_path / "data")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    SessionManager().save_session(_snapshot("foreign", other))

    host = _host(workspace)

    assert asyncio.run(host.restore_session("foreign")) is False
    assert host._agent is None  # noqa: SLF001 - nothing was started


def test_open_sessions_lists_the_active_thread_first_and_dedupes(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(session_manager_module, "get_data_dir", lambda: tmp_path / "data")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manager = SessionManager()
    manager.save_session(_snapshot("active", workspace, turn_count=4))
    manager.save_session(_snapshot("older", workspace, turn_count=2))

    host = _host(workspace)
    entries = host._list_open_sessions("active", host._run_state)  # noqa: SLF001

    ids = [entry["session_id"] for entry in entries]
    assert ids[0] == "active"
    assert ids.count("active") == 1
    assert "older" in ids
    assert entries[0]["is_active"] is True
    assert next(e for e in entries if e["session_id"] == "older")["is_active"] is False


def test_switch_session_is_idempotent_and_rejects_unknown_ids(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import asyncio

    monkeypatch.setattr(session_manager_module, "get_data_dir", lambda: tmp_path / "data")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    host = _host(workspace)

    assert asyncio.run(host.switch_session("active")) is True
    assert asyncio.run(host.switch_session("does-not-exist")) is False
    assert asyncio.run(host.switch_session("")) is False


def test_save_session_skips_untouched_sessions(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import asyncio

    monkeypatch.setattr(session_manager_module, "get_data_dir", lambda: tmp_path / "data")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    host = _host(workspace, session_id="fresh", turn_count=0)
    host._session.context_manager = SimpleNamespace(message_count=0)  # noqa: SLF001

    asyncio.run(host.save_session())

    assert not list((tmp_path / "data" / "sessions").glob("*.json"))


def test_desktop_resume_skips_other_projects_but_includes_terminal_threads(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import asyncio
    from dataclasses import replace

    monkeypatch.setattr(session_manager_module, "get_data_dir", lambda: tmp_path / "data")
    manager = SessionManager()
    manager.save_session(_snapshot("terminal", tmp_path))
    manager.save_session(replace(_snapshot("other", tmp_path), project_id="other"))
    host = _host(tmp_path)
    host.roots = (tmp_path.resolve(),)
    host.project_id = "current"
    host._desktop_local = True
    assert host._load_session_snapshot().session_id == "terminal"
    assert not asyncio.run(host.restore_session("other"))
