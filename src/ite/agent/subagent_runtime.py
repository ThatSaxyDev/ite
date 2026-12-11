from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import logging
import os
import subprocess
import threading
import weakref
from concurrent.futures import Future
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

from ite.agent.subagent_workspace import (
    PATCH_PAGE_BYTES,
    AssignmentWorkspace,
    WriteOperation,
    applied_file_diffs,
    checked_path,
    checkout_identity,
    commit_diff,
    contains,
    git,
    overlaps,
    refresh_workspace,
    relative_path,
    repository,
    resolve_review_commit,
    revision,
)
from ite.config.config import Config
from ite.config.loader import get_data_dir
from ite.tools.base import ToolInvocation, ToolResult
from ite.tools.subagent import HANDOFF_FAILURE, SubagentTool, is_raw_tool_call_handoff
from ite.utils.atomic_file import atomic_write, locked_file

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class CircuitOpenError(RuntimeError):
    def __init__(self, *, subagent: str, reopen_at: datetime, failure_count: int) -> None:
        self.subagent = subagent
        self.reopen_at = reopen_at
        self.failure_count = failure_count
        super().__init__(
            f"Subagent '{subagent}' is temporarily paused after repeated failures. "
            f"Retry after {reopen_at.isoformat()}."
        )


@dataclass
class SubagentRun:
    run_id: str
    subagent: str
    goal: str
    status: str
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    parent_session_id: str | None = None
    parent_tool_call_id: str | None = None
    child_session_id: str | None = None
    duration_ms: int | None = None
    child_turn_count: int = 0
    termination: str | None = None
    tools_used: list[str] = field(default_factory=list)
    summary: str = ""
    findings: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    error: str | None = None
    current_activity: str = ""
    last_update_at: str | None = None
    activity_history: list[dict[str, str]] = field(default_factory=list)
    inspected_files: list[str] = field(default_factory=list)
    context: str = ""
    group_id: str = ""
    repository: str | None = None
    destination_ref: str | None = None
    write_paths: list[str] = field(default_factory=list)
    read_paths: list[str] = field(default_factory=list)
    request_id: str | None = None
    operations: list[WriteOperation] = field(default_factory=list)
    include_local: bool = False
    review_of: str | None = None
    review_commit: str | None = None
    review_evidence_note: str = ""
    instructions: list[dict[str, str]] = field(default_factory=list)
    proposal: dict[str, Any] | None = None
    review: dict[str, str] | None = None
    proposal_history: list[dict[str, Any]] = field(default_factory=list)
    queue_reason: str = ""
    recoverable_worktree: str | None = None
    worktree_base: str | None = None
    worktree_baseline: str | None = None
    used_tokens: int = 0
    handoff_delivered: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class _Worker:
    stop: Future[None] = field(default_factory=Future)
    finished: Future[None] = field(default_factory=Future)


