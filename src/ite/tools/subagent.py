import asyncio
import inspect
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from typing import Awaitable
from typing import Callable

from pydantic import BaseModel
from pydantic import Field

from ite.config.config import Config
from ite.tools.base import Tool
from ite.tools.base import ToolInvocation
from ite.tools.base import ToolMetadata
from ite.tools.base import ToolResult
from ite.tools.base import ToolRiskLevel


HANDOFF_FAILURE = "The subagent returned raw tool-call text without a usable result."
_RAW_TOOL_CALL_FRAGMENTS = re.compile(
    r'<\|SQML\|\s+parameter\b[^>]*>.*?</\|SQML\|\s+parameter\s*>'
    r'|</?\|SQML\|\s+(?:calls|invoke)\b[^>]*>'
    r'|<\|?tool_call\|?>.*?<\|?/tool_call\|?>',
    re.DOTALL,
)


def is_raw_tool_call_handoff(summary: str, findings: list[str], actions: list[str]) -> bool:
    """Recognize serialized calls that leaked into the final answer as text."""
    return (
        bool(summary.strip())
        and not findings
        and not actions
        and not _RAW_TOOL_CALL_FRAGMENTS.sub("", summary).strip()
    )


class SubagentParams(BaseModel):
    goal: str = Field(
        ..., description="The specific task or goal for the subagent to achieve"
    )


@dataclass
class SubagentDefinition:
    name: str
    description: str
    goal_prompt: str
    allowed_tools: list[str] | None = None
    max_turns: int = 20
    timeout_seconds: float = 600
    inactivity_timeout_seconds: float = 120
    retry_attempts: int = 1

    @classmethod
    def from_dict(cls, data: dict) -> "SubagentDefinition":
        """Create a SubagentDefinition from a parsed TOML dict."""
        required = ("name", "description", "goal_prompt")
        missing = [f for f in required if f not in data]
        if missing:
            raise ValueError(f"Missing required fields: {', '.join(missing)}")

        return cls(
            name=data["name"],
            description=data["description"],
            goal_prompt=data["goal_prompt"],
            allowed_tools=data.get("allowed_tools"),
            max_turns=data.get("max_turns", 20),
            timeout_seconds=data.get("timeout_seconds", 600),
            inactivity_timeout_seconds=data.get("inactivity_timeout_seconds", 120),
            retry_attempts=data.get("retry_attempts", 1),
        )


