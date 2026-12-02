import tempfile
import unittest
from pathlib import Path

from ite.agent.session import Session
from ite.agent.session_manager import SessionManager, SessionSnapshot
from ite.client.response import TokenUsage
from ite.config.config import Config
from ite.tools.base import ToolInvocation

HANDOFF = """Continue the work below.

## Goal
Fix the runtime turn cap and the hourly request limit.

## Already done (do not repeat)
- Raised requestsPerHour to a configurable value.

## Current state
- Typecheck passes; usage tests pass.

## Remaining work
- Verify the CLI message includes the reset time.

## Start here
- Run tests/test_llm_client.py.

## Context to respect
- Do not surface internal counters to users."""


class SessionForkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.config = Config(cwd=Path(self.temp_dir.name), api_key="test")
        self.session = Session(config=self.config)
        await self.session.initialize()
        self.addAsyncCleanup(self._close_session)

    async def _close_session(self) -> None:
        try:
            await self.session.client.close()
            await self.session.mcp_manager.shutdown()
        except Exception:
            pass

    def _seed(self) -> None:
        self.session.name = "Turn cap work"
        self.session.turn_count = 4
        self.session.context_manager.set_messages(
            [
                {"role": "user", "content": "fix the turn cap"},
                {"role": "assistant", "content": "on it"},
                {"role": "user", "content": "and the hourly limit"},
                {"role": "assistant", "content": "working"},
            ]
        )

    def _stub_compactor(self, text: str = HANDOFF):
        async def fake_compact(_context_manager, *, prompt=None):
            # The handoff must be produced by the handoff instruction, not the
            # compaction one.
            assert prompt is not None and "brand-new session" in prompt
            return text, TokenUsage(total_tokens=25)

        self.session.chat_compactor.compact = fake_compact  # type: ignore[method-assign]

    async def test_handoff_snapshot_carries_only_the_brief(self) -> None:
        self._seed()
        self._stub_compactor()

        snapshot, error = await self.session.build_handoff_snapshot(
            workspace_path=str(self.temp_dir.name)
        )

        self.assertIsNone(error)
        assert snapshot is not None
        self.assertEqual(len(snapshot.messages), 1)
        self.assertEqual(snapshot.messages[0]["role"], "user")
        self.assertEqual(snapshot.messages[0]["content"], HANDOFF)
        # The raw transcript must not be carried across.
        self.assertNotIn(
            "fix the turn cap", str(snapshot.messages)
        )

    async def test_handoff_snapshot_links_to_parent_and_starts_clean(self) -> None:
        self._seed()
        self._stub_compactor()

        snapshot, _error = await self.session.build_handoff_snapshot(
            workspace_path=str(self.temp_dir.name)
        )

        assert snapshot is not None
        self.assertNotEqual(snapshot.session_id, self.session.session_id)
        self.assertEqual(snapshot.parent_session_id, self.session.session_id)
        self.assertEqual(snapshot.turn_count, 0)
        self.assertEqual(snapshot.name, "Turn cap work (continued)")
        self.assertTrue(snapshot.name_locked)

    async def test_handoff_leaves_the_parent_untouched(self) -> None:
        self._seed()
        self._stub_compactor()
        parent_id = self.session.session_id

        await self.session.build_handoff_snapshot(
            workspace_path=str(self.temp_dir.name)
        )

        self.assertEqual(self.session.session_id, parent_id)
        self.assertEqual(self.session.turn_count, 4)
        self.assertEqual(self.session.context_manager.message_count, 4)

    async def test_handoff_refuses_an_empty_session(self) -> None:
        snapshot, error = await self.session.build_handoff_snapshot(
            workspace_path=str(self.temp_dir.name)
        )

        self.assertIsNone(snapshot)
        self.assertIn("nothing to carry over", (error or "").lower())

    async def test_handoff_reports_summariser_failure(self) -> None:
        self._seed()

        async def failing_compact(_context_manager, *, prompt=None):
            return None, None

        self.session.chat_compactor.compact = failing_compact  # type: ignore[method-assign]

        snapshot, error = await self.session.build_handoff_snapshot(
            workspace_path=str(self.temp_dir.name)
        )

        self.assertIsNone(snapshot)
        self.assertTrue(error)

    async def test_handoff_round_trips_through_storage(self) -> None:
        self._seed()
        self._stub_compactor()
        snapshot, _error = await self.session.build_handoff_snapshot(
            workspace_path=str(self.temp_dir.name)
        )
        assert snapshot is not None

        SessionManager().save_session(snapshot)
        loaded = SessionManager().load_session(snapshot.session_id)

        assert loaded is not None
        self.assertEqual(loaded.parent_session_id, self.session.session_id)
        self.assertEqual(len(loaded.messages), 1)

    def test_legacy_snapshot_without_parent_id_still_loads(self) -> None:
        payload = {
            "session_id": "legacy-1",
            "created_at": "2026-01-01T00:00:00",
            "updated_at": "2026-01-01T00:00:00",
            "turn_count": 1,
            "messages": [{"role": "user", "content": "hi"}],
            "total_usage": {},
        }

        restored = SessionSnapshot.from_dict(payload)

        self.assertIsNone(restored.parent_session_id)