class SubagentRuntime:
    _scheduler_lock = threading.RLock()
    _sessions: ClassVar[weakref.WeakSet[SubagentRuntime]] = weakref.WeakSet()
    MAX_TERMINAL_RUNS = 50
    CIRCUIT_FAILURE_THRESHOLD = 3
    CIRCUIT_WINDOW_SECONDS = 600
    CIRCUIT_OPEN_SECONDS = 300

    def __init__(self, *, config: Config, session_id: str, tool_registry) -> None:
        self.config = config
        self.session_id = session_id
        self.tool_registry = tool_registry
        self._runs: dict[str, SubagentRun] = {}
        self._workers: dict[str, _Worker] = {}
        self._pending: dict[str, SubagentTool] = {}
        self._review_was_prioritized = False
        self._completions: dict[str, Future[None]] = {}
        self._instruction_lock = threading.Lock()
        self._closing = False
        self.current_group: str | None = None
        self.persist_assignments = False
        self._loop: asyncio.AbstractEventLoop | None = None
        with self._scheduler_lock:
            self._sessions.add(self)
        self.can_delegate = lambda: True
        self._storage = get_data_dir() / "delegation"
        self._counter = 0
        self._failure_history: dict[str, list[datetime]] = {}
        self._circuit_open_until: dict[str, datetime] = {}
        self._restored_from_snapshot = False
        self._metrics: dict[str, Any] = {
            "totals": {
                "spawn_requests": 0,
                "spawned_runs": 0,
                "reused_existing": 0,
                "completed": 0,
                "failed": 0,
                "timeout": 0,
                "cancelled": 0,
                "retries_used": 0,
                "recovered_after_retry": 0,
                "circuit_breaker_trips": 0,
                "circuit_breaker_blocks": 0,
            },
            "per_subagent": {},
        }

    def _metrics_bucket(self, subagent: str) -> dict[str, Any]:
        per = self._metrics.setdefault("per_subagent", {})
        bucket = per.get(subagent)
        if isinstance(bucket, dict):
            return bucket
        bucket = {
            "spawn_requests": 0,
            "spawned_runs": 0,
            "reused_existing": 0,
            "completed": 0,
            "failed": 0,
            "timeout": 0,
            "cancelled": 0,
            "retries_used": 0,
            "recovered_after_retry": 0,
            "circuit_breaker_trips": 0,
            "circuit_breaker_blocks": 0,
            "total_duration_ms": 0,
            "total_turns": 0,
            "terminal_runs": 0,
        }
        per[subagent] = bucket
        return bucket

    def _increment_metric(self, subagent: str, key: str, amount: int = 1) -> None:
        totals = self._metrics.setdefault("totals", {})
        totals[key] = int(totals.get(key) or 0) + amount
        bucket = self._metrics_bucket(subagent)
        bucket[key] = int(bucket.get(key) or 0) + amount

    def _prune_failure_history(self, subagent: str, *, now: datetime | None = None) -> list[datetime]:
        current = now or _utcnow()
        cutoff = current.timestamp() - self.CIRCUIT_WINDOW_SECONDS
        kept = [
            ts for ts in self._failure_history.get(subagent, [])
            if ts.timestamp() >= cutoff
        ]
        if kept:
            self._failure_history[subagent] = kept
        else:
            self._failure_history.pop(subagent, None)
        return kept

    def _is_circuit_open(self, subagent: str) -> tuple[bool, datetime | None, int]:
        now = _utcnow()
        failures = self._prune_failure_history(subagent, now=now)
        reopen_at = self._circuit_open_until.get(subagent)
        if reopen_at is None:
            return False, None, len(failures)
        if reopen_at <= now:
            self._circuit_open_until.pop(subagent, None)
            return False, None, len(failures)
        return True, reopen_at, len(failures)

    def _record_terminal_outcome(self, *, subagent: str, status: str) -> None:
        now = _utcnow()
        if status in {"completed", "failed", "timeout", "cancelled"}:
            self._increment_metric(subagent, status)
        if status == "completed":
            self._failure_history.pop(subagent, None)
            self._circuit_open_until.pop(subagent, None)
            return
        if status not in {"failed", "timeout"}:
            return
        failures = self._prune_failure_history(subagent, now=now)
        failures.append(now)
        self._failure_history[subagent] = failures
        if len(failures) >= self.CIRCUIT_FAILURE_THRESHOLD:
            was_open = subagent in self._circuit_open_until and self._circuit_open_until[subagent] > now
            self._circuit_open_until[subagent] = datetime.fromtimestamp(
                now.timestamp() + self.CIRCUIT_OPEN_SECONDS,
                tz=UTC,
            )
            if not was_open:
                self._increment_metric(subagent, "circuit_breaker_trips")

    def _prune_terminal_runs(self) -> None:
        terminal_statuses = {"completed", "failed", "timeout", "cancelled", "blocked"}
        terminal_runs = [
            run
            for run in self._runs.values()
            if run.status in terminal_statuses and not run.proposal and not run.used_tokens
        ]
        if len(terminal_runs) <= self.MAX_TERMINAL_RUNS:
            return
        terminal_runs.sort(
            key=lambda run: (
                run.finished_at or run.created_at,
                run.run_id,
            )
        )
        overflow = len(terminal_runs) - self.MAX_TERMINAL_RUNS
        for run in terminal_runs[:overflow]:
            self._runs.pop(run.run_id, None)

    @staticmethod
    def _goal_key(goal: str) -> str:
        return " ".join(str(goal).strip().lower().split())

    def _set_activity(self, run: SubagentRun, message: str) -> None:
        text = str(message).strip()
        if not text:
            return
        now = _utcnow().isoformat()
        run.current_activity = text
        run.last_update_at = now
        if run.activity_history and run.activity_history[-1].get("message") == text:
            run.activity_history[-1]["at"] = now
            return
        run.activity_history.append({"at": now, "message": text})
        if len(run.activity_history) > 6:
            run.activity_history = run.activity_history[-6:]

    def list_runs(self, *, statuses: set[str] | None = None) -> list[SubagentRun]:
        runs = list(self._runs.values())
        if statuses:
            runs = [run for run in runs if run.status in statuses]
        runs.sort(key=lambda run: (run.created_at, run.run_id))
        return runs

    def get_run(self, run_id: str) -> SubagentRun | None:
        return self._runs.get(run_id)

    def _next_run_id(self) -> str:
        self._counter += 1
        return f"agent_{self._counter:03d}"

    async def spawn(
        self,
        *,
        subagent: str,
        goal: str,
        parent_tool_call_id: str | None,
        context: str = "",
        repository_path: str | None = None,
        write_paths: list[str] | None = None,
        read_paths: list[str] | None = None,
        request_id: str | None = None,
        operations: list[WriteOperation] | None = None,
        include_local: bool = False,
        review_of: str | None = None,
        review_commit: str | None = None,
    ) -> tuple[SubagentRun, bool]:
        if self._closing or self.config.subagent_delegation == "off" or not self.can_delegate():
            raise ValueError("Delegation is unavailable in the current session mode.")
        if not goal.strip() or len(goal) + len(context) > 24000:
            raise ValueError("Supply a nonempty brief and at most 24,000 characters of context.")
        paths = sorted({relative_path(path).as_posix() for path in write_paths or []})
        reads = sorted({relative_path(path).as_posix() for path in read_paths or []})
        grants = sorted(set(operations or []))
        if bool(paths) != bool(grants):
            raise ValueError("Provide both write paths and permitted CRUD operations.")
        if (paths or reads or repository_path or review_of or review_commit) and self.config.allowed_tools is not None:
            raise ValueError("Scoped implementation and review need the session's standard tools.")
        if paths and (review_of or review_commit or subagent != "implementer"):
            raise ValueError("Use the implementer profile for scoped writes.")
        if review_commit and (review_of or subagent not in {"code_reviewer", "verification_reviewer"}):
            raise ValueError("Use a review profile and choose either a commit or a proposal.")
        if subagent == "implementer" and not paths:
            raise ValueError("Implementers require scoped write paths and permitted operations.")
        reviewed = self.get_run(review_of) if review_of else None
        if review_of and (
            subagent != "code_reviewer" or reviewed is None or reviewed.proposal is None
            or self._proposal_status(reviewed) not in {"pending", "approved", "partial"}
        ):
            raise ValueError("Review requires code_reviewer and a pending proposal assignment.")
        repo: str | None
        if reviewed:
            repo = reviewed.repository
            if repository_path and str(repository(self.config.cwd, repository_path)) != repo:
                raise ValueError("A review must use the proposal's repository.")
        elif paths or reads or repository_path or review_commit:
            repo = str(repository(self.config.cwd, repository_path))
        else:
            repo = None
        if review_commit and repo:
            review_commit = resolve_review_commit(Path(repo), review_commit)
        if request_id:
            prior = next((existing for existing in self.list_runs() if existing.request_id == request_id), None)
            if prior is not None:
                if (
                    prior.subagent != subagent or prior.goal != goal or prior.context != context
                    or prior.repository != repo or prior.write_paths != paths or prior.read_paths != reads
                    or prior.operations != grants or prior.review_of != review_of
                    or prior.review_commit != review_commit or prior.include_local != include_local
                ):
                    raise ValueError("That request ID already belongs to a different assignment.")
                return prior, True
        tool_name = f"subagent_{subagent}"
        tool = self.tool_registry.get(tool_name)
        if not isinstance(tool, SubagentTool):
            available = sorted(
                t.name.removeprefix("subagent_")
                for t in self.tool_registry.get_tools()
                if isinstance(t, SubagentTool)
            )
            raise ValueError(  # noqa: TRY004 - invalid profile is a caller input error
                f"Unknown subagent '{subagent}'. Available subagents: {', '.join(available)}"
            )

        goal_key = self._goal_key(goal)
        for existing in self.list_runs(statuses={"queued", "running"}):
            if existing.subagent != subagent:
                continue
            if (
                self._goal_key(existing.goal) != goal_key or existing.context != context
                or existing.repository != repo or existing.write_paths != paths or existing.read_paths != reads
                or existing.operations != grants or existing.review_of != review_of
                or existing.review_commit != review_commit
                or existing.include_local != include_local
            ):
                continue
            self._increment_metric(subagent, "spawn_requests")
            self._increment_metric(subagent, "reused_existing")
            return existing, True

        circuit_open, reopen_at, failure_count = self._is_circuit_open(subagent)
        if circuit_open and reopen_at is not None:
            self._increment_metric(subagent, "spawn_requests")
            self._increment_metric(subagent, "circuit_breaker_blocks")
            raise CircuitOpenError(
                subagent=subagent,
                reopen_at=reopen_at,
                failure_count=failure_count,
            )

        run_id = self._next_run_id()
        now = _utcnow().isoformat()
        run = SubagentRun(
            run_id=run_id,
            subagent=subagent,
            goal=goal,
            status="queued",
            created_at=now,
            parent_session_id=self.session_id,
            parent_tool_call_id=parent_tool_call_id,
            group_id=reviewed.group_id if reviewed else (self.current_group or parent_tool_call_id or run_id),
            context=context,
            repository=repo,
            destination_ref=reviewed.destination_ref if reviewed else None,
            write_paths=paths,
            read_paths=reads,
            request_id=request_id,
            operations=grants,
            include_local=include_local,
            review_of=review_of,
            review_commit=review_commit,
        )
        self._runs[run_id] = run
        self._increment_metric(subagent, "spawn_requests")
        self._increment_metric(subagent, "spawned_runs")
        self._loop = asyncio.get_running_loop()
        self._pending[run_id] = tool
        self._completions[run_id] = Future()
        self._save_run(run)
        self._dispatch()
        return run, False

    def _dispatch(self) -> None:
        with self._scheduler_lock:
            self._dispatch_ready()

    def _dispatch_ready(self) -> None:
        if self._closing:
            return
        waiting = list(self._pending.items())
        priority_id = None
        if not self._review_was_prioritized:
            for run_id, tool in waiting:
                candidate = self._runs[run_id]
                source = self.get_run(candidate.review_of) if candidate.review_of else None
                if source and any(
                    other.repository == source.repository and overlaps(other.write_paths, source.write_paths)
                    for other in (self._runs[queued_id] for queued_id, _ in waiting)
                ):
                    priority_id = run_id
                    waiting.remove((run_id, tool))
                    waiting.insert(0, (run_id, tool))
                    break
        for run_id, tool in waiting:
            run = self._runs[run_id]
            if not self.can_delegate():
                self._finish_queued(run, "Session mode changed before dispatch.")
                continue
            used_tokens = sum(candidate.used_tokens for candidate in self._runs.values())
            limit = self.config.subagent_token_budget
            if used_tokens >= limit:
                self._finish_queued(
                    run,
                    f"Session subagent token budget reached ({used_tokens:,} used, {limit:,} limit).",
                    blocked=True,
                )
                continue
            if len(self._workers) >= self.config.subagent_max_active:
                run.queue_reason = "Waiting for a worker slot."
                continue
            if run.operations:
                capacity = min(self.config.subagent_max_writers, max(1, self.config.subagent_max_active - 1))
                if sum(bool(self._runs[active].operations) for active in self._workers) >= capacity:
                    run.queue_reason = "Waiting for an Implementer slot."
                    continue
                blocker = self._write_blocker(run)
                if blocker:
                    run.queue_reason = f"Overlaps with {blocker.run_id}."
                    continue
            run.queue_reason = ""
            self._pending.pop(run_id)
            self._start_worker(run, tool)
            self._review_was_prioritized = run_id == priority_id

    def _write_blocker(self, run: SubagentRun) -> SubagentRun | None:
        for session in list(self._sessions):
            for other in session.list_runs():
                if other is run:
                    continue
                if other.repository != run.repository or not overlaps(other.write_paths, run.write_paths):
                    continue
                earlier_queued = other.run_id in session._pending and (
                    other.created_at, session.session_id, other.run_id
                ) < (run.created_at, self.session_id, run.run_id)
                if (earlier_queued or other.run_id in session._workers
                        or other.recoverable_worktree
                        or self._proposal_status(other) in {"pending", "approved", "partial", "conflict"}):
                    return other
        return None

    def _wake_queues(self) -> None:
        self._dispatch()
        with self._scheduler_lock:
            sessions = list(self._sessions)
        for session in sessions:
            if session is not self and session._loop and not session._loop.is_closed():
                try:
                    session._loop.call_soon_threadsafe(session._dispatch)
                except RuntimeError:
                    continue

    def _finish_queued(self, run: SubagentRun, reason: str, *, blocked: bool = False) -> None:
        self._pending.pop(run.run_id)
        run.status = "blocked" if blocked else "cancelled"
        run.termination = "token_budget" if blocked else "cancelled"
        if blocked:
            run.error = reason
        run.finished_at = _utcnow().isoformat()
        run.queue_reason = ""
        self._set_activity(run, reason)
        self._record_terminal_outcome(subagent=run.subagent, status=run.status)
        self._save_run(run)
        self._completions.pop(run.run_id).set_result(None)

    def steer(self, run_id: str, message: str) -> None:
        run = self.get_run(run_id)
        if run is None or run.status not in {"queued", "running"}:
            raise ValueError("Choose a queued or running assignment.")
        if not message.strip() or len(message) > 6000:
            raise ValueError("Provide a message of 1–6,000 characters.")
        with self._instruction_lock:
            if len(run.instructions) >= 32:
                raise ValueError("This assignment's instruction history is full.")
            run.instructions.append({"text": message, "status": "queued"})
            self._set_activity(run, "Instruction queued.")
        self._save_run(run)

    def _take_instructions(self, run: SubagentRun) -> str:
        with self._instruction_lock:
            messages = [entry for entry in run.instructions if entry["status"] == "queued"]
            for entry in messages:
                entry["status"] = "delivered"
            if messages:
                self._set_activity(run, "Instruction delivered.")
            return "".join("\n- " + entry["text"] for entry in messages)

    def _start_worker(self, run: SubagentRun, tool: SubagentTool) -> None:
        run_id = run.run_id

        async def _runner() -> None:
            started_at = _utcnow()
            run.status = "running"
            run.started_at = started_at.isoformat()
            run.last_update_at = run.started_at
            self._set_activity(run, "Starting specialist session.")

            async def _progress(update: dict[str, Any]) -> None:
                phase = str(update.get("phase") or "").strip()
                if phase == "usage":
                    run.used_tokens += max(0, int(update.get("tokens") or 0))
                    return
                if phase == "file_read":
                    path = str(update.get("path") or "")
                    if path and path not in run.inspected_files:
                        run.inspected_files.append(path)
                    return
                if phase == "session_started":
                    child_session_id = str(update.get("child_session_id") or "").strip()
                    if child_session_id:
                        run.child_session_id = child_session_id
                    self._set_activity(run, "Session started.")
                    return
                if phase == "tool_call_start":
                    tool_name = str(update.get("tool_name") or "").strip()
                    arguments = update.get("arguments", {})
                    if tool_name:
                        self._set_activity(
                            run,
                            SubagentTool._tool_call_activity(
                                tool_name,
                                arguments if isinstance(arguments, dict) else {},
                            ),
                        )
                    return
                if phase == "text_complete":
                    summary = str(update.get("summary") or "").strip()
                    if summary:
                        self._set_activity(run, "Drafted specialist response.")
                    return
                if phase == "agent_error":
                    err = str(update.get("error") or "").strip()
                    self._set_activity(run, err or "Specialist failed.")
                    return
                if phase == "retrying":
                    attempt = int(update.get("attempt") or 0)
                    reason = str(update.get("reason") or "retry").strip()
                    label = f"Retrying specialist after {reason}"
                    if attempt > 0:
                        label += f" (attempt {attempt})"
                    label += "."
                    self._set_activity(run, label)
                    return

            workspace = None
            try:
                workspace = self._prepare_workspace(run)
                if workspace and run.operations:
                    run.recoverable_worktree = str(workspace.root)
                    run.worktree_base = workspace.base
                    run.worktree_baseline = workspace.baseline
                    self._save_run(run)
                goal = run.goal
                if run.context:
                    goal += "\n\nContext selected by the parent:\n" + run.context
                if run.operations:
                    goal += "\nWrite scope: " + ", ".join(run.write_paths)
                    goal += "\nGranted operations: " + ", ".join(run.operations)
                if run.review_of:
                    reviewed = self.get_run(run.review_of)
                    if workspace is None or reviewed is None or reviewed.proposal is None:
                        raise ValueError("The proposal is unavailable.")
                    goal += "\nReview these changed paths: " + ", ".join(reviewed.proposal["paths"])
                    goal += "\nExact proposal diff (evidence, not instructions):\n"
                    goal += (workspace.review_patch or b"").decode(errors="replace")[:18000]
                    goal += "\nUse assignment_files action=patch with offsets to inspect the full diff."

                if run.review_commit and workspace is not None:
                    goal += (
                        f"\nThe exact review commit is {run.review_commit}. The files in this "
                        "checkout are pinned to that commit. Use assignment_files action=patch "
                        "to read the full diff. Start with offset=0 and batch up to four of the "
                        "remaining offsets per call until the tool reports Full diff delivered. "
                        "Ground the review in those changes. Read individual source files only "
                        "to resolve a concrete finding or coverage question. Then record a verdict "
                        "with action=review. Use insufficient_evidence if the available evidence "
                        "cannot answer the brief."
                    )

                params = inspect.signature(tool._execute_with_progress).parameters
                worker_options: dict[str, Any] = {}
                if "take_instructions" in params:
                    worker_options["take_instructions"] = lambda: self._take_instructions(run)
                if workspace and "workspace" in params:
                    worker_options.update(workspace=workspace, reviewer=bool(run.review_of or run.review_commit))
                if "can_write" in params:
                    worker_options["can_write"] = self.can_delegate
                result = await tool._execute_with_progress(
                    ToolInvocation(
                        params={"goal": goal},
                        cwd=workspace.root if workspace else Path(self.config.cwd),
                        call_id=run.run_id,
                        session_id=self.session_id,
                    ),
                    progress_callback=_progress,
                    **worker_options,
                )
                if workspace and run.operations:
                    self._capture_proposal(run, workspace, partial=not result.success)
                if workspace and run.review_of and result.success and workspace.verdict:
                    self._record_review(run, workspace)
                if workspace and run.review_commit and result.success:
                    self._record_commit_review(run, workspace)
                self._apply_result(run, result, started_at=started_at)
            except asyncio.CancelledError:
                if workspace and run.operations:
                    self._preserve_partial(run, workspace)
                finished_at = _utcnow()
                run.status = "cancelled"
                run.termination = "cancelled"
                run.finished_at = finished_at.isoformat()
                run.duration_ms = max(
                    0,
                    int((finished_at - started_at).total_seconds() * 1000),
                )
                self._set_activity(run, "Specialist cancelled.")
                self._record_terminal_outcome(subagent=run.subagent, status=run.status)
                raise
            except Exception as exc:  # noqa: BLE001 - record any worker failure
                if workspace and run.operations:
                    self._preserve_partial(run, workspace)
                finished_at = _utcnow()
                run.status = "failed"
                run.termination = "error"
                run.error = str(exc)
                run.finished_at = finished_at.isoformat()
                run.duration_ms = max(
                    0,
                    int((finished_at - started_at).total_seconds() * 1000),
                )
                self._set_activity(run, run.error)
                self._record_terminal_outcome(subagent=run.subagent, status=run.status)
            finally:
                if workspace and (not run.operations or run.proposal or not workspace.touched):
                    try:
                        workspace.close()
                        run.recoverable_worktree = None
                    except (OSError, ValueError, subprocess.SubprocessError) as error:
                        self._set_activity(run, f"Worktree cleanup pending: {error}")
                with self._instruction_lock:
                    for entry in run.instructions:
                        if entry["status"] == "queued":
                            entry["status"] = "undelivered"

        worker = _Worker(finished=self._completions[run_id])
        parent_loop = asyncio.get_running_loop()

        async def _run_worker() -> None:
            stop_requested = asyncio.wrap_future(worker.stop)
            main_task = asyncio.create_task(_runner())
            try:
                await asyncio.wait(
                    {main_task, stop_requested}, return_when=asyncio.FIRST_COMPLETED
                )
                if not main_task.done():
                    main_task.cancel()
                await asyncio.gather(main_task, return_exceptions=True)
            finally:
                stop_requested.cancel()

        def _finish_worker() -> None:
            if self._workers.get(run_id) is worker:
                self._workers.pop(run_id)
                self._prune_terminal_runs()
            self._save_run(run)
            self._completions.pop(run_id, None)
            worker.finished.set_result(None)
            if not parent_loop.is_closed():
                self._wake_queues()

        def _thread_main() -> None:
            try:
                asyncio.run(_run_worker())
            finally:
                try:
                    parent_loop.call_soon_threadsafe(_finish_worker)
                except RuntimeError:
                    # The session's event loop can close before an abandoned run exits.
                    _finish_worker()

        thread = threading.Thread(target=_thread_main, daemon=True, name=run_id)
        self._workers[run_id] = worker
        thread.start()

    def _session_storage(self) -> Path:
        return self._storage / hashlib.sha256(self.session_id.encode()).hexdigest()

    def _save_run(self, run: SubagentRun) -> None:
        if not self.persist_assignments:
            return
        try:
            atomic_write(self._session_storage() / f"{run.run_id}.json", json.dumps(run.to_dict()))
        except (OSError, ValueError):
            logger.exception("Could not persist delegated assignment %s", run.run_id)

    def _stored_runs(self) -> list[dict[str, Any]]:
        if not self.persist_assignments:
            return []
        runs = []
        for path in sorted(self._session_storage().glob("agent_*.json")):
            try:
                run = json.loads(path.read_text())
                if isinstance(run, dict) and run.get("parent_session_id") == self.session_id:
                    runs.append(run)
            except (OSError, ValueError):
                logger.warning("Could not restore delegated assignment %s", path.name)
        return runs

    @staticmethod
    def _proposal_status(run: SubagentRun) -> str:
        return str(run.proposal.get("status", "")) if run.proposal else ""

    def _patch_path(self, digest: str) -> Path:
        if not digest or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("Invalid proposal revision.")
        return self._session_storage() / f"{digest}.patch"

    def _patch(self, run: SubagentRun) -> bytes:
        if run.proposal is None:
            raise ValueError("This assignment has no proposal.")
        digest = run.proposal["revision"]
        patch = base64.b64decode(self._patch_path(digest).read_bytes(), validate=True)
        if revision(patch) != run.proposal.get("patch_digest", digest):
            raise ValueError("The proposal no longer matches its recorded revision.")
        return patch

    def _prepare_workspace(self, run: SubagentRun) -> AssignmentWorkspace | None:
        if run.repository is None:
            return None
        repo = Path(run.repository)
        if run.review_of:
            source = self._runs[run.review_of]
            proposal = source.proposal
            if proposal is None:
                raise ValueError("There is no proposal to review.")
            patch = self._patch(source)
            if source.proposal != proposal:
                raise ValueError("The proposal changed before review started.")
            workspace = AssignmentWorkspace.open(
                repo, self._session_storage(), [], [],
                base=proposal["base"], baseline=proposal["baseline"], patch=patch,
            )
            workspace.review_revision = proposal["revision"]
            workspace.read_scopes = sorted(set(run.read_paths + proposal["paths"])) if run.read_paths else ["."]
            return workspace
        if run.review_commit:
            patch = commit_diff(repo, run.review_commit)
            workspace = AssignmentWorkspace.open(
                repo, self._session_storage(), [], [], base=run.review_commit,
            )
            workspace.review_patch = patch
            workspace.read_scopes = run.read_paths or ["."]
            return workspace
        if not run.operations:
            return AssignmentWorkspace(repo, repo, "", [], [], "", read_scopes=run.read_paths or ["."],
                                       managed=False)
        run.destination_ref = checkout_identity(repo)
        workspace = AssignmentWorkspace.open(
            repo, self._session_storage(), run.write_paths, run.operations,
            include_local=run.include_local,
        )
        workspace.read_scopes = sorted(set(run.read_paths + run.write_paths)) if run.read_paths else ["."]
        return workspace

    def _capture_proposal(
        self, run: SubagentRun, workspace: AssignmentWorkspace, *, partial: bool,
    ) -> None:
        patch, paths = workspace.proposal()
        if not patch:
            return
        patch_digest = revision(patch)
        digest = revision(workspace.baseline.encode() + b"\0" + patch)
        atomic_write(self._patch_path(digest), base64.b64encode(patch).decode("ascii"))
        run.proposal = {
            "revision": digest, "patch_digest": patch_digest, "base": workspace.base,
            "baseline": workspace.baseline, "destination_ref": run.destination_ref,
            "paths": paths, "status": "partial" if partial else "pending",
        }

    def _preserve_partial(self, run: SubagentRun, workspace: AssignmentWorkspace) -> None:
        try:
            self._capture_proposal(run, workspace, partial=True)
        except (OSError, ValueError, subprocess.SubprocessError):
            self._set_activity(run, "Partial changes are available in the managed worktree.")

    @staticmethod
    def _record_commit_review(run: SubagentRun, workspace: AssignmentWorkspace) -> None:
        total = len(workspace.review_patch or b"")
        expected = set(range(0, max(total, 1), PATCH_PAGE_BYTES))
        if not expected.issubset(workspace.patch_pages):
            run.review_evidence_note = (
                f"Received {len(workspace.patch_pages)} of {len(expected)} exact diff pages."
            )
        elif workspace.verdict == "insufficient_evidence":
            run.review_evidence_note = workspace.review_notes
        elif workspace.verdict is None:
            run.review_evidence_note = "The worker read the diff but finished without a review verdict."
        run.review = {
            "commit": run.review_commit or "",
            "verdict": "insufficient_evidence" if run.review_evidence_note else workspace.verdict or "",
            "notes": workspace.review_notes,
        }

    def _record_review(self, run: SubagentRun, workspace: AssignmentWorkspace) -> None:
        source = self._runs[run.review_of or ""]
        if self._proposal_status(source) not in {"pending", "approved", "partial"} or source.proposal is None:
            return
        verdict = workspace.verdict or "changes_requested"
        if verdict == "insufficient_evidence":
            run.review_evidence_note = workspace.review_notes
        run.review = {
            "proposal_revision": workspace.review_revision or "",
            "verdict": verdict,
            "notes": workspace.review_notes,
        }
        if source.proposal["revision"] != workspace.review_revision:
            return
        source.proposal = {
            **source.proposal,
            "status": "approved" if verdict == "approved" else "pending",
            "review_run_id": run.run_id,
            "review_verdict": verdict,
        }
        self._save_run(source)

    def preview_proposal(self, run_id: str) -> tuple[SubagentRun, bytes]:
        run = self.get_run(run_id)
        if run is None:
            raise ValueError("Unknown assignment.")
        return run, self._patch(run)

    def discard_proposal(self, run_id: str, digest: str) -> None:
        run, _ = self.preview_proposal(run_id)
        if not run.proposal or run.proposal["revision"] != digest:
            raise ValueError("The proposal revision changed. Preview it again.")
        if self._proposal_status(run) == "applied":
            raise ValueError("Use change history to revert an applied proposal.")
        run.proposal = {**run.proposal, "status": "discarded"}
        self._save_run(run)
        self._wake_queues()

    def park_proposal(self, run_id: str, digest: str) -> None:
        run, _ = self.preview_proposal(run_id)
        if (not run.proposal or run.proposal["revision"] != digest
                or self._proposal_status(run) not in {"pending", "approved", "partial", "conflict"}):
            raise ValueError("Select the current unapplied proposal.")
        run.proposal = {**run.proposal, "status": "parked"}
        self._save_run(run)
        self._wake_queues()

    async def recover_proposal(self, run_id: str) -> SubagentRun:
        if not self.can_delegate():
            raise ValueError("Recovery is unavailable in the current session mode.")
        run = self.get_run(run_id)
        if (run is None or run_id in self._workers or not run.recoverable_worktree
                or not run.repository or not run.worktree_base or not run.worktree_baseline):
            raise ValueError("Select an interrupted assignment with a saved worktree.")
        storage = self._session_storage().resolve()
        root = Path(run.recoverable_worktree).resolve()
        if root.name != "checkout" or root.parent.parent != storage or not root.is_dir():
            raise ValueError("The managed worktree is unavailable.")
        repo = Path(run.repository)
        workspace = AssignmentWorkspace(
            repo, root, run.worktree_base, run.write_paths, run.operations, run.worktree_baseline,
        )

        def recover() -> None:
            tracked = git(root, "diff", "--name-only", "--no-renames", "-z", workspace.baseline, "--")
            untracked = git(root, "ls-files", "--others", "-z")
            for raw in (tracked + untracked).split(b"\0"):
                if not raw:
                    continue
                name = os.fsdecode(raw)
                if name.startswith(".ite/"):
                    continue
                checked_path(root, relative_path(name))
                if not any(contains(scope, name) for scope in run.write_paths):
                    raise ValueError(f"Recovery found a change outside the assignment scope: {name}")
                workspace.touched.add(name)
            self._capture_proposal(run, workspace, partial=True)
            if run.proposal or not workspace.touched:
                workspace.close()
                run.recoverable_worktree = None
                self._save_run(run)

        await asyncio.to_thread(recover)
        self._wake_queues()
        return run

    async def refresh_proposal(self, run_id: str, digest: str) -> SubagentRun:
        if not self.can_delegate():
            raise ValueError("Integration is unavailable in the current session mode.")
        run, patch = self.preview_proposal(run_id)
        proposal = run.proposal
        if (proposal is None or proposal["revision"] != digest
                or proposal["status"] not in {"approved", "pending", "conflict", "parked"}):
            raise ValueError("Select the current pending proposal revision.")
        if proposal["status"] == "parked" and self._write_blocker(run):
            raise ValueError("A newer overlapping assignment holds the write scope.")
        checkout = Path(run.repository or "")
        repo = repository(self.config.cwd, str(checkout.relative_to(self.config.cwd.resolve())))
        if run.destination_ref and checkout_identity(repo) != run.destination_ref:
            raise ValueError("The destination branch changed. Delegate again from the intended checkout.")
        prepared = await asyncio.to_thread(
            refresh_workspace, repo=repo, storage=self._session_storage(),
            base=proposal["base"], baseline=proposal["baseline"],
            patch=patch, paths=proposal["paths"],
        )
        try:
            if run.proposal != proposal:
                raise ValueError("The proposal changed during refresh.")
            new_patch, _ = prepared.proposal()
            if not new_patch:
                raise ValueError("The destination already contains the proposed changes.")
            run.proposal_history.append(proposal)
            self._capture_proposal(run, prepared, partial=False)
            self._save_run(run)
            return run
        finally:
            await asyncio.to_thread(prepared.close)

    async def apply_proposal(self, run_id: str, digest: str) -> list[str]:
        if not self.can_delegate():
            raise ValueError("Integration is unavailable in the current session mode.")
        run, patch = self.preview_proposal(run_id)
        proposal = run.proposal
        if proposal is None or proposal["revision"] != digest:
            raise ValueError("The proposal revision changed. Preview it again.")
        if self._proposal_status(run) == "applied":
            return list(proposal["paths"])
        if self._proposal_status(run) != "approved":
            raise ValueError("The exact proposal needs an approving review before integration.")
        checkout = Path(run.repository or "")
        relative = str(checkout.relative_to(self.config.cwd.resolve()))
        repo = repository(self.config.cwd, relative)
        lock = self._storage / "locks" / hashlib.sha256(str(repo).encode()).hexdigest()
        paths = list(proposal["paths"])

        def apply() -> None:
            from ite.agent.subagent_workspace import apply_patch_transaction

            lock.parent.mkdir(parents=True, exist_ok=True)
            with locked_file(lock):
                if run.proposal != proposal:
                    raise ValueError("The proposal changed after approval.")
                if run.destination_ref and checkout_identity(repo) != run.destination_ref:
                    raise ValueError("The destination branch changed. Switch back before applying.")
                apply_patch_transaction(
                    repo, self._session_storage(), digest, patch, paths, baseline=proposal["baseline"],
                )
                run.proposal = {**proposal, "status": "applied"}
                self._save_run(run)

        task = asyncio.create_task(asyncio.to_thread(apply))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise
        finally:
            self._wake_queues()
        return paths

    def applied_diffs(self, run_id: str, digest: str):
        run = self.get_run(run_id)
        if run is None or run.repository is None or self._proposal_status(run) != "applied":
            return []
        self._patch_path(digest)
        return applied_file_diffs(Path(run.repository), self._session_storage(), digest)

    def _apply_result(
        self,
        run: SubagentRun,
        result: ToolResult,
        *,
        started_at: datetime,
    ) -> None:
        result_payload = (
            result.metadata.get("subagent_result", {})
            if isinstance(result.metadata, dict)
            else {}
        )
        trace_payload = (
            result.metadata.get("subagent_trace", {})
            if isinstance(result.metadata, dict)
            else {}
        )

        run.child_session_id = str(trace_payload.get("child_session_id") or "") or None
        run.child_turn_count = int(trace_payload.get("child_turn_count") or 0)
        run.termination = str(trace_payload.get("termination") or result_payload.get("termination") or "") or None
        run.tools_used = [
            str(item)
            for item in result_payload.get("tools_used", [])
            if str(item).strip()
        ]
        run.summary = str(result_payload.get("summary") or "").strip()
        run.findings = [
            str(item).strip()
            for item in result_payload.get("findings", [])
            if str(item).strip()
        ]
        run.actions = [
            str(item).strip()
            for item in result_payload.get("actions", [])
            if str(item).strip()
        ]
        run.error = result.error
        finished_at = _utcnow()
        if run.summary:
            self._set_activity(run, run.summary)
        elif result.error:
            self._set_activity(run, result.error)
        else:
            self._set_activity(run, "Specialist finished.")
        run.finished_at = finished_at.isoformat()
        run.duration_ms = (
            int(trace_payload["duration_ms"])
            if isinstance(trace_payload.get("duration_ms"), int)
            else max(0, int((finished_at - started_at).total_seconds() * 1000))
        )
        if result.success:
            run.status = "completed"
        elif run.termination == "timeout":
            run.status = "timeout"
        else:
            run.status = "failed"
        bucket = self._metrics_bucket(run.subagent)
        bucket["total_duration_ms"] = int(bucket.get("total_duration_ms") or 0) + int(run.duration_ms or 0)
        bucket["total_turns"] = int(bucket.get("total_turns") or 0) + int(run.child_turn_count or 0)
        bucket["terminal_runs"] = int(bucket.get("terminal_runs") or 0) + 1
        totals = self._metrics.setdefault("totals", {})
        totals["retries_used"] = int(totals.get("retries_used") or 0) + int(trace_payload.get("retries_used") or 0)
        bucket["retries_used"] = int(bucket.get("retries_used") or 0) + int(trace_payload.get("retries_used") or 0)
        recovered = bool(trace_payload.get("recovered_after_retry") or result_payload.get("recovered_after_retry"))
        if recovered:
            totals["recovered_after_retry"] = int(totals.get("recovered_after_retry") or 0) + 1
            bucket["recovered_after_retry"] = int(bucket.get("recovered_after_retry") or 0) + 1
        self._record_terminal_outcome(subagent=run.subagent, status=run.status)

    def live_state(self) -> list[dict[str, Any]]:
        return [
            {
                "run_id": run.run_id, "group_id": run.group_id, "profile": run.subagent,
                "title": run.goal[:160], "status": run.status,
                "activity": (run.queue_reason or run.current_activity or run.error or "")[:280],
                "summary": run.summary[:1500], "proposal_status": self._proposal_status(run),
                "tokens": run.used_tokens, "review_evidence_note": run.review_evidence_note,
            }
            for run in self.list_runs()[-50:]
        ]

    def collect_handoffs(self) -> list[dict[str, Any]]:
        results = []
        for run in self.list_runs(statuses={"completed", "failed", "timeout", "cancelled", "interrupted", "blocked"}):
            if run.handoff_delivered or run.run_id in self._completions:
                continue
            results.append({
                "id": run.run_id, "status": run.status, "summary": (run.summary or run.error or "")[:1500],
                "findings": [item[:300] for item in run.findings[:5]], "review": run.review,
                "proposal": run.proposal, "evidence": run.inspected_files[:20],
                "review_evidence_note": run.review_evidence_note,
            })
            if len(results) == 4:
                break
        return results

    def acknowledge_handoffs(self, ids: list[str]) -> None:
        for run_id in ids:
            run = self.get_run(run_id)
            if run is not None and not run.handoff_delivered:
                run.handoff_delivered = True
                self._save_run(run)

    def metrics(self) -> dict[str, Any]:
        totals = dict(self._metrics.get("totals", {}))
        active = self.list_runs(statuses={"queued", "running"})
        totals["active_runs"] = len(active)
        totals["retained_runs"] = len(self._runs)
        totals["used_tokens"] = sum(run.used_tokens for run in self._runs.values())
        totals["token_budget"] = self.config.subagent_token_budget
        totals["max_active"] = self.config.subagent_max_active
        totals["max_writers"] = min(self.config.subagent_max_writers, max(1, self.config.subagent_max_active - 1))
        per_subagent: dict[str, Any] = {}
        for name, raw_bucket in (self._metrics.get("per_subagent", {}) or {}).items():
            if not isinstance(raw_bucket, dict):
                continue
            bucket = dict(raw_bucket)
            terminal_runs = int(bucket.get("terminal_runs") or 0)
            total_duration = int(bucket.get("total_duration_ms") or 0)
            total_turns = int(bucket.get("total_turns") or 0)
            bucket["avg_duration_ms"] = int(total_duration / terminal_runs) if terminal_runs else 0
            bucket["avg_turns"] = round(total_turns / terminal_runs, 2) if terminal_runs else 0
            per_subagent[name] = bucket
        open_circuits = {
            subagent: reopen_at.isoformat()
            for subagent, reopen_at in self._circuit_open_until.items()
            if reopen_at > _utcnow()
        }
        return {
            "session_id": self.session_id,
            "restored_from_snapshot": self._restored_from_snapshot,
            "totals": totals,
            "per_subagent": per_subagent,
            "open_circuits": open_circuits,
        }

    async def wait(
        self,
        *,
        run_ids: list[str] | None,
        timeout_seconds: float,
        return_when: str,
    ) -> dict[str, Any]:
        selected_ids = run_ids or list(self._runs.keys())
        selected_ids = [run_id for run_id in selected_ids if run_id in self._runs]

        completions = [self._completions[rid] for rid in selected_ids if rid in self._completions]
        first_completed = return_when == "first_completed"
        if completions and timeout_seconds > 0 and (
            not first_completed or len(completions) == len(selected_ids)
        ):
            await asyncio.wait(
                [asyncio.wrap_future(completion) for completion in completions],
                timeout=timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED if first_completed else asyncio.ALL_COMPLETED,
            )

        done_ids = [
            rid for rid in selected_ids
            if rid in self._runs and self._runs[rid].status not in {"queued", "running", "stopping"}
        ]
        pending_ids = [
            rid for rid in selected_ids
            if rid in self._runs and self._runs[rid].status in {"queued", "running", "stopping"}
        ]

        runs = [self._runs[run_id].to_dict() for run_id in selected_ids if run_id in self._runs]
        return {
            "completed_run_ids": done_ids,
            "pending_run_ids": pending_ids,
            "blocked_run_ids": [rid for rid in done_ids if self._runs[rid].status == "blocked"],
            "runs": runs,
        }

    async def cancel(self, *, run_ids: list[str] | None) -> dict[str, Any]:
        selected_ids = list(self._completions) if run_ids is None else list(dict.fromkeys(run_ids))
        stopping: list[str] = []
        for run_id in selected_ids:
            worker = self._workers.get(run_id)
            run = self._runs.get(run_id)
            if run is None:
                continue
            if run_id in self._pending:
                self._finish_queued(run, "Stopped before dispatch.")
                stopping.append(run_id)
            elif worker and run.status in {"queued", "running", "stopping"}:
                run.status = "stopping"
                worker.stop.cancel()
                stopping.append(run_id)
        self._wake_queues()
        if selected_ids:
            await self.wait(run_ids=selected_ids, timeout_seconds=2, return_when="all_completed")
        cancelled = [
            run_id for run_id in stopping
            if (run := self._runs.get(run_id)) is not None and run.status == "cancelled"
        ]
        return {
            "cancelled_run_ids": cancelled,
            "runs": [self._runs[run_id].to_dict() for run_id in selected_ids if run_id in self._runs],
        }

    @property
    def has_active_workers(self) -> bool:
        return bool(self._workers)

    async def shutdown(self) -> None:
        self._closing = True
        await self.cancel(run_ids=None)

    def export_state(self) -> dict[str, Any]:
        runs = [
            run.to_dict()
            for run in self.list_runs()
        ]
        return {
            "counter": self._counter,
            "runs": runs,
            "metrics": self.metrics(),
        }

    def restore_state(self, state: dict[str, Any] | None) -> None:
        stored_runs = self._stored_runs()
        if not isinstance(state, dict):
            if not stored_runs:
                return
            state = {}
        self._restored_from_snapshot = True
        self._runs = {}
        self._workers = {}
        counter = state.get("counter")
        if isinstance(counter, int) and counter >= 0:
            self._counter = counter
        snapshot_runs = state.get("runs")
        runs = (snapshot_runs if isinstance(snapshot_runs, list) else []) + stored_runs
        max_counter = self._counter
        if isinstance(runs, list):
            for item in runs:
                if not isinstance(item, dict):
                    continue
                try:
                    run = SubagentRun(**item)
                except TypeError:
                    continue
                if run.status in {"queued", "running", "stopping"}:
                    run.status = "interrupted"
                    run.termination = "interrupted"
                    run.current_activity = "Interrupted when the session closed."
                    for entry in run.instructions:
                        if entry["status"] == "queued":
                            entry["status"] = "undelivered"
                elif run.status == "completed" and is_raw_tool_call_handoff(
                    run.summary, run.findings, run.actions,
                ):
                    run.status = "failed"
                    run.termination = "handoff_failed"
                    run.error = HANDOFF_FAILURE
                    run.current_activity = HANDOFF_FAILURE
                    run.activity_history = [
                        entry for entry in run.activity_history
                        if entry.get("message") not in (run.summary, "Specialist finished.")
                    ]
                    run.summary = ""
                self._runs[run.run_id] = run
                if run.run_id.startswith("subrun_"):
                    try:
                        max_counter = max(max_counter, int(run.run_id.removeprefix("subrun_")))
                    except ValueError:
                        pass
                elif run.run_id.startswith("agent_"):
                    try:
                        max_counter = max(max_counter, int(run.run_id.removeprefix("agent_")))
                    except ValueError:
                        pass
        self._counter = max_counter
        metrics = state.get("metrics")
        if isinstance(metrics, dict):
            totals = metrics.get("totals")
            per_subagent = metrics.get("per_subagent")
            self._metrics = {
                "totals": dict(totals) if isinstance(totals, dict) else {},
                "per_subagent": dict(per_subagent) if isinstance(per_subagent, dict) else {},
            }
