from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from textual.widget import Widget


def format_turn_duration(seconds: float) -> str:
    if seconds < 1:
        return f"{seconds * 1000:.0f} ms"
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes, remainder = divmod(round(seconds), 60)
    return f"{minutes}m {remainder:02d}s"


@dataclass
class TurnTiming:
    started_at: float
    model_rounds: int = 0
    reported_output_tokens: int = 0
    unreported_output_chars: int = 0
    streaming_output_chars: int = 0

    def finish_model_round(self, completion_tokens: int | None) -> None:
        if completion_tokens is not None and completion_tokens > 0:
            self.reported_output_tokens += completion_tokens
        else:
            self.unreported_output_chars += self.streaming_output_chars
        self.streaming_output_chars = 0

    def output_rate_label(self, elapsed: float) -> str:
        estimated_chars = self.unreported_output_chars + self.streaming_output_chars
        # Estimate once from the accumulated text length so chunk boundaries don't inflate the rate.
        output_tokens = self.reported_output_tokens + estimated_chars / 4
        rate = output_tokens / elapsed if elapsed > 0 else 0
        return f"{'~' if estimated_chars else ''}{rate:.0f} t/s"


@dataclass
class SessionRunState:
    active_turn_task: asyncio.Task | None = None
    active_turn_id: int = 0
    is_turn_running: bool = False
    timing: TurnTiming | None = None
    turn_had_error: bool = False
    turn_made_progress: bool = False
    goal_pause_requested: bool = False
    goal_turn_started_at_monotonic: float | None = None
    goal_turn_had_tool_progress: bool = False
    context_meter_floor_pct: int | None = None
    auto_resume_payload: dict[str, Any] | None = None
    failure_recovery_payload: dict[str, Any] | None = None
    failure_recovery_attempts: int = 0
    silent_recovery_active: bool = False
    queued_turn_payload: dict[str, Any] | None = None
    last_turn_payload: dict[str, Any] | None = None
    retryable_turn_payload: dict[str, Any] | None = None
    last_error_message: str | None = None
    running_shell_call_ids: set[str] = field(default_factory=set)
    running_subagent_call_ids: set[str] = field(default_factory=set)
    running_wait_subagent_call_ids: set[str] = field(default_factory=set)


@dataclass
class ShellSessionCardState:
    card: Widget
    name: str
    arguments: dict[str, Any]
    metadata: dict[str, Any]
    payload: str
    success: bool
    exit_code: int | None
