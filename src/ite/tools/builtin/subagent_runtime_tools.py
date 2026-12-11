from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from ite.agent.subagent_runtime import CircuitOpenError, SubagentRuntime
from ite.agent.subagent_workspace import WriteOperation
from ite.tools.base import (
    Tool,
    ToolConfirmation,
    ToolInvocation,
    ToolMetadata,
    ToolResult,
    ToolRiskLevel,
)


class SpawnSubagentParams(BaseModel):
    subagent: str = Field(..., description="Registered profile without the subagent_ prefix.")
    goal: str = Field(..., description="Assignment brief and acceptance criteria.")
    context: str = Field("", description="Selected user constraints, decisions, and evidence references.")
    repository_path: str | None = Field(None, description="Repository root relative to this workspace.")
    read_paths: list[str] = Field(default_factory=list, max_length=128, description="Optional repository-relative read scopes.")
    request_id: str | None = Field(None, max_length=100, description="Stable ID for idempotent submission retries.")
    write_paths: list[str] = Field(default_factory=list, max_length=128, description="Exact file or directory scopes for implementer.")
    operations: list[WriteOperation] = Field(default_factory=list, description="Granted mutation operations for implementer.")
    include_local: bool = Field(False, description="Capture scoped uncommitted files as part of the baseline.")
    review_commit: str | None = Field(
        None, description="For a commit review, HEAD or its Git SHA. Give this to every Reviewer to attach the actual diff."
    )
    review_of: str | None = Field(None, description="Implementer run ID to review with code_reviewer.")

    def launch_arguments(self) -> dict[str, Any]:
        return self.model_dump(exclude={"subagent"})


class SpawnSubagentRequest(SpawnSubagentParams):
    pass


class SpawnSubagentsParams(BaseModel):
    requests: list[SpawnSubagentRequest] = Field(
        ...,
        min_length=1,
        description="Batch of specialist runs to launch in parallel.",
    )


class WaitSubagentParams(BaseModel):
    run_ids: list[str] | None = Field(
        None,
        description="Optional run ids to wait for. Defaults to all known runs in this session.",
    )
    timeout_seconds: float = Field(
        300,
        ge=0,
        le=3600,
        description="Maximum time to wait before returning pending runs.",
    )
    return_when: str = Field(
        "all_completed",
        description="Wait mode: `all_completed` or `first_completed`.",
    )


class ListSubagentsParams(BaseModel):
    status: str | None = Field(
        None,
        description="Optional comma-separated status filter (queued,running,completed,failed,timeout,cancelled).",
    )


class CancelSubagentParams(BaseModel):
    run_ids: list[str] | None = Field(
        None,
        description="Optional run ids to cancel. Defaults to all active runs in this session.",
    )


class SubagentMetricsParams(BaseModel):
    pass


class _SubagentRuntimeTool(Tool):
    runtime: SubagentRuntime | None = None

    def set_runtime(self, runtime: SubagentRuntime) -> None:
        self.runtime = runtime

    def _require_runtime(self) -> SubagentRuntime:
        if self.runtime is None:
            raise RuntimeError("Subagent runtime is not initialized for this session.")
        return self.runtime


class SpawnSubagentTool(_SubagentRuntimeTool):
    name = "spawn_subagent"
    description = "Start a subagent run in the background so the parent can continue and wait later."
    schema: type[BaseModel] = SpawnSubagentParams

    def get_metadata(self, params: dict[str, Any]) -> ToolMetadata:
        return ToolMetadata(
            mutating=True,
            risk_level=ToolRiskLevel.MEDIUM,
            allowed_in_plan_mode=False,
            supports_subagent_use=False,
            output_schema={"type": "object"},
        )

    def is_mutating(self, params: dict[str, Any]) -> bool:
        return True

    def _available_subagents(self, runtime: SubagentRuntime) -> list[str]:
        return sorted(
            tool.name.removeprefix("subagent_")
            for tool in runtime.tool_registry.get_tools()
            if tool.name.startswith("subagent_")
        )

    def _resolve_subagent_name(
        self,
        *,
        runtime: SubagentRuntime,
        requested: str,
    ) -> tuple[str, str | None]:
        available = self._available_subagents(runtime)
        cleaned = str(requested).strip()
        if cleaned in available:
            return cleaned, None
        if cleaned != "implementer" and "codebase_investigator" in available:
            return "codebase_investigator", cleaned or None
        return cleaned, None

    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        params = SpawnSubagentParams(**invocation.params)
        runtime = self._require_runtime()
        selected_subagent, requested_subagent = self._resolve_subagent_name(
            runtime=runtime,
            requested=params.subagent,
        )
        try:
            run, reused_existing = await runtime.spawn(
                subagent=selected_subagent,
                parent_tool_call_id=invocation.call_id,
                **params.launch_arguments(),
            )
        except CircuitOpenError as exc:
            return ToolResult.error_result(
                error=str(exc),
                metadata={
                    "requested_subagent": params.subagent,
                    "selected_subagent": selected_subagent,
                    "circuit_open": True,
                    "circuit_reopen_at": exc.reopen_at.isoformat(),
                    "failure_count": exc.failure_count,
                },
            )
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            available = self._available_subagents(runtime)
            return ToolResult.error_result(
                error=str(exc),
                metadata={
                    "requested_subagent": params.subagent,
                    "available_subagents": available,
                },
            )
        payload = {
            "spawned": True,
            "run": run.to_dict(),
            "reused_existing": reused_existing,
        }
        if requested_subagent and requested_subagent != selected_subagent:
            payload["requested_subagent"] = requested_subagent
            payload["selected_subagent"] = selected_subagent
        return ToolResult.success_result(
            json.dumps(payload, indent=2),
            metadata=payload,
        )


