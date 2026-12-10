"""Exercise delegated CRUD, independent review, and working-tree integration."""

from pathlib import Path

import pytest

from ite.agent.subagent_runtime import SubagentRuntime
from ite.agent.subagent_workspace import AssignmentFiles, git
from ite.config.config import Config
from ite.tools.base import ToolInvocation, ToolResult
from ite.tools.registry import create_default_registry


def commit_fixture(repo: Path) -> None:
    git(repo, "init", "-q")
    for name in ("edit", "delete", "rename", "keep"):
        (repo / name).write_text(f"{name} baseline\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.test",
        "commit", "-qm", "baseline")


def test_review_and_apply_preserve_user_index(tmp_path):
    import asyncio

    repo = tmp_path / "repo"
    repo.mkdir()
    commit_fixture(repo)
    (repo / "edit").write_text("local baseline\n")
    (repo / "keep").write_text("staged\n")
    git(repo, "add", "keep")
    (repo / "keep").write_text("unstaged\n")
    (repo / "user-only").write_text("untracked\n")
    staged = git(repo, "diff", "--cached", "--binary")
    config = Config(cwd=repo, api_key="test")
    registry = create_default_registry(config)
    runtime = SubagentRuntime(config=config, session_id="crud-test", tool_registry=registry)
    runtime._storage = tmp_path / "store"

    async def implement(invocation, progress_callback=None, *, workspace, reviewer=False):
        tool = AssignmentFiles(config, workspace, reviewer=reviewer)
        changes = [
            {"action": "read", "path": "edit"},
            {"action": "create", "path": "new", "content": "new file\n"},
            {"action": "update", "path": "edit", "content": "implemented\n"},
            {"action": "rename", "path": "rename", "destination": "renamed"},
            {"action": "delete", "path": "delete"},
        ]
        for params in changes:
            result = await tool.execute(ToolInvocation(params=params, cwd=workspace.root))
            assert result.success, result.error
        denied = await tool.execute(ToolInvocation(
            params={"action": "delete", "path": "keep"}, cwd=workspace.root,
        ))
        assert not denied.success
        return ToolResult.success_result("Implemented")

    async def review(invocation, progress_callback=None, *, workspace, reviewer=False):
        tool = AssignmentFiles(config, workspace, reviewer=reviewer)
        assert (workspace.root / "edit").read_text() == "implemented\n"
        assert (repo / "edit").read_text() == "local baseline\n"
        denied = await tool.execute(ToolInvocation(
            params={"action": "delete", "path": "edit"}, cwd=workspace.root,
        ))
        assert not denied.success
        return await tool.execute(ToolInvocation(
            params={"action": "review", "verdict": "approved", "content": "Verified scoped CRUD."},
            cwd=workspace.root,
        ))

    async def scenario():
        registry.get("subagent_implementer")._execute_with_progress = implement
        registry.get("subagent_code_reviewer")._execute_with_progress = review
        worker, _ = await runtime.spawn(
            subagent="implementer", goal="Implement CRUD", parent_tool_call_id="group-1",
            write_paths=["create", "new", "edit", "delete", "rename", "renamed"],
            operations=["create", "update", "delete"], include_local=True,
        )
        await runtime.wait(run_ids=[worker.run_id], timeout_seconds=5, return_when="all_completed")
        assert worker.proposal is not None, worker.error
        digest = worker.proposal["revision"]
        with pytest.raises(ValueError, match="approving review"):
            await runtime.apply_proposal(worker.run_id, digest)
        reviewer, _ = await runtime.spawn(
            subagent="code_reviewer", goal="Review the changes", parent_tool_call_id=None,
            review_of=worker.run_id,
        )
        await runtime.wait(run_ids=[reviewer.run_id], timeout_seconds=5, return_when="all_completed")
        assert reviewer.review, reviewer.error
        assert reviewer.group_id == worker.group_id
        paths = await runtime.apply_proposal(worker.run_id, digest)
        assert set(paths) == {"new", "edit", "delete", "rename", "renamed"}
        assert await runtime.apply_proposal(worker.run_id, digest) == paths
        await runtime.shutdown()

    asyncio.run(scenario())
    assert (repo / "edit").read_text() == "implemented\n"
    assert (repo / "new").read_text() == "new file\n"
    assert (repo / "renamed").read_text() == "rename baseline\n"
    assert not (repo / "delete").exists()
    assert not (repo / "rename").exists()
    assert git(repo, "diff", "--cached", "--binary") == staged
    assert (repo / "keep").read_text() == "unstaged\n"
    assert (repo / "user-only").read_text() == "untracked\n"


