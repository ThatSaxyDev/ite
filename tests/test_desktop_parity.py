from __future__ import annotations

import json

from ite.remote.protocol import MAX_REMOTE_TRANSCRIPT_MESSAGES, desktop_history


def test_paged_tool_metadata_and_hidden_call_boundary():
    events = [
        {"message": {"role": "assistant", "tool_calls": [
            {"id": "id1", "function": {"name": "shell", "arguments": {"command": "ls"}}},
        ]}},
        {"message": {"role": "tool", "tool_call_id": "id1", "content": "out",
                     "tool_ui": {"elapsed_seconds": 1.5, "exit_code": 1, "error": "failed",
                                 "metadata": {"command": "ls"}}}},
    ] + [{"message": {"role": "system", "content": "hidden"}}] * (MAX_REMOTE_TRANSCRIPT_MESSAGES - 1)
    page = desktop_history(events)
    assert page["history_before"] == 1
    entry, = page["transcript"]
    assert entry["offset"] == 1
    ui = entry["tool_ui"]
    assert ui["command"] == json.loads(ui["arguments"])["command"] == "ls"
    assert ui["name"] == "shell"
    assert ui["elapsed_seconds"] == 1.5
    assert ui["exit_code"] == 1
    assert not ui["success"]
    assert desktop_history(events, 1) == {"history_before": 0, "transcript": []}


def test_desktop_multipart_history_skips_images_and_preserves_long_replies():
    text = "long" * 4000
    page = desktop_history([
        {"message": {"role": "user", "content": [
            {"type": "image_url", "image_url": "binary"},
            {"type": "text", "text": "prompt"},
        ]}},
        {"message": {"role": "assistant", "content": text}},
    ])
    assert [item["content"] for item in page["transcript"]] == ["prompt", text]


def test_large_write_preserves_target_and_omits_sensitive_fields():
    args = {"content": "x" * 50000, "path": "src/main.rs", "api_key": "hidden"}
    history = desktop_history([
        {"message": {"role": "assistant", "tool_calls": [
            {"id": "w", "function": {"name": "write_file", "arguments": json.dumps(args)}},
        ]}},
        {"message": {"role": "tool", "tool_call_id": "w", "content": "ok"}},
    ])
    fields = json.loads(history["transcript"][0]["tool_ui"]["arguments"])
    assert fields["path"] == "src/main.rs"
    assert "api_key" not in fields
