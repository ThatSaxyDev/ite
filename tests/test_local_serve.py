"""`ite serve`: a loopback runtime a local client can discover and pair with."""

from __future__ import annotations

import asyncio
import json
import ssl
from pathlib import Path
from typing import Any

from ite.remote import descriptor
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
