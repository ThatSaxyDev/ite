"""Continue the current conversation in a new session."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ite.tools.base import Tool, ToolInvocation, ToolKind, ToolResult


class ForkSessionParams(BaseModel):
    reason: str | None = Field(
        default=None,
        description="Short note describing why the conversation is being continued.",
    )


class ForkSessionTool(Tool):
    name = "fork_session"
    description = (
        "Continue the current conversation in a new session. Writes a brief "
        "summarising the objective, what is already done, the current state, and "
        "the next step, and uses it as the first message of the new session. Use "
        "this when the user asks to carry the work into a new session or thread. "
        "The switch happens after the current turn ends, so do not stop working "
        "in this turn."
    )
    kind = ToolKind.READ

    def __init__(self, config) -> None:
        super().__init__(config)
        self._session: Any = None

    def set_session(self, session: Any) -> None:
        self._session = session

    @property
    def schema(self) -> type[BaseModel]:
        return ForkSessionParams

    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        session = self._session
        if session is None:
            return ToolResult.error_result("No active session to continue.")

        from ite.agent.session_manager import SessionManager

        snapshot, error = await session.build_handoff_snapshot(
            workspace_path=str(Path(self.config.cwd).resolve())
        )
        if snapshot is None:
            return ToolResult.error_result(
                error or "Could not prepare the handoff for a new session."
            )
        SessionManager().save_session(snapshot)

        # The UI performs the actual switch at the next safe point (between
        # turns); swapping here would mutate the session under a running turn.
        session.pending_fork_session_id = snapshot.session_id

        reason = ""
        params = invocation.params if isinstance(invocation.params, dict) else {}
        raw_reason = params.get("reason")
        if isinstance(raw_reason, str) and raw_reason.strip():
            reason = f" Reason: {raw_reason.strip()}"

        return ToolResult.success_result(
            "Prepared the opening message for a new session and queued the "
            f"switch ({snapshot.session_id}). The user moves there once this "
            "turn finishes; keep working normally until then."
            f"{reason}"
        )
