from __future__ import annotations

import asyncio
import hashlib
import json
import ssl
import tempfile
from pathlib import Path
from unittest.mock import patch

from ite.remote.server import RemoteRuntimeServer


def test_real_tls_bridge_pairs_resumes_and_controls_same_runtime() -> None:
    asyncio.run(_roundtrip())


async def _roundtrip() -> None:
    prompts: list[str] = []
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        with patch("ite.remote.security.remote_storage_dir", return_value=root), \
             patch("ite.remote.server.remote_storage_dir", return_value=root):
            server = RemoteRuntimeServer(
                state_provider=lambda: {"current_session": {"session_id": "desktop-session"}},
                submit_prompt=prompts.append, cancel_turn=lambda: None,
            )
            info = await server.start(host="127.0.0.1")
            context = ssl.create_default_context(cafile=str(root / "bridge-cert.pem"))
            context.check_hostname = False  # Trust anchored to the test runtime's certificate.
            token = ""
            try:
                for attempt in range(2):
                    reader, writer = await asyncio.open_connection("127.0.0.1", info["port"], ssl=context)
                    certificate = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
                    assert "sha256:" + hashlib.sha256(certificate).hexdigest() == info["fingerprint"]
                    writer.write((json.dumps({"type": "hello", "payload": {
                        "device_id": "test-phone", "pair_code": server.pair_code if attempt == 0 else "",
                        "token": token,
                    }}) + "\n").encode())
                    await writer.drain()
                    paired = json.loads(await asyncio.wait_for(reader.readline(), 2))
                    assert paired["type"] == "paired"
                    token = paired["payload"]["token"]
                    state = json.loads(await asyncio.wait_for(reader.readline(), 2))
                    assert state["payload"]["current_session"]["session_id"] == "desktop-session"
                    writer.write(b'{"type":"submit_prompt","payload":{"message":"from phone"}}\n')
                    await writer.drain()
                    # State broadcasts may interleave with command acknowledgments.
                    async def read_ack() -> dict:
                        while True:
                            frame = json.loads(await reader.readline())
                            if frame["type"] == "command_ack":
                                return frame
                            assert frame["type"] == "remote_state"
                    ack = await asyncio.wait_for(read_ack(), 2)
                    assert ack["payload"]["ok"]
                    writer.close()
                    await writer.wait_closed()
                assert prompts == ["from phone", "from phone"]
            finally:
                await server.stop()
