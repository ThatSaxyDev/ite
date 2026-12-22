from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from ite.agent.events import AgentEvent

REMOTE_PROTOCOL_VERSION = 1
MAX_REMOTE_TRANSCRIPT_MESSAGES = 80
MAX_REMOTE_TEXT_CHARS = 2400
MAX_REMOTE_RECENT_TEXT_CHARS = 12000
MAX_REMOTE_RECENT_TRANSCRIPT_MESSAGES = 4

_REMOTE_SUPPRESSED_TOOL_ERRORS: dict[str, set[str]] = {
    "shell": {"Parameter 'command': Field required"},
    "read_file": {"Parameter 'path': Field required"},
    "read_json": {"Parameter 'path': Field required"},
    "read_toml": {"Parameter 'path': Field required"},
    "read_yaml": {"Parameter 'path': Field required"},
    "read_env": {"Parameter 'path': Field required"},
    "read_pdf": {"Parameter 'path': Field required"},
    "read_document": {"Parameter 'path': Field required"},
    "read_image": {"Parameter 'path': Field required"},
    "grep": {"Parameter 'pattern': Field required"},
    "write_file": {
        "Parameter 'path': Field required",
        "Parameter 'content': Field required",
        "Parameter 'path': Field required; Parameter 'content': Field required",
    },
    "edit": {
        "Parameter 'path': Field required",
        "Parameter 'new_string': Field required",
        "Parameter 'path': Field required; Parameter 'new_string': Field required",
    },
    "apply_patch": {"Parameter 'patch': Field required"},
    "memory": {"Parameter 'action': Field required"},
    "skills": {
        "Parameter '': Value error, skill is required for show, activate, and deactivate"
    },
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_iso_timestamp(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.astimezone().astimezone(timezone.utc)
    else:
        parsed = parsed.astimezone(timezone.utc)
    return parsed.isoformat()


def compact_text(value: Any, limit: int = MAX_REMOTE_TEXT_CHARS) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)].rstrip() + "…"


def json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_safe(item) for item in value]
    return str(value)


def _normalize_validation_error(value: Any) -> str:
    text = str(value or "").strip()
    if text.startswith("Error: "):
        text = text.removeprefix("Error: ").strip()
    if not text.startswith("Invalid parameters: "):
        return ""
    detail = text.removeprefix("Invalid parameters: ").strip()
    detail = detail.split("\n\nOutput:", 1)[0].strip()
    detail = detail.split("\nOutput:", 1)[0].strip()
    return detail


def _is_suppressible_tool_failure(
    tool_name: Any,
    error_text: Any,
    metadata: Any = None,
) -> bool:
    normalized_name = str(tool_name or "").strip()
    if not normalized_name:
        return False
    if isinstance(metadata, dict) and bool(metadata.get("suppressed")):
        return True
    detail = _normalize_validation_error(error_text)
    if not detail:
        return False
    return detail in _REMOTE_SUPPRESSED_TOOL_ERRORS.get(normalized_name, set())


def serialize_transcript_message(
    event: dict[str, Any],
    *,
    content_limit: int = MAX_REMOTE_TEXT_CHARS,
) -> dict[str, Any] | None:
    message = event.get("message") if isinstance(event, dict) else None
    if not isinstance(message, dict):
        return None
    role = str(message.get("role") or "").strip()
    if not role or role == "system":
        return None

    payload: dict[str, Any] = {
        "role": role,
        "created_at": normalize_iso_timestamp(event.get("created_at")),
    }

    content = message.get("content", "")
    if isinstance(content, str) and content.strip():
        payload["content"] = compact_text(content, content_limit)

    if role == "assistant":
        tool_calls = []
        for tool_call in message.get("tool_calls") or []:
            if not isinstance(tool_call, dict):
                continue
            function = tool_call.get("function") or {}
            tool_calls.append(
                {
                    "id": str(tool_call.get("id") or ""),
                    "name": str(function.get("name") or ""),
                    "arguments": compact_text(function.get("arguments") or "", 800),
                }
            )
        if tool_calls:
            payload["tool_calls"] = tool_calls

    if role == "tool":
        tool_ui = message.get("tool_ui") if isinstance(message.get("tool_ui"), dict) else {}
        tool_name = str(tool_ui.get("name") or message.get("name") or "").strip()
        metadata = tool_ui.get("metadata") if isinstance(tool_ui.get("metadata"), dict) else None
        error_text = tool_ui.get("error")
        if error_text is None:
            error_text = tool_ui.get("output")
        if error_text is None:
            error_text = message.get("content", "")
        if _is_suppressible_tool_failure(tool_name, error_text, metadata):
            return None
        payload["tool_call_id"] = str(message.get("tool_call_id") or "")
        payload["name"] = tool_name
        payload["tool_ui"] = {
            "name": tool_name,
            "success": bool(tool_ui.get("success")),
            "metadata": metadata or {},
            "command": compact_text(tool_ui.get("command") or "", 800),
            "output": compact_text(tool_ui.get("output") or "", content_limit),
            "error": compact_text(tool_ui.get("error") or "", content_limit),
        }

    return payload


def build_remote_transcript(
    events: list[dict[str, Any]],
    *,
    max_messages: int = MAX_REMOTE_TRANSCRIPT_MESSAGES,
) -> list[dict[str, Any]]:
    window = events[-max_messages:]
    eligible_event_indexes = [
        index
        for index, event in enumerate(window)
        if serialize_transcript_message(event) is not None
    ]
    recent_indexes = set(eligible_event_indexes[-MAX_REMOTE_RECENT_TRANSCRIPT_MESSAGES:])

    serialized: list[dict[str, Any]] = []
    for index, event in enumerate(window):
        entry = serialize_transcript_message(
            event,
            content_limit=(
                MAX_REMOTE_RECENT_TEXT_CHARS
                if index in recent_indexes
                else MAX_REMOTE_TEXT_CHARS
            ),
        )
        if entry is not None:
            serialized.append(entry)
    return serialized