class SubagentTool(Tool):
    def __init__(
        self,
        config: Config,
        definition: SubagentDefinition,
        allowed_tools: list[str] | None = None,
        allows_mutation: bool | None = None,
    ):
        super().__init__(config)
        self.definition = definition
        self.allowed_tools = list(allowed_tools) if allowed_tools is not None else None
        self.allows_mutation = allows_mutation
        self._live_progress: dict[str, dict[str, Any]] = {}

    @property
    def name(self) -> str:
        return f"subagent_{self.definition.name}"

    @property
    def description(self) -> str:
        return self.definition.description

    schema = SubagentParams

    def get_metadata(self, params: dict[str, Any]) -> ToolMetadata:
        mutating = self.is_mutating(params)
        return ToolMetadata(
            mutating=mutating,
            risk_level=ToolRiskLevel.MEDIUM,
            allowed_in_plan_mode=not mutating,
            supports_subagent_use=False,
            output_schema={
                "type": "object",
                "required": ["status", "subagent", "termination", "tools_used", "summary"],
                "properties": {
                    "status": {"type": "string"},
                    "subagent": {"type": "string"},
                    "termination": {"type": "string"},
                    "tools_used": {"type": "array", "items": {"type": "string"}},
                    "summary": {"type": "string"},
                    "findings": {"type": "array", "items": {"type": "string"}},
                    "actions": {"type": "array", "items": {"type": "string"}},
                },
            },
        )

    def is_mutating(self, params: dict[str, Any]) -> bool:
        # Treat subagents as non-mutating in plan mode only when their effective
        # allowlist is fully read-only.
        if self.allows_mutation is not None:
            return self.allows_mutation

        allowed = self.allowed_tools if self.allowed_tools is not None else self.definition.allowed_tools
        if not allowed:
            return True

        # Fallback for direct construction in tests or callers that do not pass
        # registry-derived metadata. The registry path is authoritative.
        mutating_tools = {
            "write_file",
            "edit",
            "apply_patch",
            "shell",
            "memory",
            "todos",
            "web_search",
            "web_fetch",
            "mcp",
        }
        return any(tool in mutating_tools for tool in allowed)

    def _set_live_progress(
        self,
        *,
        call_id: str,
        message: str,
        child_session_id: str | None = None,
    ) -> None:
        text = str(message).strip()
        if not text:
            return
        now = datetime.now(timezone.utc).isoformat()
        state = self._live_progress.setdefault(
            call_id,
            {
                "current_activity": "",
                "last_update_at": None,
                "child_session_id": None,
                "activity_history": [],
            },
        )
        state["current_activity"] = text
        state["last_update_at"] = now
        if child_session_id:
            state["child_session_id"] = child_session_id
        history = state.setdefault("activity_history", [])
        if history and history[-1].get("message") == text:
            history[-1]["at"] = now
        else:
            history.append({"at": now, "message": text})
            if len(history) > 6:
                del history[:-6]

    def get_live_progress(self, call_id: str) -> dict[str, Any] | None:
        state = self._live_progress.get(call_id)
        return dict(state) if isinstance(state, dict) else None

    def clear_live_progress(self, call_id: str) -> None:
        self._live_progress.pop(call_id, None)

    async def _run_subagent_agent(
        self,
        *,
        prompt: str,
        subagent_config: Config,
        tool_calls: list[str],
        agent=None,
        progress_callback: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
        take_instructions=None,
    ) -> tuple[str, str | None, str | None, str | None, int]:
        from ite.agent.events import AgentEventType
        from ite.agent.agent import Agent

        final_response: str | None = None
        error: str | None = None
        terminate_response = "goal"
        child_session_id: str | None = None
        child_turn_count = 0
        read_calls: dict[str, str] = {}

        async def _consume_agent(run_agent: Agent) -> None:
            nonlocal final_response, error, terminate_response, child_session_id, child_turn_count
            if run_agent.session is not None:
                child_session_id = run_agent.session.session_id
                if progress_callback is not None and agent is None:
                    maybe = progress_callback(
                        {
                            "phase": "session_started",
                            "child_session_id": child_session_id,
                        }
                    )
                    if maybe is not None:
                        await maybe
            if take_instructions is not None:
                prompt_suffix = take_instructions()
            else:
                prompt_suffix = ""
            async for event in run_agent.run(prompt + prompt_suffix):
                if take_instructions is not None and event.type == AgentEventType.TOOL_CALL_COMPLETE:
                    instruction = take_instructions()
                    if instruction and run_agent.session and run_agent.session.context_manager:
                        run_agent.session.context_manager.add_system_message(
                            "User follow-up for this assignment:" + instruction
                        )
                if event.type == AgentEventType.MODEL_REQUEST_END and progress_callback is not None:
                    maybe = progress_callback({"phase": "usage", "tokens": event.data.get("total_tokens", 0)})
                    if maybe is not None:
                        await maybe
                if event.type == AgentEventType.TOOL_CALL_START:
                    tool_name = event.data.get("name")
                    tool_calls.append(tool_name)
                    if tool_name == "read_file" or (
                        tool_name == "assignment_files" and event.data.get("arguments", {}).get("action") == "read"
                    ):
                        arguments = event.data.get("arguments", {})
                        read_calls[str(event.data.get("call_id"))] = str(
                            next((arguments[key] for key in ("path", "file", "file_path", "filepath", "target") if arguments.get(key)), "")
                        )
                    if progress_callback is not None:
                        maybe = progress_callback(
                            {
                                "phase": "tool_call_start",
                                "tool_name": tool_name,
                                "arguments": event.data.get("arguments", {}),
                            }
                        )
                        if maybe is not None:
                            await maybe
                elif event.type == AgentEventType.TOOL_CALL_COMPLETE:
                    path = read_calls.pop(str(event.data.get("call_id")), "")
                    if path and event.data.get("success") and progress_callback is not None:
                        candidate = (subagent_config.cwd / path).resolve()
                        root = subagent_config.cwd.resolve()
                        if candidate.is_relative_to(root):
                            maybe = progress_callback({
                                "phase": "file_read", "path": str(candidate.relative_to(root)),
                            })
                            if maybe is not None:
                                await maybe
                elif event.type == AgentEventType.TEXT_COMPLETE:
                    if bool(event.data.get("final", True)):
                        final_response = event.data.get("content")
                    if progress_callback is not None:
                        maybe = progress_callback(
                            {
                                "phase": "text_complete",
                                "summary": event.data.get("content"),
                                "final": bool(event.data.get("final", True)),
                            }
                        )
                        if maybe is not None:
                            await maybe
                elif event.type == AgentEventType.AGENT_END:
                    if final_response is None:
                        final_response = event.data.get("response")
                    if progress_callback is not None:
                        maybe = progress_callback(
                            {
                                "phase": "agent_end",
                                "summary": final_response,
                            }
                        )
                        if maybe is not None:
                            await maybe
                elif event.type == AgentEventType.AGENT_ERROR:
                    terminate_response = "error"
                    error = event.data.get("error", "Unknown error")
                    if final_response is None:
                        final_response = f"Sub-agent failed: {error}"
                    if progress_callback is not None:
                        maybe = progress_callback(
                            {
                                "phase": "agent_error",
                                "error": error,
                            }
                        )
                        if maybe is not None:
                            await maybe
                    break
            if run_agent.session is not None:
                child_turn_count = run_agent.session.turn_count

        if agent is not None:
            await _consume_agent(agent)
        else:
            async with Agent(subagent_config) as child_agent:
                await _consume_agent(child_agent)

        return terminate_response, final_response, error, child_session_id, child_turn_count

    def _normalize_response_payload(self, response_text: str) -> tuple[str, list[str], list[str]]:
        """Extract summary, findings, actions from subagent response."""
        text = (response_text or "").strip()
        if not text:
            return "No response", [], []

        try:
            parsed = json.loads(text)
        except Exception:
            parsed = None

        # Special case: init_investigator returns AGENTS.md content which may look like JSON
        # but should be treated as raw text (the markdown contains code blocks that parse as JSON)
        # If "# AGENTS.md" appears anywhere in the text, treat it as the raw summary
        if "# AGENTS.md" in text or text.startswith("# "):
            findings: list[str] = []
            actions: list[str] = []
            for line in text.splitlines():
                stripped = line.strip()
                lower = stripped.lower()
                if lower.startswith(("finding:", "- finding:", "* finding:")):
                    findings.append(stripped.split(":", 1)[-1].strip())
                if lower.startswith(("action:", "- action:", "* action:", "next:", "- next:")):
                    actions.append(stripped.split(":", 1)[-1].strip())
            return text, findings, actions

        if isinstance(parsed, dict):
            summary = str(parsed.get("summary") or parsed.get("answer") or text).strip() or "No response"
            raw_findings = parsed.get("findings") or []
            raw_actions = parsed.get("actions") or parsed.get("next_steps") or []
            findings = [str(item).strip() for item in raw_findings if str(item).strip()]
            actions = [str(item).strip() for item in raw_actions if str(item).strip()]
            return summary, findings, actions

        findings = []
        actions = []
        for line in text.splitlines():
            stripped = line.strip()
            lower = stripped.lower()
            if lower.startswith(("finding:", "- finding:", "* finding:")):
                findings.append(stripped.split(":", 1)[-1].strip())
            if lower.startswith(("action:", "- action:", "* action:", "next:", "- next:")):
                actions.append(stripped.split(":", 1)[-1].strip())
        return text, findings, actions

    @staticmethod
    def _is_retryable_failure(terminate_response: str, error: str | None) -> bool:
        if terminate_response == "timeout":
            return True
        normalized = str(error or "").strip().lower()
        return "maximum turns" in normalized

    @staticmethod
    def _truncate_text(value: str | None, *, limit: int) -> str:
        text = str(value or "").strip()
        if len(text) <= limit:
            return text
        return text[: max(0, limit - 3)].rstrip() + "..."

    def _attempt_context_lines(self, attempt: dict[str, Any]) -> list[str]:
        lines: list[str] = []
        termination = str(attempt.get("termination") or "unknown").strip()
        error = str(attempt.get("error") or "").strip() or "none"
        lines.append(f"- Attempt {attempt.get('attempt')}: termination={termination} error={error}")

        summary_text = str(attempt.get("summary") or "").strip()
        if summary_text:
            lines.append(f"  Partial summary: {self._truncate_text(summary_text, limit=400)}")

        findings = [
            str(item).strip()
            for item in (attempt.get("findings") or [])
            if str(item).strip()
        ]
        if findings:
            lines.append(
                "  Partial findings: "
                + "; ".join(self._truncate_text(item, limit=160) for item in findings[:4])
            )

        actions = [
            str(item).strip()
            for item in (attempt.get("actions") or [])
            if str(item).strip()
        ]
        if actions:
            lines.append(
                "  Partial next actions: "
                + "; ".join(self._truncate_text(item, limit=160) for item in actions[:4])
            )

        partial_output = str(attempt.get("final_response") or "").strip()
        if partial_output and partial_output != summary_text:
            lines.append(f"  Partial output: {self._truncate_text(partial_output, limit=700)}")

        activities = attempt.get("activities") or []
        if isinstance(activities, list) and activities:
            lines.append(
                "  Recent activity: "
                + " -> ".join(
                    self._truncate_text(str(item).strip(), limit=120)
                    for item in activities[-8:]
                    if str(item).strip()
                )
            )

        tool_calls = attempt.get("tool_calls") or []
        if isinstance(tool_calls, list) and tool_calls:
            lines.append(
                "  Tools used: " + ", ".join(str(item).strip() for item in tool_calls if str(item).strip())
            )
        return lines

    @staticmethod
    def _short_target_path(path: str | None) -> str:
        text = str(path or "").strip()
        if not text:
            return ""
        trimmed = text.rstrip("/").strip()
        if not trimmed or trimmed == ".":
            return "the workspace"
        return Path(trimmed).name or trimmed

    @staticmethod
    def _tool_call_activity(tool_name: str, arguments: dict[str, Any]) -> str:
        path = SubagentTool._short_target_path(arguments.get("path"))
        pattern = str(arguments.get("pattern") or "").strip()

        if tool_name == "assignment_files":
            action = str(arguments.get("action") or "")
            if action == "patch":
                from ite.agent.subagent_workspace import PATCH_PAGE_BYTES

                offsets = arguments.get("offsets")
                if isinstance(offsets, list) and len(offsets) > 1:
                    return f"Reading {len(offsets)} diff pages."
                offset = offsets[0] if isinstance(offsets, list) and offsets else arguments.get("offset", 0)
                if isinstance(offset, int) and offset >= 0:
                    return f"Reading the diff, page {offset // PATCH_PAGE_BYTES + 1}."
                return "Reading the diff."
            if action == "review":
                return "Recording the review verdict."
            if action == "rename":
                destination = SubagentTool._short_target_path(arguments.get("destination"))
                return f"Renaming {path} to {destination}."
            verb = {
                "list": "Looking in", "read": "Reading", "create": "Creating",
                "update": "Editing", "delete": "Removing",
            }.get(action)
            return f"{verb} {path or 'workspace files'}." if verb else "Inspecting assigned files."
        if tool_name == "read_file":
            if path:
                return f"Reading {path}."
            return "Reading workspace files."
        if tool_name == "grep":
            if path and path != "the workspace" and pattern:
                return f"Searching {path} for `{pattern}`."
            if pattern:
                return f"Searching code for `{pattern}`."
            return "Searching code."
        if tool_name == "glob":
            raw_pattern = str(arguments.get("pattern") or "").strip()
            if raw_pattern:
                return f"Finding files matching `{raw_pattern}`."
            return "Finding files."
        if tool_name == "list_dir":
            if path and path != "the workspace":
                return f"Looking in {path}."
            return "Looking through the workspace."
        return f"Using {tool_name}."

    def _build_attempt_prompt(
        self,
        *,
        goal: str,
        prior_attempts: list[dict[str, Any]],
    ) -> str:
        if self.definition.name == "init_investigator" and goal.startswith("INIT_DRAFT_REVISION"):
            return (
                "Revise the supplied AGENTS.md draft only. Do not repeat repository "
                "discovery. Fix the stated validation issues, preserving supported "
                "facts and maintainer constraints. Remove unsupported commands/paths "
                "or read only their cited source if essential. Return ONLY complete "
                "Markdown starting with # AGENTS.md, no commentary or JSON.\n\n" + goal
            )
        # Special handling for init_investigator to ensure it acts decisively
        init_directive = ""
        if self.definition.name == "init_investigator":
            init_directive = """
MANDATORY DIRECTIVE FOR INITIALIZATION:
- You MUST immediately investigate the project and output AGENTS.md
- Do NOT ask the user any questions
- Do NOT say "I need more information" - discover what you can from the files
- Do NOT apologize or explain your limitations
- Return the complete Markdown document specified in your output rules
"""

        prompt = f"""You are a specialized sub-agent with a specific task to complete.

        {self.definition.goal_prompt}{init_directive}

        YOUR TASK:
        {goal}

        IMPORTANT:
        - Focus only on completing the specified task
        - Do not engage in unrelated actions
        - Once you have completed the task or have the answer, provide your final response
        - Be concise and direct in your output
        """

        if not prior_attempts:
            return prompt

        carryover_lines: list[str] = [
            "",
            "CONTINUATION CONTEXT FROM PRIOR ATTEMPT(S):",
            "- Continue from the work already completed below instead of restarting from scratch.",
            "- Reuse the inspected areas and activity trail when deciding the next step.",
            "- Treat prior partial findings and output as working notes that should be finished and refined.",
            "- Focus first on the unfinished parts that caused the prior attempt to stop.",
            "- Avoid redoing broad exploration unless it is necessary to finish the task.",
        ]
        for attempt in prior_attempts:
            carryover_lines.extend(self._attempt_context_lines(attempt))
        return prompt + "\n".join(carryover_lines)

    async def _execute_with_progress(
        self,
        invocation: ToolInvocation,
        progress_callback: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
        *, workspace=None, reviewer: bool = False, take_instructions=None, can_write=None,
    ) -> ToolResult:
        class _InactiveSubagentTimeout(Exception):
            pass

        params = SubagentParams(**invocation.params)
        if not params.goal:
            return ToolResult.error_result("No goal specified for subagent")

        config_dict = self.config.to_dict()

        is_init = self.definition.name == "init_investigator"
        is_init_revision = is_init and params.goal.startswith("INIT_DRAFT_REVISION")
        config_dict["max_turns"] = (
            min(4, self.config.init_max_turns) if is_init_revision
            else self.config.init_max_turns if is_init else self.definition.max_turns
        )
        # Subagents stay bounded: their turn ceiling is a real budget, and the
        # subagent runtime already retries with carried context on exhaustion.
        config_dict["continue_past_max_turns"] = False
        if is_init:
            # Initialization only uses local read tools; reconnecting every MCP
            # server and running hooks adds unrelated startup work.
            config_dict["mcp_servers"] = {}
            config_dict["hooks_enabled"] = False

        if self.allowed_tools is not None:
            config_dict["allowed_tools"] = self.allowed_tools
        elif self.definition.allowed_tools:
            config_dict["allowed_tools"] = self.definition.allowed_tools
        if is_init_revision:
            config_dict["allowed_tools"] = ["read_file"]

        config_dict["subagent_worker"] = True
        config_dict["mcp_servers"] = {}
        config_dict["hooks_enabled"] = False
        if workspace is not None:
            from ite.agent.subagent_workspace import PATCH_PAGE_BYTES

            config_dict["cwd"] = str(workspace.root)
            config_dict["project_roots"] = [str(workspace.root)]
            config_dict["allowed_tools"] = ["assignment_files"]
            if workspace.review_patch is not None:
                patch_pages = (len(workspace.review_patch) + PATCH_PAGE_BYTES - 1) // PATCH_PAGE_BYTES
                config_dict["max_turns"] = max(config_dict["max_turns"], min(80, patch_pages + 8))
            # The session authorizes the assignment's grant before creating the worker.
            # The private file tool independently validates every operation and path.
            config_dict["permissions"] = "automatic"
        elif self.config.allowed_tools is not None:
            config_dict["allowed_tools"] = [
                name for name in (config_dict.get("allowed_tools") or ())
                if name in self.config.allowed_tools
            ]
        if workspace is None:
            config_dict["sandbox"]["allowed_paths"] = []
            config_dict["project_roots"] = [str(invocation.cwd)]
            config_dict["permissions"] = "automatic"
            local_reads = {"read_file", "grep", "glob", "list_dir", "read_json", "read_toml", "read_yaml"}
            config_dict["allowed_tools"] = sorted(
                local_reads.intersection(config_dict.get("allowed_tools") or ())
            )
        if workspace is not None:
            from ite.agent.subagent_workspace import scoped_instructions

            instructions = scoped_instructions(
                workspace, existing=config_dict.get("developer_instructions") or "",
                max_bytes=self.config.agents_max_bytes,
            )
            config_dict["developer_instructions"] = instructions
        subagent_config = Config(**config_dict)

        all_tool_calls: list[str] = []
        final_response: str | None = None
        error: str | None = None
        terminate_response = "goal"
        started_at = datetime.now(timezone.utc)
        run_id = f"sa_{uuid.uuid4().hex[:12]}"
        child_session_id: str | None = None
        child_turn_count = 0
        live_call_id = str(invocation.call_id or "").strip()
        prior_attempts: list[dict[str, Any]] = []
        retries_used = 0
        attempts_run = 0

        if live_call_id:
            self._set_live_progress(
                call_id=live_call_id,
                message="Starting specialist session.",
            )

        attempt_activities: list[str] = []
        progress_loop = asyncio.get_running_loop()
        init_deadline = progress_loop.time() + (
            min(120, self.config.init_timeout_seconds) if is_init_revision
            else self.config.init_timeout_seconds
        )
        last_progress_at = progress_loop.time()

        async def tracked_progress(update: dict[str, Any]) -> None:
            nonlocal child_session_id, last_progress_at
            last_progress_at = progress_loop.time()
            if live_call_id:
                phase = str(update.get("phase") or "").strip()
                if phase == "session_started":
                    child_session_id = str(update.get("child_session_id") or "").strip() or child_session_id
                    self._set_live_progress(
                        call_id=live_call_id,
                        message="Session started.",
                        child_session_id=child_session_id,
                    )
                elif phase == "tool_call_start":
                    tool_name = str(update.get("tool_name") or "").strip()
                    arguments = update.get("arguments", {})
                    if tool_name:
                        message = self._tool_call_activity(
                            tool_name,
                            arguments if isinstance(arguments, dict) else {},
                        )
                        self._set_live_progress(
                            call_id=live_call_id,
                            message=message,
                        )
                        attempt_activities.append(message)
                elif phase == "text_complete":
                    self._set_live_progress(
                        call_id=live_call_id,
                        message="Drafted specialist response.",
                    )
                    attempt_activities.append("Drafted specialist response.")
                elif phase == "agent_error":
                    self._set_live_progress(
                        call_id=live_call_id,
                        message=str(update.get("error") or "Specialist failed.").strip(),
                    )
                    attempt_activities.append(str(update.get("error") or "Specialist failed.").strip())
                elif phase == "agent_end":
                    self._set_live_progress(
                        call_id=live_call_id,
                        message="Specialist finished.",
                    )
                    attempt_activities.append("Specialist finished.")
                elif phase == "retrying":
                    reason = str(update.get("reason") or "retry").strip()
                    attempt = int(update.get("attempt") or 0)
                    label = f"Retrying specialist after {reason}"
                    if attempt > 0:
                        label += f" (attempt {attempt})"
                    label += "."
                    self._set_live_progress(
                        call_id=live_call_id,
                        message=label,
                    )
                    attempt_activities.append(label)
            if progress_callback is not None:
                maybe = progress_callback(update)
                if maybe is not None:
                    await maybe

        from ite.agent.agent import Agent

        child = Agent(subagent_config)
        if workspace is not None and child.session is not None:
            from ite.agent.subagent_workspace import AssignmentFiles

            child.session.tool_registry.register(
                AssignmentFiles(subagent_config, workspace, reviewer=reviewer, can_write=can_write)
            )
        async with child as child_agent:
            if child_agent.session is not None:
                child_session_id = child_agent.session.session_id
                await tracked_progress(
                    {
                        "phase": "session_started",
                        "child_session_id": child_session_id,
                    }
                )

            for attempt_index in range(self.definition.retry_attempts + 1):
                attempts_run = attempt_index + 1
                tool_calls: list[str] = []
                attempt_activities = []
                prompt = self._build_attempt_prompt(
                    goal=params.goal,
                    prior_attempts=prior_attempts,
                )
                if workspace is not None:
                    prompt += "\nRead scope: " + ", ".join(workspace.read_scopes)
                    prompt += (
                        "\nUse assignment_files for this isolated checkout. Read the relevant "
                        "repository instructions. "
                        + ("Record the final verdict with assignment_files action=review."
                           if reviewer else "Use the granted file operations and describe the changes.")
                    )
                try:
                    runner_kwargs: dict[str, Any] = {
                        "prompt": prompt,
                        "subagent_config": subagent_config,
                        "tool_calls": tool_calls,
                    }
                    try:
                        parameters = inspect.signature(self._run_subagent_agent).parameters
                    except (TypeError, ValueError):
                        parameters = {}
                    if "agent" in parameters:
                        runner_kwargs["agent"] = child_agent
                    if "progress_callback" in parameters:
                        runner_kwargs["progress_callback"] = tracked_progress
                    if "take_instructions" in parameters:
                        runner_kwargs["take_instructions"] = take_instructions
                    last_progress_at = progress_loop.time()
                    runner_task = asyncio.create_task(self._run_subagent_agent(**runner_kwargs))
                    absolute_deadline = (
                        init_deadline if is_init
                        else progress_loop.time() + self.definition.timeout_seconds
                    )
                    inactivity_timeout = max(0.0, float(self.definition.inactivity_timeout_seconds))

                    while True:
                        now = progress_loop.time()
                        remaining_total = absolute_deadline - now
                        if remaining_total <= 0:
                            raise asyncio.TimeoutError

                        remaining_wait = remaining_total
                        if inactivity_timeout > 0:
                            remaining_inactive = (last_progress_at + inactivity_timeout) - now
                            if remaining_inactive <= 0:
                                raise _InactiveSubagentTimeout
                            remaining_wait = min(remaining_wait, remaining_inactive)

                        done, _pending = await asyncio.wait(
                            {runner_task},
                            timeout=remaining_wait,
                            return_when=asyncio.ALL_COMPLETED,
                        )
                        if runner_task in done:
                            (
                                terminate_response,
                                final_response,
                                error,
                                child_session_id,
                                child_turn_count,
                            ) = await runner_task
                            break
                        if inactivity_timeout > 0 and (progress_loop.time() - last_progress_at) >= inactivity_timeout:
                            raise _InactiveSubagentTimeout
                        continue
                except asyncio.CancelledError:
                    if "runner_task" in locals() and not runner_task.done():
                        runner_task.cancel()
                        await asyncio.gather(runner_task, return_exceptions=True)
                    raise
                except asyncio.TimeoutError:
                    terminate_response = "timeout"
                    final_response = "Sub-agent timed out"
                    error = "Sub-agent timed out"
                    if live_call_id:
                        self._set_live_progress(
                            call_id=live_call_id,
                            message="Specialist timed out.",
                            child_session_id=child_session_id,
                        )
                    attempt_activities.append("Specialist timed out.")
                    if "runner_task" in locals() and not runner_task.done():
                        runner_task.cancel()
                        await asyncio.gather(runner_task, return_exceptions=True)
                except _InactiveSubagentTimeout:
                    terminate_response = "timeout"
                    final_response = "Sub-agent timed out after no progress"
                    error = "Sub-agent timed out after no progress"
                    if live_call_id:
                        self._set_live_progress(
                            call_id=live_call_id,
                            message="Specialist timed out after no progress.",
                            child_session_id=child_session_id,
                        )
                    attempt_activities.append("Specialist timed out after no progress.")
                    if "runner_task" in locals() and not runner_task.done():
                        runner_task.cancel()
                        await asyncio.gather(runner_task, return_exceptions=True)
                except Exception as e:
                    terminate_response = "error"
                    error = str(e)
                    final_response = f"Sub-agent failed: {e}"
                    if live_call_id:
                        self._set_live_progress(
                            call_id=live_call_id,
                            message=str(e),
                            child_session_id=child_session_id,
                        )
                    attempt_activities.append(str(e))

                all_tool_calls.extend(tool_calls)
                partial_summary, partial_findings, partial_actions = self._normalize_response_payload(final_response or "")
                should_retry = (
                    attempt_index < self.definition.retry_attempts
                    and self._is_retryable_failure(terminate_response, error)
                    and (not is_init or progress_loop.time() < init_deadline)
                    and not is_init_revision
                )
                if not should_retry:
                    break
                retries_used += 1
                prior_attempts.append(
                    {
                        "attempt": attempt_index + 1,
                        "termination": terminate_response,
                        "error": error,
                        "final_response": final_response,
                        "summary": partial_summary,
                        "findings": partial_findings,
                        "actions": partial_actions,
                        "activities": attempt_activities,
                        "tool_calls": list(tool_calls),
                    }
                )
                if live_call_id:
                    self._set_live_progress(
                        call_id=live_call_id,
                        message=f"Continuing specialist after {terminate_response} (attempt {attempt_index + 2}).",
                        child_session_id=child_session_id,
                    )
                if progress_callback is not None:
                    maybe = progress_callback(
                        {
                            "phase": "retrying",
                            "attempt": attempt_index + 2,
                            "reason": terminate_response,
                        }
                    )
                    if maybe is not None:
                        await maybe
                error = None

        response_text = final_response or ""
        summary, findings, actions = self._normalize_response_payload(response_text)
        if (
            not error
            and terminate_response != "timeout"
            and is_raw_tool_call_handoff(summary, findings, actions)
        ):
            terminate_response = "handoff_failed"
            error = HANDOFF_FAILURE
            summary = ""
        finished_at = datetime.now(timezone.utc)
        duration_ms = max(
            0,
            int((finished_at - started_at).total_seconds() * 1000),
        )
        trace_payload = {
            "run_id": run_id,
            "subagent": self.definition.name,
            "parent_tool_call_id": invocation.call_id,
            "parent_session_id": invocation.session_id,
            "child_session_id": child_session_id,
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "duration_ms": duration_ms,
            "child_turn_count": child_turn_count,
            "tool_count": len(all_tool_calls),
            "attempt_count": attempts_run,
            "retries_used": retries_used,
            "recovered_after_retry": retries_used > 0 and not error and terminate_response != "timeout",
            "status": "ok" if not error and terminate_response != "timeout" else "error",
            "termination": terminate_response,
        }

        result_payload = {
            "status": trace_payload["status"],
            "subagent": self.definition.name,
            "termination": terminate_response,
            "tools_used": all_tool_calls,
            "summary": summary,
            "findings": findings,
            "actions": actions,
            "attempt_count": attempts_run,
            "retries_used": retries_used,
            "recovered_after_retry": trace_payload["recovered_after_retry"],
        }

        output = json.dumps(result_payload, indent=2)
        metadata = {
            "subagent_result": result_payload,
            "subagent_trace": trace_payload,
        }

        if terminate_response == "timeout":
            if live_call_id:
                self.clear_live_progress(live_call_id)
            return ToolResult.error_result(
                output=output,
                error=f"Sub-agent '{self.definition.name}' timed out",
                metadata=metadata,
            )

        if error:
            if live_call_id:
                self.clear_live_progress(live_call_id)
            return ToolResult.error_result(
                output=output,
                error=f"Sub-agent '{self.definition.name}' failed: {error}",
                metadata=metadata,
            )

        if live_call_id:
            self.clear_live_progress(live_call_id)
        return ToolResult.success_result(output, metadata=metadata)

    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        return await self._execute_with_progress(invocation, progress_callback=None)