def test_two_writers_run_and_overlapping_successor_waits_for_disposition(tmp_path):
    import asyncio
    import threading

    repo = tmp_path / "repo"
    repo.mkdir()
    commit_fixture(repo)
    config = Config(cwd=repo, api_key="test")
    registry = create_default_registry(config)
    runtime = SubagentRuntime(config=config, session_id="parallel-test", tool_registry=registry)
    runtime._storage = tmp_path / "store"
    release = threading.Event()
    started = {name: threading.Event() for name in ("first", "second", "overlap", "investigate")}

    async def implement(invocation, progress_callback=None, *, workspace, reviewer=False):
        label = invocation.params["goal"].splitlines()[0]
        started[label].set()
        if label in {"first", "second"}:
            await asyncio.to_thread(release.wait)
        tool = AssignmentFiles(config, workspace, reviewer=reviewer)
        target = "keep" if label == "second" else "edit"
        return await tool.execute(ToolInvocation(
            params={"action": "update", "path": target, "content": label + "\n"},
            cwd=workspace.root,
        ))

    async def investigate(invocation, progress_callback=None):
        started["investigate"].set()
        return ToolResult.success_result("Investigated")

    async def scenario():
        registry.get("subagent_implementer")._execute_with_progress = implement
        registry.get("subagent_codebase_investigator")._execute_with_progress = investigate

        async def launch(label, path):
            run, _ = await runtime.spawn(
                subagent="implementer", goal=label, parent_tool_call_id="group",
                write_paths=[path], operations=["update"],
            )
            return run

        try:
            first = await launch("first", "edit")
            blocked = await launch("overlap", "edit")
            second = await launch("second", "keep")
            investigator, _ = await runtime.spawn(
                subagent="codebase_investigator", goal="investigate", parent_tool_call_id="group",
            )
            await runtime.wait(run_ids=[investigator.run_id], timeout_seconds=5, return_when="all_completed")
            assert await asyncio.to_thread(started["first"].wait, 5)
            assert await asyncio.to_thread(started["second"].wait, 5)
            assert started["investigate"].is_set()
            assert blocked.status == "queued"
            assert not started["overlap"].is_set()
            release.set()
            await runtime.wait(run_ids=[first.run_id, second.run_id], timeout_seconds=5,
                               return_when="all_completed")
            assert first.proposal and second.proposal
            assert blocked.status == "queued"
            runtime.discard_proposal(first.run_id, first.proposal["revision"])
            await runtime.wait(run_ids=[blocked.run_id], timeout_seconds=5, return_when="all_completed")
            assert started["overlap"].is_set()
            assert blocked.proposal
        finally:
            release.set()
            await runtime.shutdown()

    asyncio.run(scenario())


