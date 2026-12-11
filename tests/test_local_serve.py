"""`ite serve`: a loopback runtime a local client can discover and pair with."""

from __future__ import annotations

import asyncio
import json
import ssl
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ite.config.config import Config, ModelConfig
from ite.remote import descriptor
from ite.remote.host import HeadlessRuntimeHost
from ite.remote.server import RemoteRuntimeServer


def _state() -> dict[str, Any]:
    return {
        "app": {"name": "iTE", "surface": "desktop"},
        "current_session": {"session_id": "s1", "title": "test"},
        "transcript": [],
    }


async def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


async def _allow() -> bool:
    return True


async def _send(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, frame: dict) -> None:
    writer.write(json.dumps(frame).encode("utf-8") + b"\n")
    await writer.drain()


async def _read(reader: asyncio.StreamReader) -> dict:
    line = await asyncio.wait_for(reader.readline(), timeout=5)
    assert line, "server closed the connection"
    return json.loads(line)


def test_local_serve_pairs_and_snapshots_over_loopback() -> None:
    asyncio.run(_pair_scenario())


async def _pair_scenario() -> None:
    server = RemoteRuntimeServer(
        state_provider=_state,
        submit_prompt=_noop,
        cancel_turn=_noop,
        access_checker=_allow,
        transport="direct",
    )
    info = await server.start_local(port=0)
    assert info["exposure_mode"] == "local"
    assert info["host"] == "127.0.0.1"
    assert info["transport"] == "direct"
    assert info["pair_code"]

    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", info["port"], ssl=context
    )
    try:
        await _send(
            reader,
            writer,
            {
                "type": "hello",
                "payload": {
                    "pair_code": info["pair_code"],
                    "device_id": "test-device",
                    "client_name": "pytest",
                    "platform": "test",
                },
            },
        )

        paired = await _read(reader)
        assert paired["type"] == "paired"
        assert paired["payload"]["token"]
        assert paired["payload"]["server"]["exposure_mode"] == "local"

        snapshot = await _read(reader)
        assert snapshot["type"] == "remote_state"
        assert snapshot["payload"]["app"]["surface"] == "desktop"
    finally:
        writer.close()
        await server.stop()


def test_descriptor_is_private_and_removes_itself(
    tmp_path: Path, monkeypatch
) -> None:
    target = tmp_path / "local.json"
    monkeypatch.setattr(descriptor, "descriptor_path", lambda: target)

    written = descriptor.write_runtime_descriptor(
        {
            "protocol_version": 1,
            "transport": "direct",
            "exposure_mode": "local",
            "display_host": "127.0.0.1",
            "port": 8137,
            "pair_code": "123456",
            "pair_code_expires_at": None,
            "fingerprint": "sha256:abc",
            "runtime_id": "rt_test",
            "connect_uri": "ite://127.0.0.1:8137",
        },
        workspace=tmp_path,
    )

    assert written == target
    assert target.stat().st_mode & 0o777 == 0o600

    data = descriptor.read_runtime_descriptor()
    assert data is not None
    assert data["port"] == 8137
    assert data["host"] == "127.0.0.1"
    assert data["workspace"] == str(tmp_path)
    assert data["pid"] > 0

    descriptor.remove_runtime_descriptor()
    assert descriptor.read_runtime_descriptor() is None


def test_desktop_catalog_settings_and_new_thread_over_loopback(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = Config(
            cwd=tmp_path, cloud_auth_enabled=False,
            model=ModelConfig(name="subq-savant-1.4", source_kind="bundled"),
        )
        host = HeadlessRuntimeHost.create(cwd=tmp_path, config=config, access_checker=_allow)
        server = await host.start(transport="direct")
        info = await server.start_local(port=0)
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        reader, writer = await asyncio.open_connection("127.0.0.1", info["port"], ssl=context)

        async def action(name: str, **payload: Any) -> tuple[dict, list[dict]]:
            await _send(reader, writer, {
                "type": "desktop_action",
                "request_id": name,
                "payload": {"action": name, **payload},
            })
            states = []
            while True:
                event = await _read(reader)
                if event["type"] == "remote_state":
                    states.append(event["payload"])
                if event.get("request_id") == name:
                    assert event["type"] == "desktop_result", event
                    return event["payload"], states

        try:
            await _send(reader, writer, {
                "type": "hello",
                "payload": {"pair_code": info["pair_code"], "device_id": "desktop-suite"},
            })
            assert (await _read(reader))["type"] == "paired"
            snapshot = (await _read(reader))["payload"]["current_session"]
            assert snapshot["reasoning_profile"]["levels"] == ["low", "high", "max"]
            first_session_id = snapshot["session_id"]
            catalog, _ = await action("catalog")
            assert "/agents" in {entry["name"] for entry in catalog["commands"]}
            account, _ = await action("account")
            assert account["account"]["state"] == "signed_out"
            inventory, _ = await action("inventory")
            assert "read_file" in inventory["inventory"]["tools"]
            result, states = await action("reasoning", effort="max")
            assert result["ok"]
            assert states[-1]["current_session"]["reasoning_effort"] == "max"

            host.session.increment_turn()
            host.session.context_manager.add_user_message("Saved thread")
            result, states = await action("new_thread")
            assert result["ok"]
            assert states[-1]["current_session"]["session_id"] != first_session_id
            assert states[-1]["transcript"] == []
            assert any(item["session_id"] == first_session_id for item in states[-1]["open_sessions"])
        finally:
            writer.close()
            await writer.wait_closed()
            await host.shutdown()

    with (
        patch("ite.remote.security.remote_storage_dir", return_value=tmp_path),
        patch("ite.memory.manager.get_data_dir", return_value=tmp_path),
        patch("ite.agent.session_manager.get_data_dir", return_value=tmp_path),
        patch("ite.remote.host.save_system_config") as save,
    ):
        asyncio.run(scenario())
    assert save.call_args.kwargs["reasoning_effort"] == "max"


def test_desktop_git_stage_and_commit_use_the_selected_workspace(tmp_path: Path) -> None:
    repo = tmp_path / "workspace"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "iTE Tests"], check=True)
    (repo / "example.txt").write_text("Sample change\n")
    (repo / "second.txt").write_text("Leave unstaged\n")

    async def scenario() -> None:
        host = HeadlessRuntimeHost.create(cwd=repo, config=Config(cwd=repo, cloud_auth_enabled=False))
        tree = (await host.desktop_action({"action": "working_changes"}))["working_changes"]
        assert any(item["path"] == "example.txt" and item["unstaged"] for item in tree["items"])
        updated = await host.desktop_action({"action": "git_stage", "path": "example.txt"})
        assert any(item["path"] == "example.txt" and item["staged"] for item in updated["working_changes"]["items"])
        result = await host.desktop_action({"action": "git_commit", "message": "Desktop test commit"})
        assert result["notice"] == "Committed changes."
        assert all(not item["staged"] for item in result["working_changes"]["items"])
        assert any(item["path"] == "second.txt" for item in result["working_changes"]["items"])

    asyncio.run(scenario())