CODEBASE_INVESTIGATOR = SubagentDefinition(
    name="codebase_investigator",
    description="Investigates the codebase to answer questions about code structure, patterns, and implementations",
    goal_prompt="""You are a codebase investigation specialist.
Your job is to explore and understand code to answer questions.
Use read_file, grep, glob, and list_dir to investigate.
Do NOT modify any files.""",
    allowed_tools=["read_file", "grep", "glob", "list_dir"],
    retry_attempts=2,
)

CODE_REVIEWER = SubagentDefinition(
    name="code_reviewer",
    description="Reviews code changes and provides feedback on quality, bugs, and improvements",
    goal_prompt="""You are a code review specialist.
Your job is to review code and provide constructive feedback.
Look for bugs, code smells, security issues, and improvement opportunities.
    Use read_file, list_dir and grep to examine the code.
Do NOT modify any files.""",
    allowed_tools=["read_file", "grep", "list_dir"],
    max_turns=30,
    timeout_seconds=600,
    inactivity_timeout_seconds=120,
    retry_attempts=2,
)

TOOLING_GUARDIAN = SubagentDefinition(
    name="tooling_guardian",
    description="Audits tool configuration, discovery health, and safety/routing integrity",
    goal_prompt="""You are a tooling integrity specialist.
Audit tool setup, safety boundaries, and runtime routing assumptions.
Focus on tool metadata correctness, discovery failures, and policy/risk gaps.
Return concrete findings and actions in concise bullets.""",
    allowed_tools=["read_file", "grep", "glob", "list_dir"],
    max_turns=40,
    timeout_seconds=600,
    inactivity_timeout_seconds=120,
    retry_attempts=2,
)