class ForkCommandRegistrationTests(unittest.TestCase):
    def test_fork_and_continue_are_registered(self) -> None:
        from ite.commands import build_registry

        registry = build_registry()

        self.assertEqual(getattr(registry.get("/fork"), "name", None), "/fork")
        self.assertEqual(getattr(registry.get("/continue"), "name", None), "/fork")

    def test_fork_does_not_replace_the_empty_new_session_command(self) -> None:
        from ite.commands import build_registry

        registry = build_registry()
        new_command = registry.get("/new")

        self.assertIsNotNone(new_command)
        assert new_command is not None
        self.assertNotEqual(new_command.name, "/fork")


class ForkSessionToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.config = Config(cwd=Path(self.temp_dir.name), api_key="test")
        self.session = Session(config=self.config)
        await self.session.initialize()
        self.addAsyncCleanup(self._close_session)

    async def _close_session(self) -> None:
        try:
            await self.session.client.close()
            await self.session.mcp_manager.shutdown()
        except Exception:
            pass

    def _tool(self):
        from ite.tools.builtin.fork_session import ForkSessionTool

        tool = ForkSessionTool(self.config)
        tool.set_session(self.session)
        return tool

    async def test_tool_refuses_an_empty_session(self) -> None:
        result = await self._tool().execute(
            ToolInvocation(params={}, cwd=Path(self.temp_dir.name))
        )

        self.assertFalse(result.success)
        self.assertIn("nothing to carry over", (result.error or "").lower())
        self.assertIsNone(self.session.pending_fork_session_id)

    async def test_tool_queues_a_switch_instead_of_swapping_mid_turn(self) -> None:
        self.session.context_manager.set_messages(
            [{"role": "user", "content": "carry this over"}]
        )

        async def fake_compact(_context_manager, *, prompt=None):
            return HANDOFF, TokenUsage(total_tokens=10)

        self.session.chat_compactor.compact = fake_compact  # type: ignore[method-assign]

        result = await self._tool().execute(
            ToolInvocation(
                params={"reason": "user asked"}, cwd=Path(self.temp_dir.name)
            )
        )

        self.assertTrue(result.success)
        pending = self.session.pending_fork_session_id
        self.assertIsNotNone(pending)
        # The live session stays the parent until the UI switches safely.
        self.assertNotEqual(pending, self.session.session_id)
        saved = SessionManager().load_session(str(pending))
        assert saved is not None
        self.assertEqual(saved.parent_session_id, self.session.session_id)
        self.assertEqual(len(saved.messages), 1)
