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
from urllib.parse import urlsplit

from ite.agent.agent import Agent
from ite.agent.events import AgentEvent, AgentEventType
from ite.agent.next_prompt import predict_next_prompt
from ite.agent.session import Session
from ite.agent.session_manager import SessionManager, SessionSnapshot
from ite.attachments import (
    MAX_ATTACHMENTS,
    AttachmentManager,
    build_user_model_content,
    build_user_text_with_manifest,
)
from ite.config.config import Config, DEFAULT_CONTEXT_WINDOW
from ite.config.loader import (
    ensure_workspace_layout,
    load_config,
    load_saved_custom_provider,
    save_saved_custom_provider,
    save_system_config,
    save_voice_settings,
)
from ite.model_metadata import detect_vision_from_model_name, is_subq_savant_model
from ite.remote.commands import is_slash_command, parse_command, run_headless_command
from ite.ui.tool_narrative import progress_label
from ite.voice import VoiceRecorder, VoiceRecorderError, transcribe_voice_file

from .protocol import (
    build_remote_transcript,
    desktop_history,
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
    shell_input_calls: set[str] = field(default_factory=set)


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
    _desktop_models: dict[str, dict[str, Any]] = field(default_factory=dict, init=False)
    _desktop_local: bool = field(default=False, init=False)
    _suggestion_task: asyncio.Task[None] | None = field(default=None, init=False)
    _wants_desktop_suggestions: bool = field(default=False, init=False)
    _voice_recorder: VoiceRecorder | None = field(default=None, init=False)
    _voice_expires_at: float = field(default=0.0, init=False)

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
        desktop_local: bool = False,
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
        host = cls(
            config=resolved_config,
            cwd=workspace,
            roots=project_roots,
            project_id=project_id,
            project_name=project_name,
            session_provider=session_provider,
            access_checker=access_checker,
        )

        # Startup may restore a thread before the transport starts.
        host._desktop_local = desktop_local
        return host

    async def start(self, *, transport: str = "relay") -> RemoteRuntimeServer:
        self._desktop_local = transport == "direct"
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
            desktop_action=self.desktop_action if transport == "direct" else None,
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
            if self._voice_recorder and (
                time.monotonic() >= self._voice_expires_at or not self._server.has_authenticated_clients()
            ):
                recorder, self._voice_recorder = self._voice_recorder, None
                await recorder.cancel()
                await self._publish_state()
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
        from ite.safety.permissions import current_mode

        session = self._session
        mode = current_mode(self.config)
        events = []
        if session is not None and session.context_manager is not None:
            events = session.context_manager.export_transcript_state().get("events", [])
        history = desktop_history(events) if self._desktop_local else {
            "transcript": build_remote_transcript(events)
        }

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
                "permission_mode": mode.value if mode else "custom",
                "context_tokens": session.context_manager.latest_usage.prompt_tokens if session and session.context_manager else 0,
                "total_tokens": session.context_manager.total_usage.total_tokens if session and session.context_manager else 0,
                "model_source": self.config.model.source_kind or "",
                "reasoning_effort": self.config.model.reasoning_effort or "",
                "reasoning_profile": self._desktop_reasoning_profile(),
                "hooks_enabled": self.config.hooks_enabled,
                "context_window": self.config.model.context_window,
                "voice_enabled": self.config.voice.enabled,
                "voice_recording": self._voice_recorder is not None,
                "plan_mode_enabled": bool(session.plan_mode_enabled) if session else False,
                "plan_phase": str(session.plan_phase) if session else "idle",
                "learning": session.learning.to_dict() if session else None,
                "active_turn_id": int(run_state.active_turn_id),
                "is_turn_running": bool(run_state.is_turn_running),
                "activity_label": str(run_state.activity_label or ""),
                "activity_busy": bool(run_state.activity_busy),
                "awaiting_shell_input": bool(run_state.shell_input_calls),
                "turn_had_error": bool(run_state.turn_had_error),
                "last_error_message": str(run_state.last_error_message or ""),
                # A command asked for a surface the runtime cannot render (a
                # picker, a new thread). The client opens the matching modal.
                "pending_command_ui": str(self._pending_command_ui or ""),
                "goal": session.goal_state.to_dict() if session and session.goal_state else None,
            },
            "delegated_work": session.subagent_runtime.live_state() if session else [],
            "open_sessions": self._list_open_sessions(session_id, run_state),
            **history,
            "command_feed": list(self._command_feed),
            "change_feed": list(self._change_feed),
            "github": dict(self._github_state) if self._github_state else {"linked": False},
        }

    async def desktop_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Native shell actions available to authenticated local clients."""
        from ite.commands import build_registry
        from ite.remote.commands import UI_ONLY_COMMANDS

        action = payload.get("action")
        if action == "branches":
            from ite.git.branches import current_branch, list_local_branches

            if not any((folder / ".git").exists() for folder in (self.cwd, *self.cwd.parents)):
                return {"branch": "", "branches": []}
            branches = await asyncio.to_thread(list_local_branches, self.cwd)
            return {"branch": await asyncio.to_thread(current_branch, self.cwd),
                    "branches": [branch.name for branch in branches]}
        if action == "history":
            before = payload.get("before")
            if not self._session or payload.get("session_id") != self._active_session_id() or not isinstance(before, int):
                raise ValueError("This thread has changed. Reopen its history.")
            events = self._session.context_manager.export_transcript_state()["events"]
            return {"history": {**desktop_history(events, before), "session_id": self._active_session_id(), "end": before}}
        if action == "catalog":
            self._wants_desktop_suggestions = True
            return {"commands": [
                {"name": item.name, "description": item.description, "variants": item.variants}
                for item in build_registry().all_commands()
                if self._desktop_local or item.name not in UI_ONLY_COMMANDS
            ]}
        if action == "account":
            from ite.cloud import get_activity, get_cloud_entitlements_result, get_usage_summary, has_stored_cloud_auth

            if not self.config.cloud_auth_enabled or not await asyncio.to_thread(has_stored_cloud_auth, self.config):
                return {"account": {"state": "signed_out"}}
            access = await asyncio.to_thread(get_cloud_entitlements_result, self.config)
            if not access.auth.is_valid:
                return {"account": {"state": str(access.auth.state), "message": access.auth.message}}
            user = access.user or {}
            summary = await asyncio.to_thread(get_usage_summary, self.config)
            pro = any(access.entitlements.get(key) for key in ("proAccess", "remoteCompanion", "bundledInference"))
            plan = ("Pro plan" if pro else "Free plan") if access.metadata_available else "Plan unavailable"
            quotas = (summary or {}).get("quotas") or {}
            windows = {}
            for key in ("fiveHour", "sevenDay", "thirtyDay"):
                quota = quotas.get(key) or {}
                if not quota:
                    continue
                reset = quota.get("fullWindowClearAt") or quota.get("nextResetAt")
                reset_label = ""
                if reset:
                    with contextlib.suppress(ValueError):
                        local = datetime.fromisoformat(str(reset)).astimezone()
                        reset_label = local.strftime("%a, %b %d at %H:%M")
                windows[key] = {
                    "usedUsdCents": quota.get("usedUsdCents"),
                    "capUsdCents": quota.get("capUsdCents"),
                    "reset": reset_label,
                }
            activity = await asyncio.to_thread(get_activity, self.config) if pro else None
            from datetime import date, timedelta
            from ite.ui.reup.settings import SettingsPanel

            daily = SettingsPanel._parse_daily_tokens((activity or {}).get("dailyTokens"))
            today = date.today()
            active = {day: n for day, n in daily.items() if day <= today}
            current, longest = SettingsPanel._compute_streaks(active)
            busiest = max(active, key=active.get, default=None)
            days = [today - timedelta(days=i) for i in reversed(range(182))]
            return {"account": {
                "state": "signed_in",
                "activity": {
                    "current": current, "longest": longest, "active": len(active),
                    "total": sum(active.values()), "busiest": busiest.isoformat() if busiest else "—",
                    "days": [{"date": day.isoformat(), "tokens": active.get(day, 0)} for day in days],
                } if activity is not None else None,
                "name": user.get("name") or "",
                "email": user.get("email") or "",
                "plan": plan,
                "pro": pro,
                "quotas": windows,
                "daily_tokens": (activity or {}).get("dailyTokens") or {},
            }}
        if action == "inventory":
            from ite import __version__

            session = self._session
            if session is None:
                return {"inventory": {}}
            names = sorted({tool.name for tool in session.tool_registry.get_tools()})
            provider = urlsplit(self.config.base_url or "").hostname
            from ite.tools.mcp.service import connections_for_session
            service = connections_for_session(session)
            connections = [service.snapshot(record) for record in service.records()]
            return {"inventory": {
                "provider": "iTE" if self.config.model.source_kind == "bundled" else provider or "Local",
                "version": __version__,
                "tools": names,
                "agents": [name.removeprefix("subagent_") for name in names if name.startswith("subagent_")],
                "skills": [skill["name"] for skill in session.list_available_skills()],
                "connections": connections,
                "open_island": self.config.integrations.open_island.enabled,
            }}
        if action == "models":
            from ite.cloud import get_bundled_models_result, has_stored_cloud_auth
            from ite.ui.reup.model_labels import bundled_model_display_label

            catalog_message = "Sign in to see bundled models."

            saved = await asyncio.to_thread(load_saved_custom_provider)
            self._desktop_models = {}
            options = [
                {"name": name, "label": name, "source": "saved", "context_window": item.get("context_window") or 0}
                for name, item in sorted(saved.items())
            ]
            if self.config.cloud_auth_enabled and await asyncio.to_thread(has_stored_cloud_auth, self.config):
                catalog = await asyncio.to_thread(get_bundled_models_result, self.config)
                models = catalog.models
                catalog_message = "" if models else "No bundled models available. Check your account or refresh."
                self._desktop_models = {
                    str(item["model_name"]): item for item in models if item.get("model_name")
                }
                options.extend(
                    {"name": name, "label": bundled_model_display_label(name, item.get("label")), "source": "bundled",
                     "context_window": item.get("context_window") or 0,
                     "max_output_tokens": item.get("max_output_tokens") or 0,
                     "unavailable": (item.get("unavailable_reason") or "Unavailable") if item.get("available") is False else "",
                     "capabilities": [str(cap) for cap in item.get("capabilities") or [] if isinstance(cap, str)]}
                    for name, item in self._desktop_models.items()
                )
            await self._publish_state()
            return {"models": options, "catalog_message": catalog_message}
        if action == "working_changes":
            return {"working_changes": await asyncio.to_thread(self._desktop_working_changes)}
        if action == "shell_input":
            from ite.tools.builtin.shell import send_input_to_shell_run

            text = payload.get("text")
            pending = self._run_state.shell_input_calls
            if not isinstance(text, str) or not text or len(pending) != 1:
                raise ValueError("A single running shell command must be waiting for input.")
            call_id = next(iter(pending))
            if not await send_input_to_shell_run(call_id, text, append_newline=True):
                raise ValueError("That command is no longer accepting input.")
            pending.discard(call_id)
            await self._publish_state()
            return {"ok": True}
        if action == "voice_start":
            from ite.cloud import has_stored_cloud_auth

            if not self.config.voice.enabled:
                raise ValueError("Enable Dictate in settings before recording.")
            if not self.config.voice.groq_api_key and not await asyncio.to_thread(has_stored_cloud_auth, self.config):
                raise ValueError("Sign in to iTE Cloud or configure a voice provider before recording.")
            if self._voice_recorder is not None:
                raise ValueError("Voice recording is already running.")
            recorder = VoiceRecorder()
            self._voice_recorder = recorder
            self._voice_expires_at = time.monotonic() + 180
            try:
                await recorder.start()
            except VoiceRecorderError as exc:
                self._voice_recorder = None
                raise ValueError(str(exc)) from exc
            return {"voice_recording": True}
        if action == "voice_stop":
            recorder = self._voice_recorder
            self._voice_recorder = None
            if recorder is None:
                raise ValueError("There is no active voice recording.")
            audio = None
            try:
                audio = await recorder.stop()
                result = await transcribe_voice_file(self.config, audio)
                return {"voice_recording": False, "voice_text": result.transcript.strip()}
            except Exception as exc:
                raise ValueError("Voice transcription could not complete.") from exc
            finally:
                if audio is not None:
                    audio.unlink(missing_ok=True)
        if action == "voice_config":
            enabled = payload.get("enabled")
            key = payload.get("api_key")
            if enabled is not None and not isinstance(enabled, bool):
                raise ValueError("Voice enablement must be on or off.")
            if key is not None and not isinstance(key, str):
                raise ValueError("Enter a valid transcription API key.")
            await asyncio.to_thread(save_voice_settings, enabled=enabled, groq_api_key=key)
            if enabled is not None:
                self.config.voice.enabled = enabled
            if key is not None:
                self.config.voice.groq_api_key = key
            await self._publish_state()
            return {"ok": True}
        if self._run_state.is_turn_running or (self._command_task and not self._command_task.done()):
            raise ValueError("Wait for the active work to finish.")
        if action == "connection" and self._session:
            from ite.tools.mcp.service import connections_for_session

            service = connections_for_session(self._session)
            key = str(payload.get("key") or "")
            operation = payload.get("operation")
            try:
                record = service.record(key)
                state = service.snapshot(record)
                if not state["active"]:
                    raise ValueError("This connection is overridden in this workspace.")
                if operation == "connect" and state["status"] != "needs_approval":
                    await service.connect(key)
                elif operation == "disconnect":
                    await service.disconnect(key)
                elif operation in ("enable", "disable"):
                    await service.set_enabled(key, operation == "enable")
                else:
                    raise ValueError("Review local startup in iTE before connecting.")
            except (ValueError, KeyError, OSError) as exc:
                raise ValueError("Connection failed. Refresh to review the server status.") from exc
            return await self.desktop_action({"action": "inventory"})
        if action in ("checkout", "create_branch"):
            from ite.git.branches import checkout_branch, create_and_checkout, is_valid_branch_name

            name = str(payload.get("name") or "").strip()
            current = await self.desktop_action({"action": "branches"})
            if not current["branch"] or not is_valid_branch_name(name) or name.startswith("-"):
                raise ValueError("Choose a valid branch in this repository.")
            if action == "checkout" and name not in current["branches"]:
                raise ValueError("Refresh the branch list and try again.")
            operation = checkout_branch if action == "checkout" else create_and_checkout
            result = await asyncio.to_thread(operation, self.cwd, name)
            if not result.ok:
                raise ValueError(result.message)
            return {**await self.desktop_action({"action": "branches"}), "notice": result.message}
        if action in ("git_stage", "git_unstage", "git_commit", "git_push"):
            from ite.git.working_tree import commit_changes, git_outbound_state, push_current_branch, stage_path, unstage_path

            if action in ("git_stage", "git_unstage"):
                path = str(payload.get("path") or "")
                tree = await asyncio.to_thread(self._desktop_working_changes)
                if not any(item["path"] == path for item in tree["items"]):
                    raise ValueError("The selected path is no longer in the working tree changes.")
                handler = stage_path if action == "git_stage" else unstage_path
                result = await asyncio.to_thread(handler, self.cwd, path)
            elif action == "git_commit":
                message = str(payload.get("message") or "").strip()
                if not message:
                    raise ValueError("Enter a commit message.")
                result = await asyncio.to_thread(commit_changes, self.cwd, message=message)
            else:
                outbound = await asyncio.to_thread(git_outbound_state, self.cwd, timeout=3)
                if outbound is None or outbound.target_label != payload.get("target"):
                    raise ValueError("The push destination changed. Refresh the working tree and review it again.")
                result = await asyncio.to_thread(push_current_branch, self.cwd)
            if not result.ok:
                raise ValueError(result.message)
            return {"working_changes": await asyncio.to_thread(self._desktop_working_changes), "notice": result.message}
        if action == "prompt_with_files":
            message = str(payload.get("message") or "").strip()
            paths = payload.get("paths")
            if (
                not message
                or is_slash_command(message)
                or not isinstance(paths, list)
                or not 1 <= len(paths) <= MAX_ATTACHMENTS
                or not all(isinstance(path, str) and path.strip() for path in paths)
            ):
                raise ValueError("Provide a prompt and one or more valid file paths.")
            await self._ensure_agent()
            staging = uuid.uuid4().hex
            manager = AttachmentManager(self.cwd)
            staged, errors = await asyncio.to_thread(manager.stage_paths, paths, staging)
            if errors or not staged:
                manager.cleanup_turn(staging)
                raise ValueError("\n".join(errors) or "The selected files could not be attached.")
            try:
                prepared = build_user_text_with_manifest(message, staged, self.cwd)
                content = await asyncio.to_thread(
                    build_user_model_content,
                    message,
                    staged,
                    self.cwd,
                    supports_vision=self.config.model.supports_vision,
                )
                if self._run_state.is_turn_running:
                    raise ValueError("Wait for the active turn to finish.")
                await self._start_turn(prepared, display_message=message, user_model_content=content, attachment_turn_id=staging)
            except BaseException:
                manager.cleanup_turn(staging)
                raise
            return {"ok": True}
        if action in ("new_thread", "close_thread"):
            if self._session and any(
                run["status"] in ("queued", "running")
                for run in self._session.subagent_runtime.live_state()
            ):
                raise ValueError("Stop or finish delegated work before changing threads.")
            if self._suggestion_task:
                self._suggestion_task.cancel()
            await self.save_session()
            if action == "close_thread":
                current_id = self._active_session_id()
                saved = self._list_open_sessions(current_id, self._run_state)
                for item in saved:
                    if item["session_id"] != current_id and await self.restore_session(item["session_id"]):
                        return {"ok": True}
            previous_agent = self._agent
            self._agent = None
            try:
                await self._ensure_agent()
            except Exception:
                self._agent = previous_agent
                raise
            if previous_agent:
                await previous_agent.__aexit__(None, None, None)
            self._run_state = HostRunState()
            self._pending_command_ui = ""
        elif action in ("select_model", "add_provider"):
            name = str(payload.get("name") or "")
            source = str(payload.get("source") or "")
            if action == "add_provider":
                base_url = str(payload.get("base_url") or "").strip()
                api_key = str(payload.get("api_key") or "").strip()
                name = name.strip()
                url = urlsplit(base_url)
                local = url.hostname in ("localhost", "127.0.0.1", "::1")
                if (
                    not name or not url.hostname or url.username or url.password
                    or url.query or url.fragment
                    or (url.scheme != "https" and not (local and url.scheme == "http"))
                ):
                    raise ValueError("Enter a model name and an HTTPS endpoint or a loopback HTTP endpoint.")
                if not api_key and not local:
                    raise ValueError("An API key is required for this endpoint.")
                api_key = api_key or "ollama"
                source = "saved"
                item = {}
                await asyncio.to_thread(
                    save_saved_custom_provider, api_key=api_key, base_url=base_url, model_name=name
                )
            elif source == "saved":
                item = (await asyncio.to_thread(load_saved_custom_provider)).get(name)
                if item is None:
                    raise ValueError("That saved provider is unavailable.")
                api_key, base_url = item["api_key"], item["base_url"]
            elif source == "bundled" and name in self._desktop_models:
                item = self._desktop_models[name]
                if item.get("available") is False:
                    raise ValueError(item.get("unavailable_reason") or "That model is unavailable.")
                api_key, base_url = "", ""
            else:
                raise ValueError("Choose a model from the current catalog.")
            if self._session and self._session.client:
                await self._session.client.close()
            self.config.api_key = api_key
            self.config.base_url = base_url
            self.config.model_name = name
            self.config.model.source_kind = source
            self.config.model.context_window = int(item.get("context_window") or DEFAULT_CONTEXT_WINDOW)
            self.config.model.context_window_source = item.get("context_window_source")
            max_output = item.get("max_output_tokens")
            self.config.model.max_output_tokens = (
                int(max_output) if isinstance(max_output, int) and max_output > 0 else None
            )
            capabilities = item.get("capabilities")
            self.config.model.supports_vision = (
                "vision" in capabilities if isinstance(capabilities, list)
                else detect_vision_from_model_name(name)
            )
            if self._session and self._session.context_manager:
                self._session.context_manager.set_model_name(name)
            self.config.model.reasoning_effort = None
        elif action == "reasoning":
            effort = payload.get("effort")
            if effort not in self._desktop_reasoning_profile().get("levels", []):
                raise ValueError("That reasoning level is unavailable for this model.")
            self.config.model.reasoning_effort = effort
        else:
            raise ValueError("This desktop action is unavailable.")
        if action in ("select_model", "add_provider", "reasoning"):
            await asyncio.to_thread(
                save_system_config,
                api_key=self.config.api_key or "",
                base_url=self.config.base_url or "",
                model_name=self.config.model_name,
                context_window=self.config.model.context_window,
                context_window_source=self.config.model.context_window_source,
                max_output_tokens=self.config.model.max_output_tokens,
                source_kind=self.config.model.source_kind,
                reasoning_effort=self.config.model.reasoning_effort,
            )
        await self._publish_state()
        return {"ok": True, "applied": action}

    def _desktop_reasoning_profile(self) -> dict[str, Any]:
        model = self.config.model
        name = model.name.casefold()
        profile = self._desktop_models.get(model.name, {}).get("reasoning")
        supported = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
        if model.source_kind == "bundled" and isinstance(profile, dict):
            levels = [level for level in profile.get("levels") or [] if level in supported]
            if levels:
                default = profile.get("defaultLevel")
                return {"levels": levels, "defaultLevel": default if default in levels else levels[0]}
        if is_subq_savant_model(name):
            return {"levels": ["low", "high", "max"], "defaultLevel": "high"}
        if model.source_kind == "bundled" and ("deepseek-v4" in name or "deepseek-flash" in name):
            return {"levels": ["none", "low", "high", "max"], "defaultLevel": "low"}
        return {}

    def _desktop_working_changes(self) -> dict[str, Any]:
        from ite.git.working_tree import git_outbound_state, working_tree_change_set
        from ite.ui.reup.change_views import build_change_card_payload

        changes = working_tree_change_set(self.cwd, timeout=3)
        result = {"items": [], "title": "Working tree"}
        if changes is not None:
            result = build_change_card_payload(
                changes, cwd=self.cwd, title="Working tree", verb="Changed", footer="", mode="git"
            )
            self._add_desktop_patches(result, changes)
            staged = {diff.path for diff in changes.staged_changes}
            unstaged = {diff.path for diff in changes.unstaged_changes + changes.untracked_changes}
            for item, diff in zip(result["items"], changes.changes, strict=False):
                item["staged"] = diff.path in staged
                item["unstaged"] = diff.path in unstaged
        outbound = git_outbound_state(self.cwd, timeout=3)
        if outbound is not None:
            result["branch"] = outbound.branch
            if outbound.has_remote:
                result["push_target"] = outbound.target_label
                result["ahead"] = outbound.ahead_count
        return result

    def _session_title(self) -> str:
        session = self._session
        if session is None:
            return "iTE Cloud Runtime"
        title = str(getattr(session, "name", "") or "").strip()
        return title or ("New thread" if self._desktop_local else self.cwd.name or "iTE Cloud Runtime")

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
                project_id=None if self._desktop_local else self.project_id or None,
                include_legacy_unscoped=False,
            )
        except Exception:
            logger.exception("Could not list saved sessions")
            listed = []
        seen = {active_session_id} if active_session_id else set()
        for item in listed:
            if self._desktop_local and item.get("project_id") and item["project_id"] != self.project_id:
                continue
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
            workspace_paths=self.roots if self._desktop_local else None,
            include_legacy_unscoped=False,
        ):
            if self._desktop_local and item.get("project_id") and item["project_id"] != self.project_id:
                continue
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
        if self._desktop_local and (
            not snapshot.workspace_path or (snapshot.project_id and snapshot.project_id != self.project_id)
        ):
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

    async def submit_prompt(self, message: str) -> bool | None:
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
            if self._desktop_local:
                return False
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
        if self._desktop_local and result.ok and parts and parts[0].lower() in ("/rename", "/compact", "/undo", "/redo"):
            await self.save_session()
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

    async def _start_turn(
        self,
        message: str,
        *,
        display_message: str | None = None,
        user_model_content: str | list[dict] | None = None,
        attachment_turn_id: str | None = None,
    ) -> None:
        assert self._session is not None
        if self._suggestion_task:
            self._suggestion_task.cancel()
        if self._desktop_local and not self._session.name and not self._session.name_locked:
            from ite.agent.session_naming import build_fallback_session_title

            title = build_fallback_session_title(display_message or message)
            if title:
                self._session.set_fallback_name(title)
        self._run_state.active_turn_id += 1
        turn_id = self._run_state.active_turn_id
        self._run_state.is_turn_running = True
        self._run_state.turn_had_error = False
        self._run_state.last_error_message = ""
        self._run_state.activity_busy = True
        self._run_state.activity_label = "Thinking"
        self._published_activity_label = "Thinking"
        await self._publish_state()
        self._turn_task = asyncio.create_task(self._run_turn(
            message, turn_id, display_message=display_message, user_model_content=user_model_content,
            attachment_turn_id=attachment_turn_id,
        ))

    async def _run_turn(
        self,
        message: str,
        turn_id: int,
        *,
        display_message: str | None = None,
        user_model_content: str | list[dict] | None = None,
        attachment_turn_id: str | None = None,
    ) -> None:
        assert self._agent is not None and self._session is not None
        session_id = str(self._session.session_id)
        pending_execute = False
        final_reply = ""
        try:
            events = (
                self._agent.run(message, user_model_content=user_model_content)
                if user_model_content is not None
                else self._agent.run(message)
            )
            async for event in events:
                if event.type == AgentEventType.AGENT_START and display_message:
                    event.data["message"] = display_message
                await self._handle_event(event, session_id=session_id, turn_id=turn_id)
                if event.type == AgentEventType.AGENT_ERROR:
                    self._run_state.turn_had_error = True
                if event.type == AgentEventType.PLAN_READY:
                    pending_execute = await self._handle_plan_ready(event)
                if event.type == AgentEventType.AGENT_END:
                    final_reply = str(event.data.get("response") or "")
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
            if attachment_turn_id:
                AttachmentManager(self.cwd).cleanup_turn(attachment_turn_id)
            self._run_state.is_turn_running = False
            self._run_state.activity_busy = False
            self._run_state.activity_label = ""
            self._run_state.shell_input_calls.clear()
            self._published_activity_label = ""
            self._turn_task = None
            self._append_change_feed()
            # Persist after every turn so a TUI `--resume-last` (or another
            # client) can pick the conversation up where the desktop left it.
            await self.save_session()
            await self._publish_state()

        if pending_execute:
            await self._start_turn(Agent.PLAN_EXECUTE_PROMPT)
        elif self._wants_desktop_suggestions and final_reply and not self._run_state.turn_had_error:
            self._suggestion_task = asyncio.create_task(
                self._publish_next_prompt(session_id, turn_id, display_message or message, final_reply)
            )

    async def _publish_next_prompt(
        self, session_id: str, turn_id: int, message: str, reply: str
    ) -> None:
        session = self._session
        if session is None:
            return
        suggestion = await predict_next_prompt(session.client, message, reply)
        if (
            suggestion
            and session_id == self._active_session_id()
            and turn_id == self._run_state.active_turn_id
            and not self._run_state.is_turn_running
        ):
            await self._publish_event({
                "session_id": session_id, "turn_id": turn_id,
                "event": {"type": "next_prompt", "data": {"content": suggestion}},
            })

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
        elif event.type == AgentEventType.TOOL_CALL_PROGRESS and event.data.get("name") in _SHELL_TOOL_NAMES:
            meta = event.data.get("metadata") or {}
            call_id = str(event.data.get("call_id") or "")
            pending = self._run_state.shell_input_calls
            was_waiting = bool(pending)
            if call_id and meta.get("input_capable") and meta.get("awaiting_input"):
                pending.add(call_id)
            elif call_id:
                pending.discard(call_id)
            if bool(pending) != was_waiting:
                await self._publish_state()
        elif event.type == AgentEventType.TOOL_CALL_COMPLETE:
            self._on_tool_complete(event)
            self._run_state.shell_input_calls.discard(str(event.data.get("call_id") or ""))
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
        from ite.ui.reup._helpers import redact_sensitive_command_text

        visible_command = redact_sensitive_command_text(command_line)
        self._command_seq += 1
        command_id = f"cmd_{self._command_seq}"
        command, args = parse_command(visible_command)
        self._command_feed.append(
            {
                "id": command_id,
                "session_id": self._active_session_id(),
                "command": visible_command,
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
        if self._desktop_local:
            self._add_desktop_patches(payload, change_set)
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

    @staticmethod
    def _add_desktop_patches(payload: dict[str, Any], change_set: Any) -> None:
        remaining = 24_000
        for item, diff in zip(payload["items"], change_set.changes, strict=False):
            if remaining <= 0:
                break
            patch = diff.to_diff()
            limit = min(4800, remaining)
            item["patch"] = patch[:limit] + ("\n… patch truncated" if len(patch) > limit else "")
            remaining -= len(item["patch"])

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
        if self._voice_recorder is not None:
            await self._voice_recorder.cancel()
            self._voice_recorder = None
        if self._suggestion_task:
            self._suggestion_task.cancel()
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