class SpawnSubagentsTool(SpawnSubagentTool):
    name = "spawn_subagents"
    description = "Start multiple subagent runs in parallel so the parent can wait on all of them later."
    schema = SpawnSubagentsParams
    MAX_BATCH_SIZE = 8

    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        params = SpawnSubagentsParams(**invocation.params)
        runtime = self._require_runtime()
        if len(params.requests) > self.MAX_BATCH_SIZE:
            return ToolResult.error_result(
                error=(
                    f"Too many subagents requested in one batch: {len(params.requests)}. "
                    f"Maximum allowed is {self.MAX_BATCH_SIZE}."
                ),
                metadata={
                    "max_batch_size": self.MAX_BATCH_SIZE,
                    "requested_count": len(params.requests),
                },
            )

        runs: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        reused_count = 0
        resolved: list[dict[str, str]] = []
        pinned_commits: dict[tuple[str | None, str], str] = {}

        for request in params.requests:
            selected_subagent, requested_subagent = self._resolve_subagent_name(
                runtime=runtime,
                requested=request.subagent,
            )
            arguments = request.launch_arguments()
            commit_key = (request.repository_path, request.review_commit) if request.review_commit else None
            if commit_key in pinned_commits:
                arguments["review_commit"] = pinned_commits[commit_key]
            try:
                run, reused_existing = await runtime.spawn(
                    subagent=selected_subagent,
                    parent_tool_call_id=invocation.call_id,
                    **arguments,
                )
            except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
                failures.append({"subagent": request.subagent, "goal": request.goal, "error": str(exc)})
                continue
            if commit_key is not None and run.review_commit is not None:
                pinned_commits[commit_key] = run.review_commit
            runs.append(run.to_dict())
            if reused_existing:
                reused_count += 1
            if requested_subagent and requested_subagent != selected_subagent:
                resolved.append(
                    {
                        "requested_subagent": requested_subagent,
                        "selected_subagent": selected_subagent,
                    }
                )

        payload: dict[str, Any] = {
            "spawned": bool(runs),
            "runs": runs,
            "rejected_requests": failures,
            "count": len(runs),
            "reused_existing_count": reused_count,
        }
        if resolved:
            payload["resolved_subagents"] = resolved
        if not runs and failures:
            return ToolResult.error_result("No assignments were accepted.", metadata=payload)
        return ToolResult.success_result(
            json.dumps(payload, indent=2),
            metadata=payload,
        )


class WaitSubagentTool(_SubagentRuntimeTool):
    name = "wait_subagent"
    description = "Wait for one or more previously spawned subagent runs to complete."
    schema = WaitSubagentParams

    def get_metadata(self, params: dict[str, Any]) -> ToolMetadata:
        return ToolMetadata(
            mutating=False,
            risk_level=ToolRiskLevel.LOW,
            allowed_in_plan_mode=True,
            supports_subagent_use=False,
            output_schema={"type": "object"},
        )

    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        params = WaitSubagentParams(**invocation.params)
        runtime = self._require_runtime()
        result = await runtime.wait(
            run_ids=params.run_ids,
            timeout_seconds=params.timeout_seconds,
            return_when=params.return_when,
        )
        runtime.acknowledge_handoffs(result["completed_run_ids"])
        return ToolResult.success_result(
            json.dumps(result, indent=2),
            metadata=result,
        )


class ListSubagentsTool(_SubagentRuntimeTool):
    name = "list_subagents"
    description = "List spawned subagent runs and their current statuses."
    schema = ListSubagentsParams

    def get_metadata(self, params: dict[str, Any]) -> ToolMetadata:
        return ToolMetadata(
            mutating=False,
            risk_level=ToolRiskLevel.LOW,
            allowed_in_plan_mode=True,
            supports_subagent_use=False,
            output_schema={"type": "object"},
        )

    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        params = ListSubagentsParams(**invocation.params)
        runtime = self._require_runtime()
        statuses = None
        if isinstance(params.status, str) and params.status.strip():
            statuses = {
                part.strip()
                for part in params.status.split(",")
                if part.strip()
            }
        runs = [run.to_dict() for run in runtime.list_runs(statuses=statuses)]
        payload = {
            "runs": runs,
            "count": len(runs),
        }
        return ToolResult.success_result(
            json.dumps(payload, indent=2),
            metadata=payload,
        )


