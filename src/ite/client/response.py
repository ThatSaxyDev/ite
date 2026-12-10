from __future__ import annotations
from enum import Enum
from dataclasses import dataclass
from typing import Any
import json


@dataclass
class TextDelta:
    content: str

    def __str__(self):
        return self.content


class StreamEventType(str, Enum):
    TEXT_DELTA = "text_delta"
    MESSAGE_COMPLETE = "message_complete"
    ERROR = "error"
    RETRYING = "retrying"

    TOOL_CALL_START = "tool_call_start"
    TOOL_CALL_DELTA = "tool_call_delta"
    TOOL_CALL_COMPLETE = "tool_call_complete"


@dataclass
class TokenUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0

    def __add__(self, other: TokenUsage):
        return TokenUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
        )


@dataclass
class ToolCallDelta:
    call_id: str
    name: str | None
    arguments_delta: str | None = ""


@dataclass
class ToolCall:
    call_id: str
    name: str | None
    arguments: str | None = ""


@dataclass
class StreamEvent:
    type: StreamEventType
    text_delta: TextDelta | None = None
    reasoning_content: str | None = None
    error: str | None = None
    error_payload: dict[str, Any] | None = None
    finish_reason: str | None = None
    tool_call_delta: ToolCallDelta | None = None
    tool_call: ToolCall | None = None
    usage: TokenUsage | None = None
    usage_summary: dict[str, Any] | None = None


@dataclass
class ToolResultMessage:
    tool_call_id: str
    content: str
    is_error: bool = False
    content_parts: list[dict[str, Any]] | None = None

    def to_openai_message(self) -> dict[str, Any]:
        msg: dict[str, Any] = {
            "role": "tool",
            "tool_call_id": self.tool_call_id,
        }
        if self.content_parts:
            msg["content"] = self.content_parts
        else:
            msg["content"] = self.content
        msg["is_error"] = self.is_error
        return msg


def parse_tool_call_arguments(arguments_str: str) -> dict[str, Any]:
    if not arguments_str:
        return {}

    try:
        return json.loads(arguments_str)
    except json.JSONDecodeError:
        return {"raw_arguments": arguments_str}