INIT_INVESTIGATOR = SubagentDefinition(
    name="init_investigator",
    description="Investigates repository evidence and drafts validated project instructions for /init",
    goal_prompt=r"""Investigate this repository and generate actionable AGENTS.md instructions.
Work autonomously, using only read-only tools. Stop when coverage is sufficient;
you do not need to spend the whole turn budget. Never invent paths or commands.

COVERAGE:
- Read existing AGENTS.md, overrides, and contributor/design guidance first.
  Preserve maintainer constraints when regenerating; obey directory exclusions.
- Discover workspace/package boundaries, manifests, README, CI and task scripts.
- Trace entry points and major modules. Sample representative source AND tests
  across important packages instead of imposing a fixed file sample count.
- Use targeted grep/glob queries to verify conventions and command definitions.
- Skip dependencies, build artifacts, generated files, binary files and secrets.
- For monorepos, cover major packages and reference detailed package guidance.
- Do not run builds/tests or write files: this command generates instructions.

OUTPUT:
Return ONLY the complete Markdown document, starting with "# AGENTS.md".
Do not wrap it in JSON or add an introduction. File-read evidence is recorded by
runtime tools, so you do not need to construct a separate evidence envelope.
Include Project Overview, Architecture, and Development Guidelines sections;
include Configuration when supported. Never invent paths or commands. Commands
must occur in or be defined by a source file you actually read. Use inline code
for commands and repository paths so they can be checked. Keep instructions
focused on working here rather than an exhaustive repository dump. Aim for
the shortest useful document: a tiny project may need less than 1 KiB; larger
projects may need 5-10 KiB or more. Length is not a quota. Reference existing
documentation for lengthy explanations. Do not propose hypothetical restructuring
or future build tooling; describe the current project and actionable workflow.
Respect the combined byte budget in your task, leaving room for inherited rules.
Revise complete sections to fit; never truncate or emit a failure as instructions.
If evidence is sparse, document what is known without claiming missing tooling.

""",
    allowed_tools=["read_file", "glob", "list_dir", "grep"],
    max_turns=40,
    timeout_seconds=600,
    inactivity_timeout_seconds=120,
    retry_attempts=1,
)

VERIFICATION_REVIEWER = SubagentDefinition(
    name="verification_reviewer",
    description="Validates proposed or implemented changes with regression-focused verification guidance",
    goal_prompt="""You are a verification specialist.
Inspect changed areas and propose the most effective checks/tests to validate behavior.
Prioritize regression, safety, and acceptance criteria coverage.
Return concise findings and executable next actions.""",
    allowed_tools=["read_file", "grep", "glob", "list_dir", "shell"],
    max_turns=12,
    timeout_seconds=360,
    inactivity_timeout_seconds=120,
    retry_attempts=1,
)


IMPLEMENTER = SubagentDefinition(
    name="implementer",
    description="Implements scoped CRUD in a managed worktree through spawn_subagent.",
    goal_prompt="Complete the implementation brief using only the granted assignment file operations.",
    allowed_tools=["read_file"],
    retry_attempts=0,
)


def get_default_subagent_definitions() -> list[SubagentDefinition]:
    return [
        CODEBASE_INVESTIGATOR,
        IMPLEMENTER,
        CODE_REVIEWER,
        TOOLING_GUARDIAN,
        INIT_INVESTIGATOR,
        VERIFICATION_REVIEWER,
    ]
