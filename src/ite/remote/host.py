from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from typing import Awaitable
from typing import Callable

from ite.agent.agent import Agent
from ite.agent.events import AgentEvent, AgentEventType
from ite.agent.session import Session
from ite.agent.session_manager import SessionManager, SessionSnapshot
from ite.config.config import Config
from ite.config.loader import ensure_workspace_layout, load_config
from ite.remote.commands import is_slash_command, parse_command, run_headless_command
from ite.ui.tool_narrative import progress_label

from .protocol import (
    build_remote_transcript,
    serialize_agent_event,
    serialize_approval_request,
    serialize_plan_question_request,
    serialize_plan_ready_request,
)
from .server import RemoteRuntimeServer

logger = logging.getLogger(__name__)

_APPROVAL_TIMEOUT_SECONDS = 300.0
_PLAN_QUESTION_TIMEOUT_SECONDS = 600.0
_PLAN_READY_TIMEOUT_SECONDS = 600.0
_COMMAND_FEED_LIMIT = 30
_CHANGE_FEED_LIMIT = 30
_SHELL_TOOL_NAMES = {"shell", "run_shell", "bash", "terminal"}
_ACCESS_CACHE_SECONDS = 60.0


@dataclass
class HostRunState:
    active_turn_id: int = 0
    is_turn_running: bool = False
    turn_had_error: bool = False
    last_error_message: str = ""
    activity_label: str = ""
    activity_busy: bool = False