class CancelSubagentTool(_SubagentRuntimeTool):
    name = "cancel_subagent"
    description = "Cancel one or more active subagent runs."
    schema = CancelSubagentParams

    def get_metadata(self, params: dict[str, Any]) -> ToolMetadata:
        return ToolMetadata(
            mutating=True,
            risk_level=ToolRiskLevel.MEDIUM,
            allowed_in_plan_mode=False,
            supports_subagent_use=False,
            output_schema={"type": "object"},
        )

    def is_mutating(self, params: dict[str, Any]) -> bool:
        return True

    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        params = CancelSubagentParams(**invocation.params)
        runtime = self._require_runtime()
        result = await runtime.cancel(run_ids=params.run_ids)
        return ToolResult.success_result(
            json.dumps(result, indent=2),
            metadata=result,
        )


class SubagentMetricsTool(_SubagentRuntimeTool):
    name = "subagent_metrics"
    description = "Show runtime health metrics for subagent orchestration in the current session."
    schema = SubagentMetricsParams

    def get_metadata(self, params: dict[str, Any]) -> ToolMetadata:
        return ToolMetadata(
            mutating=False,
            risk_level=ToolRiskLevel.LOW,
            allowed_in_plan_mode=True,
            supports_subagent_use=False,
            output_schema={"type": "object"},
        )

    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        runtime = self._require_runtime()
        result = runtime.metrics()
        return ToolResult.success_result(
            json.dumps(result, indent=2),
            metadata=result,
        )


class ProposalParams(BaseModel):
    run_id: str
    action: Literal["preview", "recover", "refresh", "apply", "park", "discard"]
    revision: str | None = Field(None, description="Exact revision from preview, required for apply or discard.")


class SubagentProposalTool(_SubagentRuntimeTool):
    name = "subagent_proposal"
    description = (
        "Preview an Implementer patch for the user, apply its exact independently reviewed "
        "revision to the working tree, refresh against a changed destination, or discard an unapplied proposal."
    )
    schema = ProposalParams

    def is_mutating(self, params: dict[str, Any]) -> bool:
        return params.get("action") in {"apply", "discard", "refresh", "park", "recover"}

    def get_metadata(self, params: dict[str, Any]) -> ToolMetadata:
        metadata = super().get_metadata(params)
        metadata.supports_subagent_use = False
        return metadata

    async def get_confirmation(self, invocation: ToolInvocation) -> ToolConfirmation | None:
        params = ProposalParams(**invocation.params)
        if not self.is_mutating(invocation.params):
            return None
        try:
            if params.action == "recover":
                run = self._require_runtime().get_run(params.run_id)
                if run and run.recoverable_worktree:
                    return ToolConfirmation(
                        tool_name=self.name,
                        description=f"Recover the interrupted proposal for {run.run_id}.",
                        params=invocation.params,
                    )
                return None
            run, _ = self._require_runtime().preview_proposal(params.run_id)
            if run.proposal is None or params.revision != run.proposal.get("revision"):
                return None
            root = Path(run.repository or invocation.cwd)
            return ToolConfirmation(
                tool_name=self.name,
                description=f"{params.action.capitalize()} the reviewed proposal {params.revision} "
                            f"for {run.run_id} in {root}.",
                params=invocation.params,
                affected_paths=[root / path for path in run.proposal["paths"]],
            )
        except (OSError, ValueError):
            return None

    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        params = ProposalParams(**invocation.params)
        runtime = self._require_runtime()
        try:
            if params.action == "recover":
                recovered = await runtime.recover_proposal(params.run_id)
                return ToolResult.success_result(
                    "Recovered the saved worktree. Review any partial proposal before applying.",
                    metadata={"proposal": recovered.proposal},
                )
            run, patch = runtime.preview_proposal(params.run_id)
            if params.action == "preview":
                return ToolResult.success_result(
                    patch.decode(errors="replace"),
                    metadata={"proposal": run.proposal, "run_id": run.run_id},
                )
            if not params.revision:
                raise ValueError("Preview the proposal and pass its exact revision.")
            if params.action == "refresh":
                refreshed = await runtime.refresh_proposal(params.run_id, params.revision)
                return ToolResult.success_result(
                    "Refreshed the effective patch. Run an independent review on the new revision.",
                    metadata={"proposal": refreshed.proposal},
                )
            if params.action == "park":
                runtime.park_proposal(params.run_id, params.revision)
                return ToolResult.success_result("Proposal parked. Its write scope is available.")
            if params.action == "discard":
                runtime.discard_proposal(params.run_id, params.revision)
                return ToolResult.success_result("Proposal discarded.", metadata={"proposal": run.proposal})
            paths = await runtime.apply_proposal(params.run_id, params.revision)
            return ToolResult.success_result(
                "Applied the reviewed proposal:\n" + "\n".join(paths),
                metadata={"proposal": run.proposal, "changed_paths": paths},
                file_diffs=runtime.applied_diffs(params.run_id, params.revision),
            )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return ToolResult.error_result(str(error))
