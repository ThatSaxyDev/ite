from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Static

from ite.agent.agent import Agent
from ite.client.response import StreamEvent, StreamEventType, TextDelta
from ite.config.config import Config, ModelConfig
from ite.ui.reup._streaming import StreamingMixin
from ite.ui.reup.app import ReupApp
from ite.ui.reup.assistant_typing import AssistantTypingBuffer
from ite.ui.reup.markdown_widget import CopyableMarkdown
from ite.ui.reup.widgets.state import TurnTiming


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.001)


class AssistantTypingTests(unittest.IsolatedAsyncioTestCase):
    def test_live_rate_uses_output_tokens_and_reconciles_round_usage(self):
        timing = TurnTiming(started_at=0)
        self.assertEqual(timing.output_rate_label(1), "0 t/s")
        timing.streaming_output_chars = 400
        self.assertEqual(timing.output_rate_label(2), "~50 t/s")
        timing.finish_model_round(80)
        self.assertEqual(timing.output_rate_label(2), "40 t/s")
        timing.streaming_output_chars = 160
        timing.finish_model_round(None)
        timing.streaming_output_chars = 80
        self.assertEqual(timing.output_rate_label(4), "~35 t/s")

    async def test_network_bursts_pause_and_resume_without_losing_text(self):
        shown = []

        async def render(fragment):
            shown.append(fragment)

        buffer = AssistantTypingBuffer(render, interval=0.001)
        buffer.append("Hello")
        assert not shown
        await until(lambda: "".join(shown) == "Hello")
        assert not buffer._task.done()
        await asyncio.sleep(0.01)
        assert "".join(shown) == "Hello"
        buffer.append(" world 👋\n")
        await buffer.finish()
        assert "".join(shown) == "Hello world 👋\n"
        assert all(len(fragment) == 1 for fragment in shown)
        assert buffer._task.done()

    async def test_cancel_stops_queued_output_and_long_replies_catch_up(self):
        shown = []

        async def render(fragment):
            shown.append(fragment)

        buffer = AssistantTypingBuffer(render, interval=0.001)
        buffer.append("x" * 10000)
        await until(lambda: bool(shown))
        assert len(shown[0]) > 1
        await buffer.cancel()
        count = len(shown)
        await asyncio.sleep(0.01)
        assert len(shown) == count
        assert buffer.revealed < len(buffer.received)
        assert buffer._task.done()
        other = AssistantTypingBuffer(render, interval=0.001)
        shown.clear()
        other.append("text\n" * 1000)
        await other.finish()
        assert "".join(shown) == "text\n" * 1000


class TypingTestApp(StreamingMixin, App):
    def __init__(self):
        super().__init__()
        self._streaming_widget = None
        self._streaming_buffer = ""
        self._message_count = 0

    def compose(self) -> ComposeResult:
        yield VerticalScroll(id="conversation")

    def _refresh_empty_state(self):
        pass

    async def _pin_activity_indicator_to_end(self):
        pass


class MountedStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_interrupt_flushes_received_text_and_next_segment_is_independent(self):
        app = TypingTestApp()
        async with app.run_test() as pilot:
            received = "Interrupted response " * 100
            await app.stream_assistant_delta(received)
            first = app._streaming_widget.query_one(CopyableMarkdown)
            await app.finalize_streaming_message(animate=False)
            assert first.source == received
            await app.stream_assistant_delta("Next segment.")
            await app.finalize_streaming_message()
            await pilot.pause()
            assert first.source == received
            assert len(app.query(".assistant")) == 2

    async def test_long_burst_finishes_without_waiting_for_typing_animation(self):
        app = TypingTestApp()
        async with app.run_test() as pilot:
            text = (
                "A reply with **emphasis** and `identifiers`.\n"
                "\n```python\nvalue = 1\nprint(value)\n```\n"
            )
            await app.stream_assistant_delta(text)
            widget = app._streaming_widget.query_one(CopyableMarkdown)
            await until(lambda: widget.source == text)
            next_burst = "\nSecond burst after a pause. " * 400
            await app.stream_assistant_delta(next_burst)
            async with asyncio.timeout(0.75):
                await app.finalize_streaming_message(text + next_burst)
            await pilot.pause()
            assert widget.source == text + next_burst
            assert widget._typing is None
            assert app._streaming_widget is None
            assert len(app.query(".assistant")) == 1

    async def test_final_correction_and_unmount_stop_the_markdown_stream(self):
        app = TypingTestApp()
        async with app.run_test() as pilot:
            await app.stream_assistant_delta("Old answer " * 100)
            widget = app._streaming_widget.query_one(CopyableMarkdown)
            await app.finalize_streaming_message("Corrected answer.")
            await pilot.pause()
            assert widget.source == "Corrected answer."
            assert widget._stream is None
            await app.stream_assistant_delta("Another answer " * 100)
            widget = app._streaming_widget.query_one(CopyableMarkdown)
            await widget.remove()
            await pilot.pause()
            assert widget._stream is None

    async def test_mounted_turn_uses_normal_progress_label_and_shows_final_timing(self):
        with TemporaryDirectory() as directory:
            config = Config(
                cwd=Path(directory),
                cloud_auth_enabled=False,
                model=ModelConfig(name="test-model", source_kind="custom"),
            )
            async with Agent(config) as agent:
                app = ReupApp(config)
                app.agent = agent
                retry = asyncio.Event()
                release = asyncio.Event()
                finish = asyncio.Event()

                async def completion(messages, **kwargs):
                    await retry.wait()
                    yield StreamEvent(StreamEventType.RETRYING)
                    await release.wait()
                    yield StreamEvent(StreamEventType.TEXT_DELTA, text_delta=TextDelta("GPUI client found."))
                    await finish.wait()
                    yield StreamEvent(StreamEventType.MESSAGE_COMPLETE, finish_reason="stop")

                agent.session.client.chat_completion = completion
                with (
                    patch.object(app, "_bootstrap_after_mount", new_callable=AsyncMock),
                    patch.object(app, "auto_save", new_callable=AsyncMock),
                    patch.object(app, "_queue_session_tabs_refresh"),
                    patch.object(app, "_progress_state_label", return_value="thinking"),
                ):
                    async with app.run_test() as pilot:
                        turn = asyncio.create_task(app.run_agent_message("Where is my GPUI client?"))
                        try:
                            await until(
                                lambda: app._run_state().timing is not None
                                and app._run_state().timing.model_rounds > 0
                            )
                            await until(lambda: bool(app.query(".activity-indicator")))
                            await pilot.pause()
                            indicator = app.query_one(".activity-indicator", Static)
                            self.assertIn("Thinking", indicator.render().plain)
                            retry.set()

                            await until(lambda: "Retrying model" in app._top_state_text)
                            await until(lambda: bool(app.query(".activity-indicator")))
                            await pilot.pause()
                            indicator = app.query_one(".activity-indicator", Static)
                            self.assertIn("Retrying Model", indicator.render().plain)
                            self.assertNotIn("Round", indicator.render().plain)
                            release.set()
                            await until(lambda: "~" in indicator.render().plain)
                            live_text = app.query_one(".activity-indicator", Static).render().plain
                            self.assertRegex(live_text, r" · (?:\d+ ms|\d+\.\d s) · ~\d+ t/s$")
                            self.assertNotIn("Round", live_text)
                            self.assertFalse(turn.done())
                        finally:
                            retry.set()
                            release.set()
                            finish.set()
                            await turn
                        footer = app.query_one(".turn-timing", Static).render().plain
                        self.assertRegex(footer, r"^(?:\d+ ms|\d+\.\d s|\d+m \d{2}s)$")

    async def test_older_activity_update_keeps_indicator_used_by_newer_update(self):
        directory = self.enterContext(TemporaryDirectory())
        config = Config(cwd=Path(directory), cloud_auth_enabled=False)
        app = ReupApp(config)
        with patch.object(app, "_bootstrap_after_mount", new_callable=AsyncMock):
            async with app.run_test():
                conversation = app.query_one("#conversation", VerticalScroll)
                mount = conversation.mount
                indicator_mounted = asyncio.Event()
                finish_mount = asyncio.Event()

                async def pause_mount(*widgets):
                    await mount(*widgets)
                    indicator_mounted.set()
                    await finish_mount.wait()

                with patch.object(conversation, "mount", side_effect=pause_mount):
                    old = asyncio.create_task(
                        app._show_activity_indicator("Thinking", app._activity_version)
                    )
                    try:
                        async with asyncio.timeout(3):
                            await indicator_mounted.wait()
                        app._activity_version += 1
                        await app._show_activity_indicator("Cogitating", app._activity_version)
                    finally:
                        finish_mount.set()
                        await old
                indicator = app.query_one(".activity-indicator", Static)
                self.assertIn("Cogitating", indicator.render().plain)