def test_refresh_merges_disjoint_target_changes_and_requires_fresh_review(tmp_path):
    import asyncio

    repo = tmp_path / "repo"
    repo.mkdir()
    commit_fixture(repo)
    (repo / "edit").write_text("old header\nunchanged 1\nunchanged 2\nunchanged 3\nold footer\n")
    git(repo, "add", "edit")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.test",
        "commit", "-qm", "multiline baseline")
    config = Config(cwd=repo, api_key="test")
    registry = create_default_registry(config)
    runtime = SubagentRuntime(config=config, session_id="refresh-test", tool_registry=registry)
    runtime._storage = tmp_path / "store"

    async def implement(invocation, progress_callback=None, *, workspace, reviewer=False):
        path = workspace.root / "edit"
        return await AssignmentFiles(config, workspace, reviewer=False).execute(
            ToolInvocation(params={
                "action": "update", "path": "edit",
                "content": path.read_text().replace("old footer", "new footer"),
            }, cwd=workspace.root)
        )

    async def review(invocation, progress_callback=None, *, workspace, reviewer=False):
        return await AssignmentFiles(config, workspace, reviewer=True).execute(
            ToolInvocation(params={
                "action": "review", "verdict": "approved", "content": "Reviewed current patch.",
            }, cwd=workspace.root)
        )

    async def scenario():
        registry.get("subagent_implementer")._execute_with_progress = implement
        registry.get("subagent_code_reviewer")._execute_with_progress = review
        writer, _ = await runtime.spawn(
            subagent="implementer", goal="Update footer", parent_tool_call_id=None,
            write_paths=["edit"], operations=["update"],
        )
        await runtime.wait(run_ids=[writer.run_id], timeout_seconds=5, return_when="all_completed")

        async def verify():
            reviewer, _ = await runtime.spawn(
                subagent="code_reviewer", goal="Review", parent_tool_call_id=None, review_of=writer.run_id,
            )
            await runtime.wait(run_ids=[reviewer.run_id], timeout_seconds=5, return_when="all_completed")
            assert reviewer.review, reviewer.error

        await verify()
        old_revision = writer.proposal["revision"]
        target = repo / "edit"
        target.write_text(target.read_text().replace("old header", "user header"))
        with pytest.raises(ValueError, match="differs from the reviewed base"):
            await runtime.apply_proposal(writer.run_id, old_revision)

        await runtime.refresh_proposal(writer.run_id, old_revision)
        assert writer.proposal["revision"] != old_revision
        assert writer.proposal_history[0]["revision"] == old_revision
        with pytest.raises(ValueError, match="approving review"):
            await runtime.apply_proposal(writer.run_id, writer.proposal["revision"])
        await verify()
        await runtime.apply_proposal(writer.run_id, writer.proposal["revision"])
        assert target.read_text().startswith("user header")
        assert target.read_text().endswith("new footer\n")
        await runtime.shutdown()

    asyncio.run(scenario())


def test_reup_assignment_controls_at_narrow_width(tmp_path):
    import asyncio
    from datetime import UTC, datetime

    from textual.app import App
    from textual.widgets import DataTable, Input, Static

    from ite.agent.subagent_runtime import SubagentRun
    from ite.ui.reup.subagents import AgentsScreen

    config = Config(cwd=tmp_path, api_key="test")
    runtime = SubagentRuntime(
        config=config, session_id="reup-test", tool_registry=create_default_registry(config),
    )
    run = SubagentRun(
        run_id="agent_001", subagent="code_reviewer", goal="Review login retry handling",
        status="running", created_at=datetime.now(UTC).isoformat(), group_id="group-1",
    )
    runtime._runs[run.run_id] = run

    class TestApp(App):
        def on_mount(self):
            self.push_screen(AgentsScreen(runtime))

    async def scenario():
        async with TestApp().run_test(size=(58, 24)) as pilot:
            screen = pilot.app.screen
            assert screen.query_one(DataTable).row_count == 1
            field = screen.query_one(Input)
            field.focus()
            await pilot.press("f", "o", "c", "u", "s", "enter")
            assert run.instructions == [{"text": "focus", "status": "queued"}]
            assert "Instruction queued" in str(screen.query_one("#agent-feedback", Static).render())
            await pilot.press("escape")
            assert not isinstance(pilot.app.screen, AgentsScreen)

    asyncio.run(scenario())