@dataclass
class HeadlessRuntimeHost:
    """Owns one agent session and exposes it to a :class:`RemoteRuntimeServer`.

    This is the no-TUI counterpart of the reup app's remote wiring: the same
    server frames, the same state payload, but driven by callbacks the mobile
    client sends over the relay. It deliberately supports a single active
    session, which matches the "attach to my runtime" model.
    """

    config: Config
    cwd: Path
    roots: tuple[Path, ...] = ()
    project_id: str = ""
    project_name: str = ""
    session_provider: Any = None
    access_checker: Callable[[], Awaitable[bool]] | None = None
    _session: Session | None = field(default=None, init=False)
    _agent: Agent | None = field(default=None, init=False)
    _server: RemoteRuntimeServer | None = field(default=None, init=False)
    _delegation_task: asyncio.Task[None] | None = field(default=None, init=False)
    _run_state: HostRunState = field(default_factory=HostRunState, init=False)
    _turn_task: asyncio.Task[None] | None = field(default=None, init=False)
    # Last activity label broadcast to clients, so a change is published exactly
    # once instead of on every streamed event.
    _published_activity_label: str = field(default="", init=False)
    _command_feed: list[dict[str, Any]] = field(default_factory=list, init=False)
    _change_feed: list[dict[str, Any]] = field(default_factory=list, init=False)
    _command_seq: int = field(default=0, init=False)
    # A UI surface a command asked the remote to open (e.g. a model picker).
    # Published in the state payload until the client clears it.
    _pending_command_ui: str = field(default="", init=False)
    _command_task: asyncio.Task[None] | None = field(default=None, init=False)
    _change_seq: int = field(default=0, init=False)
    _access_cache: tuple[bool, float] | None = field(default=None, init=False)
    # Last known GitHub link state for this tenant. Refreshed by the
    # github_* callbacks (broker + local `gh`), published in build_state so a
    # reconnecting app re-renders without another round-trip.
    _github_state: dict[str, Any] = field(default_factory=dict, init=False)

    @classmethod
    def create(
        cls,
        *,
        cwd: Path | None = None,
        config: Config | None = None,
        session_provider: Any = None,
        access_checker: Callable[[], Awaitable[bool]] | None = None,
        roots: tuple[Path, ...] | None = None,
        project_id: str = "",
        project_name: str = "",
    ) -> "HeadlessRuntimeHost":
        workspace = (cwd or Path.cwd()).resolve()
        project_roots = tuple(Path(item).resolve() for item in (roots or (workspace,)))
        if workspace not in project_roots:
            project_roots = (workspace, *project_roots)
        ensure_workspace_layout(workspace)
        # An explicit config is used as-is. `ite remote child` loads the workspace
        # config, applies the model the cloud provisioned, and passes it here —
        # re-loading would discard that and leave the runtime with no model, so
        # the app would report "no model" while inference failed with no creds.
        resolved_config = config if config is not None else load_config(cwd=workspace)
        return cls(
            config=resolved_config,
            cwd=workspace,
            roots=project_roots,
            project_id=project_id,
            project_name=project_name,
            session_provider=session_provider,
            access_checker=access_checker,
        )

    async def start(self, *, transport: str = "relay") -> RemoteRuntimeServer:
        if self._agent is None:
            await self._ensure_agent()
        server = RemoteRuntimeServer(
            state_provider=self.build_state,
            submit_prompt=self.submit_prompt,
            cancel_turn=self.cancel_turn,
            switch_session=self.switch_session,
            clear_command_ui=self.clear_command_ui,
            set_model=self.set_model,
            github_connect=self.github_connect,
            github_disconnect=self.github_disconnect,
            github_status=self.github_status,
            access_checker=self.access_checker or self._has_remote_access,
            transport=transport,
        )
        server.ensure_identity()
        self._server = server
        if self._delegation_task is None or self._delegation_task.done():
            self._delegation_task = asyncio.create_task(self._watch_delegation())
        return server

    async def _watch_delegation(self) -> None:
        previous = None
        while self._server is not None:
            session = self._session
            if session is not None and self._server.is_running:
                state = (session.session_id, session.subagent_runtime.live_state())
                if state != previous:
                    previous = state
                    await self._publish_state()
            await asyncio.sleep(0.35)

    @property
    def server(self) -> RemoteRuntimeServer:
        if self._server is None:
            raise RuntimeError("Host has not been started.")
        return self._server

    @property
    def session(self) -> Session | None:
        return self._session

    async def _ensure_agent(self, snapshot: SessionSnapshot | None = None) -> None:
        if self._agent is not None:
            return
        session = Session(config=self.config, session_provider=self.session_provider)
        if snapshot is not None:
            self._apply_snapshot_metadata(session, snapshot)
        agent = Agent(
            config=self.config,
            session=session,
            confirmation_callback=self.confirmation_callback,
            plan_question_callback=self.plan_question_callback,
        )
        await agent.__aenter__()
        if snapshot is not None:
            self._apply_snapshot_content(session, snapshot)
        self._session = agent.session
        self._agent = agent

    async def _has_remote_access(self) -> bool:
        now = time.monotonic()
        if self._access_cache is not None:
            cached, checked_at = self._access_cache
            if now - checked_at < _ACCESS_CACHE_SECONDS:
                return cached
        from ite.cloud.auth import get_remote_companion_access_status

        try:
            status = await asyncio.to_thread(
                get_remote_companion_access_status, self.config
            )
            valid = bool(getattr(status, "is_valid", False))
        except Exception:
            valid = False
        self._access_cache = (valid, now)
        return valid

    # ------------------------------------------------------------------ state

    def build_state(self) -> dict[str, Any]:
        session = self._session
        transcript: list[dict[str, Any]] = []
        if session is not None and session.context_manager is not None:
            transcript_state = session.context_manager.export_transcript_state()
            transcript = build_remote_transcript(
                transcript_state.get("events", [])
                if isinstance(transcript_state, dict)
                else []
            )

        session_id = str(getattr(session, "session_id", "") or "")
        run_state = self._run_state
        return {
            "app": {"name": "iTE", "surface": "cloud"},
            "project": {
                "id": self.project_id,
                "name": self.project_name,
                "roots": [str(root) for root in self.roots],
                "primary": str(self.cwd),
            },
            "current_session": {
                "session_id": session_id,
                "title": self._session_title(),
                "workspace": str(self.cwd),
                "model": str(self.config.model_name or ""),
                "approval_mode": str(self.config.approval.value),
                "plan_mode_enabled": bool(session.plan_mode_enabled) if session else False,
                "plan_phase": str(session.plan_phase) if session else "idle",
                "learning": session.learning.to_dict() if session else None,
                "active_turn_id": int(run_state.active_turn_id),
                "is_turn_running": bool(run_state.is_turn_running),
                "activity_label": str(run_state.activity_label or ""),
                "activity_busy": bool(run_state.activity_busy),
                "awaiting_shell_input": False,
                "turn_had_error": bool(run_state.turn_had_error),
                "last_error_message": str(run_state.last_error_message or ""),
                # A command asked for a surface the runtime cannot render (a
                # picker, a new thread). The client opens the matching modal.
                "pending_command_ui": str(self._pending_command_ui or ""),
            },
            "delegated_work": session.subagent_runtime.live_state() if session else [],
            "open_sessions": self._list_open_sessions(session_id, run_state),
            "transcript": transcript,
            "command_feed": list(self._command_feed),
            "change_feed": list(self._change_feed),
            "github": dict(self._github_state) if self._github_state else {"linked": False},
        }

    def _session_title(self) -> str:
        session = self._session
        if session is None:
            return "iTE Cloud Runtime"
        title = str(getattr(session, "name", "") or "").strip()
        return title or self.cwd.name or "iTE Cloud Runtime"

    def _list_open_sessions(
        self, active_session_id: str, run_state: HostRunState
    ) -> list[dict[str, Any]]:
        """The active session first, then what this project has on disk.

        The runtime serves one project, which may span several folders. Sessions
        saved by the TUI show up here, which is what makes a TUI thread openable
        from the desktop.
        """
        entries: list[dict[str, Any]] = []
        if active_session_id:
            entries.append(
                {
                    "session_id": active_session_id,
                    "title": self._session_title(),
                    "turn_count": int(getattr(self._session, "turn_count", 0) or 0),
                    "is_active": True,
                    "workspace": str(self.cwd),
                    "is_running": bool(run_state.is_turn_running),
                }
            )
        try:
            listed = SessionManager().list_sessions(
                workspace_path=self.cwd,
                workspace_paths=self.roots,
                project_id=self.project_id or None,
                include_legacy_unscoped=False,
            )
        except Exception:
            logger.exception("Could not list saved sessions")
            listed = []
        seen = {active_session_id} if active_session_id else set()
        for item in listed:
            session_id = str(item.get("session_id") or "").strip()
            if not session_id or session_id in seen:
                continue
            seen.add(session_id)
            entries.append(
                {
                    "session_id": session_id,
                    "title": str(item.get("name") or "").strip() or self.cwd.name,
                    "turn_count": int(item.get("turn_count", 0) or 0),
                    "is_active": False,
                    "workspace": str(item.get("workspace_path") or self.cwd),
                    "is_running": False,
                }
            )
        return entries

    # --------------------------------------------------------------- snapshots

    @staticmethod
    def _apply_snapshot_metadata(session: Session, snapshot: SessionSnapshot) -> None:
        session.set_session_id(snapshot.session_id)
        session.name = snapshot.name
        session.name_source = snapshot.name_source
        session.name_locked = snapshot.name_locked
        session.name_last_generated_turn = snapshot.name_last_generated_turn
        session.name_last_attempt_turn = snapshot.name_last_attempt_turn
        session.name_failed_attempts = snapshot.name_failed_attempts
        session.name_context_hash = snapshot.name_context_hash
        session.created_at = snapshot.created_at
        session.updated_at = snapshot.updated_at
        session.turn_count = snapshot.turn_count
        session.plan_mode_enabled = snapshot.plan_mode_enabled
        session.plan_phase = snapshot.plan_phase
        session.plan_questions_asked = snapshot.plan_questions_asked
        session.plan_target_questions = snapshot.plan_target_questions
        session.pending_plan_text = snapshot.pending_plan_text
        session.active_plan_text = snapshot.active_plan_text
        session.show_planning_todos = snapshot.show_planning_todos
        session.restore_learning_state(snapshot.learning_state)

    @staticmethod
    def _apply_snapshot_content(session: Session, snapshot: SessionSnapshot) -> None:
        if session.context_manager is None:
            return
        if snapshot.transcript_state:
            session.context_manager.restore_transcript_state(snapshot.transcript_state)
        else:
            session.context_manager.set_messages(snapshot.messages)
        session.context_manager.set_total_usage(snapshot.total_usage)
        session.restore_active_skills(snapshot.active_skills)
        session.restore_todos_state(snapshot.todos_state)
        session.restore_goal_state(snapshot.goal_state, snapshot.goal_history)
        session.restore_change_history_state(snapshot.change_history_state)
        session.restore_subagent_runtime_state(snapshot.subagent_runtime_state)

    def _load_session_snapshot(self, session_id: str | None = None) -> SessionSnapshot | None:
        manager = SessionManager()
        target = str(session_id or "").strip()
        if target:
            return manager.load_session(target)
        for item in manager.list_sessions(
            workspace_path=self.cwd,
            include_legacy_unscoped=False,
        ):
            if int(item.get("turn_count", 0) or 0) <= 0:
                continue
            snapshot = manager.load_session(str(item.get("session_id") or ""))
            if snapshot is not None and snapshot.turn_count > 0:
                return snapshot
        return None

    async def restore_session(self, session_id: str | None = None) -> bool:
        """Load a saved session into the runtime.

        Without an id this resumes the most recent session for this workspace,
        which makes `ite serve --resume` the desktop counterpart of the TUI's
        `--resume-last`.
        """
        if self._run_state.is_turn_running:
            return False
        snapshot = self._load_session_snapshot(session_id)
        if snapshot is None:
            return False
        if snapshot.workspace_path:
            stored = Path(snapshot.workspace_path).resolve()
            in_project = stored in self.roots
            if not in_project:
                return False
        if self._agent is None:
            await self._ensure_agent(snapshot)
        else:
            session = self._session
            if session is None or session.context_manager is None:
                return False
            self._apply_snapshot_metadata(session, snapshot)
            self._apply_snapshot_content(session, snapshot)
        self._run_state.turn_had_error = False
        self._run_state.last_error_message = ""
        self._change_feed = []
        await self._publish_state()
        return True

    async def save_session(self) -> None:
        """Persist the active session the way the TUI does after every turn."""
        session = self._session
        if session is None or session.context_manager is None:
            return
        if not str(getattr(session, "session_id", "") or ""):
            return
        # An untouched session would otherwise litter the session list.
        if int(getattr(session, "turn_count", 0) or 0) <= 0 and (
            session.context_manager.message_count == 0
        ):
            return
        try:
            snapshot = SessionSnapshot(
                **session.snapshot_kwargs(
                    workspace_path=str(self.cwd), project_id=self.project_id
                )
            )
        except Exception:
            logger.exception("Could not build the session snapshot")
            return
        try:
            await asyncio.to_thread(SessionManager().save_session, snapshot)
        except Exception:
            logger.exception("Could not persist the session")


    # ------------------------------------------------------------------- turns

    async def submit_prompt(self, message: str) -> None:
        text = str(message or "").strip()
        if not text:
            return

        # A leading slash is a command, not a prompt. The interactive TUI
        # dispatches these through the command registry; without the same step
        # here every mobile slash command reached the model as literal text.
        if is_slash_command(text):
            await self._queue_command(text)
            return

        await self._ensure_agent()
        if self._run_state.is_turn_running:
            # A turn is already running; queueing prompts is out of scope for now.
            logger.info("Ignoring prompt while a turn is running")
            return
        await self._start_turn(text)

    async def _queue_command(self, command_line: str) -> None:
        """Run a slash command off the submit path so the client ack is prompt.

        Commands are state changes, not turns, so they run even while a turn is
        active — that is what makes `/plan` and `/approval` usable mid-run.
        """
        if self._command_task is not None and not self._command_task.done():
            logger.info("Ignoring command while another command is running")
            return
        await self._ensure_agent()
        self._command_task = asyncio.create_task(self._run_command(command_line))

    async def _run_command(self, command_line: str) -> None:
        entry_id = self._start_command_feed_entry(command_line)
        parts = command_line.split()
        if parts and parts[0].lower() == "/learn" and len(parts) > 1 and parts[1].lower() != "status" and self._run_state.is_turn_running:
            self._finish_command_feed_entry(
                entry_id, status="failed", output="Wait for the current turn to finish, or stop it first."
            )
            return
        try:
            result = await run_headless_command(
                command_line=command_line,
                config=self.config,
                agent=self._agent,
                cwd=self.cwd,
            )
        except Exception as exc:  # noqa: BLE001 - surfaced as a failed entry
            logger.exception("Slash command crashed")
            self._finish_command_feed_entry(
                entry_id, status="failed", output=str(exc)
            )
            return
        finally:
            self._command_task = None

        # A command may need a surface the runtime cannot render (a picker, a
        # new thread). Record it so the remote opens the matching modal instead
        # of the request being silently dropped.
        if result.ui_request:
            self._pending_command_ui = result.ui_request

        self._finish_command_feed_entry(
            entry_id,
            status="completed" if result.ok else "failed",
            output=result.output or result.error,
        )
        await self._publish_state()
        if result.ok and result.assistant_message and self._session is not None:
            await self._handle_event(
                AgentEvent.text_complete(result.assistant_message),
                session_id=str(self._session.session_id),
                turn_id=self._run_state.active_turn_id,
            )
        if result.ok and result.followup_prompt and not self._run_state.is_turn_running:
            await self._start_turn(result.followup_prompt, display_message=command_line)

    async def _start_turn(self, message: str, *, display_message: str | None = None) -> None:
        assert self._session is not None
        self._run_state.active_turn_id += 1
        turn_id = self._run_state.active_turn_id
        self._run_state.is_turn_running = True
        self._run_state.turn_had_error = False
        self._run_state.last_error_message = ""
        self._run_state.activity_busy = True
        self._run_state.activity_label = "Thinking"
        self._published_activity_label = "Thinking"
        await self._publish_state()
        self._turn_task = asyncio.create_task(self._run_turn(message, turn_id, display_message=display_message))

    async def _run_turn(self, message: str, turn_id: int, *, display_message: str | None = None) -> None:
        assert self._agent is not None and self._session is not None
        session_id = str(self._session.session_id)
        pending_execute = False
        try:
            async for event in self._agent.run(message):
                if event.type == AgentEventType.AGENT_START and display_message:
                    event.data["message"] = display_message
                await self._handle_event(event, session_id=session_id, turn_id=turn_id)
                if event.type == AgentEventType.PLAN_READY:
                    pending_execute = await self._handle_plan_ready(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._run_state.turn_had_error = True
            self._run_state.last_error_message = str(exc)
            logger.exception("Headless turn failed")
            await self._publish_event(
                {
                    "protocol_version": 1,
                    "session_id": session_id,
                    "turn_id": turn_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "event": {
                        "type": AgentEventType.AGENT_ERROR.value,
                        "data": {"message": str(exc)},
                    },
                }
            )
        finally:
            self._run_state.is_turn_running = False
            self._run_state.activity_busy = False
            self._run_state.activity_label = ""
            self._published_activity_label = ""
            self._turn_task = None
            self._append_change_feed()
            # Persist after every turn so a TUI `--resume-last` (or another
            # client) can pick the conversation up where the desktop left it.
            await self.save_session()
            await self._publish_state()

        if pending_execute:
            await self._start_turn(Agent.PLAN_EXECUTE_PROMPT)

    async def _handle_event(
        self, event: AgentEvent, *, session_id: str, turn_id: int
    ) -> None:
        self._track_activity(event)
        # The activity label lives in the *state* payload, but a turn otherwise
        # only streams agent events. Without republishing, the client keeps
        # showing whatever was set when the turn started ("Thinking") for the
        # whole turn. Publish only on change so streamed deltas do not trigger a
        # full state broadcast each time.
        await self._publish_activity_if_changed()
        if event.type == AgentEventType.TOOL_CALL_START:
            self._on_tool_start(event)
        elif event.type == AgentEventType.TOOL_CALL_COMPLETE:
            self._on_tool_complete(event)
        await self._publish_event(
            serialize_agent_event(event, session_id=session_id, turn_id=turn_id)
        )

    def _track_activity(self, event: AgentEvent) -> None:
        """Publish the same action wording the interactive runtime shows.

        The TUI names the specific action ("Searching code", "Running tests")
        and uses varied gerunds while reasoning. Reusing `progress_label` keeps
        the remote identical to the local experience instead of flattening every
        state to a single "Thinking".
        """
        if event.type == AgentEventType.TOOL_CALL_START:
            name = str(event.data.get("name") or "")
            arguments = event.data.get("arguments")
            self._run_state.activity_label = progress_label(
                tool_name=name,
                arguments=arguments if isinstance(arguments, dict) else None,
            )
        elif event.type == AgentEventType.TOOL_CALL_COMPLETE:
            name = str(event.data.get("name") or "")
            metadata = event.data.get("metadata")
            self._run_state.activity_label = progress_label(
                tool_name=name,
                metadata=metadata if isinstance(metadata, dict) else None,
                phase="post_tool",
            )
        elif event.type == AgentEventType.TEXT_DELTA:
            self._run_state.activity_label = "Writing"
        elif event.type == AgentEventType.PLAN_READY:
            self._run_state.activity_label = "Plan ready"
        elif event.type == AgentEventType.CONTEXT_COMPACTING:
            self._run_state.activity_label = "Compacting context"
        # Any other event (streamed tool progress, usage updates, lifecycle)
        # leaves the label alone. A tool is still running, so its action label is
        # still correct — and `progress_label()` returns a random gerund, so
        # reassigning here would change the label on every progress tick and
        # broadcast the whole state each time.

    def _start_command_feed_entry(self, command_line: str) -> str:
        """Open a command-feed entry so the app can show the command running."""
        self._command_seq += 1
        command_id = f"cmd_{self._command_seq}"
        command, args = parse_command(command_line)
        self._command_feed.append(
            {
                "id": command_id,
                "session_id": self._active_session_id(),
                "command": str(command_line).strip(),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "status": "running",
                "output": "",
                "metadata": {
                    "kind": "command",
                    "command_name": command,
                    "args": args,
                },
            }
        )
        self._command_feed = self._command_feed[-_COMMAND_FEED_LIMIT:]
        return command_id

    def _finish_command_feed_entry(
        self, command_id: str, *, status: str, output: str
    ) -> None:
        for entry in reversed(self._command_feed):
            if entry.get("id") != command_id:
                continue
            entry["status"] = status
            entry["output"] = str(output or "")
            break

    def _on_tool_start(self, event: AgentEvent) -> None:
        name = str(event.data.get("name") or "")
        arguments = event.data.get("arguments")
        command = ""
        if isinstance(arguments, dict):
            command = str(arguments.get("command") or "").strip()
        if not command or name.lower() not in _SHELL_TOOL_NAMES:
            return
        self._command_seq += 1
        self._command_feed.append(
            {
                "id": f"cmd_{self._command_seq}",
                "call_id": str(event.data.get("call_id") or ""),
                "session_id": str(getattr(self._session, "session_id", "") or ""),
                "command": command,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "status": "running",
                "output": "",
                "metadata": {
                    "kind": "generic",
                    "command_name": command.split()[0] if command else "",
                    "args": command.split()[1:],
                },
            }
        )
        self._command_feed = self._command_feed[-_COMMAND_FEED_LIMIT:]

    def _on_tool_complete(self, event: AgentEvent) -> None:
        name = str(event.data.get("name") or "")
        if name.lower() not in _SHELL_TOOL_NAMES:
            return
        call_id = str(event.data.get("call_id") or "")
        output = str(event.data.get("output") or "").strip()
        success = bool(event.data.get("success", False))
        for entry in reversed(self._command_feed):
            if entry.get("call_id") != call_id:
                continue
            entry["status"] = "completed" if success else "failed"
            if output:
                entry["output"] = output
            break

    def _append_change_feed(self) -> None:
        session = self._session
        if session is None:
            return
        change_set = getattr(session.change_history, "last_turn_change_set", None)
        if change_set is None or not getattr(change_set, "changes", None):
            return
        try:
            from ite.ui.reup.change_views import build_change_card_payload
        except Exception:
            return
        try:
            payload = build_change_card_payload(
                change_set,
                cwd=self.cwd,
                title="Changes",
                verb="Changed",
                footer="Review in the app.",
                mode="turn",
            )
        except Exception:
            return
        self._change_seq += 1
        self._change_feed.append(
            {
                "id": f"chg_{self._change_seq}",
                "session_id": str(getattr(session, "session_id", "") or ""),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                **payload,
            }
        )
        self._change_feed = self._change_feed[-_CHANGE_FEED_LIMIT:]

    async def cancel_turn(self) -> None:
        task = self._turn_task
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    async def set_model(self, model_name: str) -> bool:
        """Apply a model chosen from the app's picker.

        Mirrors what the desktop picker does to config, so the mobile flow and
        the TUI end up in the same state.
        """
        name = str(model_name or "").strip()
        if not name:
            return False
        self.config.model_name = name
        try:
            self.config.model.source_kind = "bundled"
        except (AttributeError, TypeError):
            pass
        await self._publish_state()
        return True

    async def clear_command_ui(self) -> None:
        if not self._pending_command_ui:
            return
        self._pending_command_ui = ""
        await self._publish_state()

    async def switch_session(self, session_id: str) -> bool:
        target = str(session_id or "").strip()
        if not target:
            return False
        if target == self._active_session_id():
            return True
        return await self.restore_session(target)

    # ------------------------------------------------------------------ github

    def _runtime_credentials(self) -> tuple[str, str]:
        """Resolve (api_url, runtime_token) from the delegated session provider.

        A provisioned runtime has no user login; the CloudSession returned by the
        provider carries the runtime token as its access token.
        """
        provider = self.session_provider
        if provider is None:
            return "", ""
        try:
            session = provider() if callable(provider) else provider
        except Exception:
            return "", ""
        api_url = str(getattr(session, "api_url", "") or "").strip().rstrip("/")
        token = str(getattr(session, "access_token", "") or "").strip()
        return api_url, token

    async def github_status(self) -> dict[str, Any]:
        from . import github as github_mod

        api_url, token = self._runtime_credentials()
        if not api_url or not token:
            state = await asyncio.to_thread(github_mod.local_gh_state)
            self._github_state = state.to_dict()
            return self._github_state
        try:
            payload = await asyncio.to_thread(github_mod.broker_status, api_url, token)
        except Exception:
            state = await asyncio.to_thread(github_mod.local_gh_state)
            self._github_state = state.to_dict()
            return self._github_state
        node = payload.get("github") if isinstance(payload, dict) else {}
        local = await asyncio.to_thread(github_mod.local_gh_state)
        merged = local.to_dict()
        # `gh_ready` is read by the app as "this tenant's credentials work", not
        # merely "the gh binary exists", so it requires a materialized login.
        merged["gh_ready"] = bool(local.gh_ready and local.linked)
        if isinstance(node, dict):
            node_linked = bool(node.get("linked"))
            merged["linked"] = node_linked
            merged["username"] = str(node.get("username") or local.username or "")
            merged["account_id"] = str(node.get("accountId") or "")
            merged["missing_scopes"] = list(node.get("missingScopes") or [])
            merged["full_access"] = not bool(node.get("missingScopes"))
            if merged["missing_scopes"]:
                merged["error"] = "github_scope_insufficient"
            elif not node_linked:
                merged["linked"] = local.linked
                merged["error"] = "" if local.linked else "github_not_linked"
            elif local.linked:
                merged["error"] = ""
            else:
                # The cloud holds the credential but this HOME does not: report
                # the actual reason so the phone can say something actionable
                # instead of a generic "pending".
                merged["error"] = local.error or "github_cli_pending"
        self._github_state = merged
        return merged

    async def github_connect(self) -> dict[str, Any]:
        from . import github as github_mod

        api_url, token = self._runtime_credentials()
        if not api_url or not token:
            state = await asyncio.to_thread(github_mod.local_gh_state)
            self._github_state = state.to_dict()
            return self._github_state
        state = await asyncio.to_thread(github_mod.connect, api_url, token)
        self._github_state = state.to_dict()
        return self._github_state

    async def github_disconnect(self) -> dict[str, Any]:
        from . import github as github_mod

        api_url, token = self._runtime_credentials()
        state = await asyncio.to_thread(github_mod.disconnect, api_url, token)
        self._github_state = state.to_dict()
        return self._github_state

    async def _publish_state(self) -> None:
        if self._server is not None:
            await self._server.publish_state()

    async def _publish_activity_if_changed(self) -> None:
        label = str(self._run_state.activity_label or "")
        if label == self._published_activity_label:
            return
        self._published_activity_label = label
        await self._publish_state()

    async def _publish_event(self, payload: dict[str, Any]) -> None:
        if self._server is not None:
            await self._server.publish_event(payload)

    # -------------------------------------------------------------- approvals

    def _active_session_id(self) -> str:
        return str(getattr(self._session, "session_id", "") or "")

    async def confirmation_callback(self, confirmation: Any) -> bool:
        server = self._server
        if server is None or not server.has_authenticated_clients():
            # No mobile client to ask. Deny rather than silently running a
            # destructive tool in a headless, multi-tenant runtime.
            logger.warning(
                "Denying %s approval: no remote client attached",
                getattr(confirmation, "tool_name", "tool"),
            )
            return False

        request_id = uuid.uuid4().hex
        diff = confirmation.diff.to_diff() if getattr(confirmation, "diff", None) else None
        result = await server.request_approval(
            serialize_approval_request(
                request_id=request_id,
                tool_name=str(getattr(confirmation, "tool_name", "") or "tool"),
                description=str(getattr(confirmation, "description", "") or ""),
                command=getattr(confirmation, "command", None),
                diff=diff,
                session_id=self._active_session_id(),
            ),
            timeout=_APPROVAL_TIMEOUT_SECONDS,
        )
        await self._publish_state()
        return bool(result)

    async def plan_question_callback(self, payload: dict[str, Any]) -> dict[str, Any]:
        empty = {"selected_option": "", "free_text": "", "selected_index": None}
        server = self._server
        if server is None or not server.has_authenticated_clients():
            return empty
        session = self._session
        question_number = int(
            payload.get("question_number")
            or (
                (session.plan_questions_asked + 1)
                if session is not None
                else 1
            )
        )
        result = await server.request_plan_question(
            serialize_plan_question_request(
                request_id=uuid.uuid4().hex,
                session_id=self._active_session_id(),
                question=str(payload.get("question", "")),
                options=[str(o) for o in payload.get("options", []) if str(o).strip()],
                recommended_index=payload.get("recommended_index"),
                allow_free_text=bool(payload.get("allow_free_text", True)),
                question_number=question_number,
            ),
            timeout=_PLAN_QUESTION_TIMEOUT_SECONDS,
        )
        return result or empty

    async def _handle_plan_ready(self, event: AgentEvent) -> bool:
        """Ask the client to approve the plan; return True to auto-execute."""
        session = self._session
        if session is None:
            return False
        plan_text = str(event.data.get("plan_text") or "")
        if not plan_text.strip():
            return False

        server = self._server
        approved = False
        if server is not None and server.has_authenticated_clients():
            result = await server.request_plan_ready(
                serialize_plan_ready_request(
                    request_id=uuid.uuid4().hex,
                    session_id=self._active_session_id(),
                    plan_text=plan_text,
                    question_count=int(session.plan_questions_asked),
                ),
                timeout=_PLAN_READY_TIMEOUT_SECONDS,
            )
            approved = bool(result)

        if approved:
            session.seed_execution_todos_from_plan(session.pending_plan_text or plan_text)
            session.promote_pending_plan_to_active()
            session.set_plan_mode(False)
            session.set_plan_phase("executing")
        else:
            session.set_plan_phase("awaiting_implementation_confirmation")
        await self._publish_state()
        return approved

    async def shutdown(self) -> None:
        if self._delegation_task:
            self._delegation_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._delegation_task
            self._delegation_task = None
        await self.cancel_turn()
        await self.save_session()
        if self._server is not None:
            await self._server.stop()
            self._server = None
        if self._agent is not None:
            with contextlib.suppress(Exception):
                await self._agent.__aexit__(None, None, None)
            self._agent = None
            self._session = None