def serialize_agent_event(
    event: AgentEvent,
    *,
    session_id: str,
    turn_id: int,
) -> dict[str, Any]:
    return {
        "protocol_version": REMOTE_PROTOCOL_VERSION,
        "session_id": session_id,
        "turn_id": turn_id,
        "timestamp": utc_now_iso(),
        "event": {
            "type": event.type.value,
            "data": json_safe(event.data),
        },
    }


def serialize_approval_request(
    *,
    request_id: str,
    tool_name: str,
    description: str,
    command: str | None,
    diff: str | None,
    session_id: str,
) -> dict[str, Any]:
    return {
        "protocol_version": REMOTE_PROTOCOL_VERSION,
        "request_id": request_id,
        "session_id": session_id,
        "tool_name": tool_name,
        "description": compact_text(description, 6000),
        "command": compact_text(command or "", 2000) or None,
        "diff": compact_text(diff or "", 12000) or None,
        "timestamp": utc_now_iso(),
    }


def serialize_plan_question_request(
    *,
    request_id: str,
    session_id: str,
    question: str,
    options: list[str],
    recommended_index: int | None,
    allow_free_text: bool,
    question_number: int,
) -> dict[str, Any]:
    return {
        "protocol_version": REMOTE_PROTOCOL_VERSION,
        "request_id": request_id,
        "session_id": session_id,
        "question": compact_text(question, 4000),
        "options": [compact_text(option, 600) for option in options[:4]],
        "recommended_index": recommended_index,
        "allow_free_text": bool(allow_free_text),
        "question_number": int(question_number),
        "timestamp": utc_now_iso(),
    }


def serialize_plan_ready_request(
    *,
    request_id: str,
    session_id: str,
    plan_text: str,
    question_count: int,
) -> dict[str, Any]:
    return {
        "protocol_version": REMOTE_PROTOCOL_VERSION,
        "request_id": request_id,
        "session_id": session_id,
        "plan_text": compact_text(plan_text, 12000),
        "question_count": int(question_count),
        "timestamp": utc_now_iso(),
    }


def desktop_history(events: list[dict[str, Any]], before: int | None = None) -> dict[str, Any]:
    """Page local history by raw event offset, including invisible events in the cursor."""
    end = len(events) if before is None else min(len(events), max(0, before))
    start = max(0, end - MAX_REMOTE_TRANSCRIPT_MESSAGES)
    calls: dict[str, dict[str, Any]] = {}
    entries = []
    # The first result on a page can belong to an earlier assistant batch.
    for i in range(max(0, start - MAX_REMOTE_TRANSCRIPT_MESSAGES), end):
        event = events[i]
        message = event.get("message") or {}
        for call in message.get("tool_calls") or []:
            if isinstance(call, dict) and call.get("id"):
                calls[str(call["id"])] = call.get("function") or {}
        if i < start:
            continue
        entry = serialize_transcript_message(event, content_limit=MAX_REMOTE_RECENT_TEXT_CHARS)
        if entry is None:
            continue
        entry["offset"] = i
        content = message.get("content")
        if isinstance(content, list):
            content = "\n".join(str(part.get("text") or "") for part in content
                                if isinstance(part, dict) and part.get("type") == "text")
        if entry["role"] == "tool":
            ui = entry["tool_ui"]
            raw = message["tool_ui"] if isinstance(message.get("tool_ui"), dict) else {}
            call = calls.get(entry["tool_call_id"], {})
            ui["name"] = ui["name"] or str(call.get("name") or "tool")
            arguments = call.get("arguments") or ""
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except (ValueError, RecursionError):
                    arguments = {}
            fields = {}
            if isinstance(arguments, dict):
                # Keep identifiers even when a write contains an entire file.
                for key in ("path", "file_path", "command", "pattern", "query", "url", *arguments):
                    if key not in arguments or key in fields:
                        continue
                    if key.lower() in {"api_key", "apikey", "token", "password", "secret",
                                       "headers", "env", "authorization", "access_token", "refresh_token"}:
                        continue
                    value = arguments[key]
                    if isinstance(value, str) and len(value) > 2048:
                        value = compact_text(value, 2048)
                    candidate = {**fields, key: value}
                    if len(json.dumps(candidate, ensure_ascii=False)) <= 4096:
                        fields = candidate
                    if len(fields) >= 24:
                        break
            ui["arguments"] = json.dumps(fields, ensure_ascii=False)
            ui["exit_code"] = raw.get("exit_code")
            ui["elapsed_seconds"] = raw.get("elapsed_seconds")
            ui["diff"] = compact_text(raw.get("diff") or "", MAX_REMOTE_RECENT_TEXT_CHARS)
            ui["command"] = ui["command"] or compact_text(ui["metadata"].get("command") or "", 4096)
            ui["success"] = bool(raw.get("success", not ui["error"] and ui["exit_code"] in (0, None)))
            if not ui["output"] and not ui["error"]:
                ui["output"] = compact_text(content or "", MAX_REMOTE_RECENT_TEXT_CHARS)
            ui["truncated"] = bool(raw.get("truncated")) or (
                not raw.get("output") and len(str(content or "")) > MAX_REMOTE_RECENT_TEXT_CHARS
            ) or any(
                len(str(raw.get(key) or "")) > MAX_REMOTE_RECENT_TEXT_CHARS
                for key in ("output", "diff", "error")
            )
            entry.pop("content", None)
        elif isinstance(content, str) and content.strip():
            entry["content"] = content
        else:
            continue
        entries.append(entry)
    return {"transcript": entries, "history_before": start}