def test_normal_worker_inference_exposes_only_the_scoped_tool(tmp_path, monkeypatch):
    import asyncio

    from ite.client.llm_client import LLMClient
    from ite.client.response import (
        StreamEvent,
        StreamEventType,
        TextDelta,
        TokenUsage,
        ToolCall,
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    commit_fixture(repo)
    config = Config(cwd=repo, api_key="test", model={"name": "test-model"})
    registry = create_default_registry(config)
    runtime = SubagentRuntime(config=config, session_id="real-worker", tool_registry=registry)
    runtime._storage = tmp_path / "store"
    calls = 0

    async def fake_inference(client, messages, *, tools=None, **kwargs):
        nonlocal calls
        calls += 1
        assert client.config.subagent_worker
        assert [tool["name"] for tool in tools] == ["assignment_files"]
        if calls == 1:
            yield StreamEvent(
                type=StreamEventType.TOOL_CALL_COMPLETE,
                tool_call=ToolCall("edit-call", "assignment_files", {
                    "action": "update", "path": "edit", "content": "new version\n",
                }),
            )
        else:
            assert any("Update completed" in str(message.get("content")) for message in messages)
            yield StreamEvent(
                type=StreamEventType.TEXT_DELTA,
                text_delta=TextDelta('{"summary":"Updated edit","findings":[],"actions":[]}'),
            )
        yield StreamEvent(
            type=StreamEventType.MESSAGE_COMPLETE,
            usage=TokenUsage(prompt_tokens=100, completion_tokens=20, total_tokens=120),
        )

    monkeypatch.setattr(LLMClient, "chat_completion", fake_inference)

    async def scenario():
        run, _ = await runtime.spawn(
            subagent="implementer", goal="Update the assigned file.", parent_tool_call_id=None,
            write_paths=["edit"], operations=["update"],
        )
        await runtime.wait(run_ids=[run.run_id], timeout_seconds=10, return_when="all_completed")
        assert run.status == "completed", (run.error, run.summary, run.activity_history)
        assert run.proposal and run.proposal["paths"] == ["edit"]
        assert run.used_tokens == 240
        assert (repo / "edit").read_text() == "edit baseline\n"
        await runtime.shutdown()

    asyncio.run(scenario())


def test_recover_interrupted_worktree_from_durable_assignment(tmp_path):
    import asyncio

    from ite.agent.subagent_runtime import SubagentRun
    from ite.agent.subagent_workspace import AssignmentWorkspace, checkout_identity

    repo = tmp_path / "repo"
    repo.mkdir()
    commit_fixture(repo)
    config = Config(cwd=repo, api_key="test")
    registry = create_default_registry(config)
    runtime = SubagentRuntime(config=config, session_id="durable-test", tool_registry=registry)
    runtime._storage = tmp_path / "store"
    runtime.persist_assignments = True
    workspace = AssignmentWorkspace.open(repo, runtime._session_storage(), ["edit"], ["update"])
    (workspace.root / "edit").write_text("interrupted work\n")
    run = SubagentRun(
        run_id="agent_001", subagent="implementer", goal="Update edit", status="running",
        created_at="2026-12-10T00:00:00+00:00", parent_session_id=runtime.session_id,
        repository=str(repo), destination_ref=checkout_identity(repo), write_paths=["edit"],
        operations=["update"], recoverable_worktree=str(workspace.root),
        worktree_base=workspace.base, worktree_baseline=workspace.baseline,
    )
    runtime._save_run(run)
    runtime.restore_state(None)
    assert runtime.get_run(run.run_id).status == "interrupted"

    async def scenario():
        recovered = await runtime.recover_proposal(run.run_id)
        assert recovered.proposal["status"] == "partial"
        assert recovered.recoverable_worktree is None
        assert b"+interrupted work" in runtime.preview_proposal(run.run_id)[1]
        assert not workspace.root.exists()
        assert (repo / "edit").read_text() == "edit baseline\n"

    asyncio.run(scenario())


def test_configured_sixteen_worker_ceiling_across_batches(tmp_path):
    import asyncio
    import threading

    config = Config(cwd=tmp_path, api_key="test", subagent_max_active=16)
    registry = create_default_registry(config)
    runtime = SubagentRuntime(config=config, session_id="limit-test", tool_registry=registry)
    release = threading.Event()

    async def worker(invocation, progress_callback=None):
        await asyncio.to_thread(release.wait)
        return ToolResult.success_result("Done")

    registry.get("subagent_codebase_investigator")._execute_with_progress = worker

    async def scenario():
        runs = []
        try:
            for index in range(17):
                run, _ = await runtime.spawn(
                    subagent="codebase_investigator", goal=f"Inspect item {index}",
                    parent_tool_call_id=f"batch-{index // 8}",
                )
                runs.append(run)
            assert len(runtime._workers) == 16
            assert runs[-1].status == "queued"
            assert "worker slot" in runs[-1].queue_reason
            release.set()
            await runtime.wait(run_ids=[run.run_id for run in runs], timeout_seconds=5,
                               return_when="all_completed")
            assert all(run.status == "completed" for run in runs)
        finally:
            release.set()
            await runtime.shutdown()

    asyncio.run(scenario())
