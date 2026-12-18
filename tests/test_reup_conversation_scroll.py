from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import AsyncMock, patch

from textual import events
from textual.app import App, ComposeResult
from textual.widgets import Button, Static

from ite.config.config import Config
from ite.ui.reup._streaming import StreamingMixin
from ite.ui.reup.app import ReupApp
from ite.ui.reup.markdown_widget import CopyableCodeBlock, CopyableMarkdown
from ite.ui.reup.widgets.conversation import ConversationScroll


class ConversationTestApp(StreamingMixin, App):
    CSS = """
    ConversationScroll { height: 1fr; }
    ConversationScroll > * { height: auto; }
    """

    _pin_activity_indicator_to_end = ReupApp._pin_activity_indicator_to_end

    def __init__(self, activity: bool) -> None:
        super().__init__()
        self._hydrating_from_snapshot = False
        self._streaming_buffer = ""
        self._streaming_widget = None
        self._message_count = 0
        self._activity_widget = Static("Working…") if activity else None

    def compose(self) -> ComposeResult:
        with ConversationScroll(id="conversation"):
            yield Static("\n".join(f"Earlier message {i}" for i in range(60)))
            if self._activity_widget is not None:
                yield self._activity_widget

    def _refresh_empty_state(self) -> None:
        pass


class ConversationScrollTests(unittest.TestCase):
    def test_first_message_stays_at_top_until_content_overflows(self) -> None:
        class EmptyChatApp(ConversationTestApp):
            def compose(self) -> ComposeResult:
                yield ConversationScroll(id="conversation")

        async def check() -> None:
            app = EmptyChatApp(activity=False)
            async with app.run_test(size=(80, 20)) as pilot:
                feed = app.query_one(ConversationScroll)
                await pilot.pause()
                first_message = Static("First message")
                await feed.mount(first_message)
                await pilot.pause()
                self.assertEqual(first_message.region.y, feed.content_region.y)
                self.assertEqual(feed.scroll_offset.y, 0)

                await app.stream_assistant_delta("Short reply.")
                await pilot.pause()
                self.assertEqual(first_message.region.y, feed.content_region.y)
                await pilot.resize_terminal(80, 30)
                await pilot.pause()
                self.assertEqual(first_message.region.y, feed.content_region.y)

                await app.stream_assistant_delta("\n\nLonger reply." * 40)
                await pilot.pause(0.35)
                self.assertGreater(feed.max_scroll_y, 0)
                self.assertEqual(feed.scroll_y, feed.max_scroll_y)

                await feed.remove_children()
                await feed.mount(Static("First message in a new chat"))
                await pilot.pause()
                self.assertEqual(feed.children[0].region.y, feed.content_region.y)

        asyncio.run(check())

    def test_long_feed_preserves_scroll_extent_focus_and_selection(self) -> None:
        class HistoryApp(App):
            CSS = "ConversationScroll > Static { height: auto; }"

            def compose(self) -> ComposeResult:
                with ConversationScroll():
                    yield Button("First", id="first")
                    for i in range(100):
                        yield Static(f"Message {i}")
                    yield Static("Latest reply", id="last")

        async def check() -> None:
            app = HistoryApp()
            app.animation_level = "none"
            async with app.run_test(size=(80, 15)) as pilot:
                feed = app.query_one(ConversationScroll)
                feed.focus()
                feed.scroll_end(animate=False)
                await pilot.pause()
                last = app.query_one("#last", Static)
                self.assertTrue(feed.can_view_entire(last))
                layout = feed.arrange(feed.scrollable_content_region.size)
                self.assertLess(len(layout.placements), len(feed.children))
                self.assertGreater(layout.total_region.height, 100)
                last.text_select_all()
                await pilot.pause()
                self.assertEqual(app.screen.get_selected_text(), "Latest reply")
                app.screen.clear_selection()
                feed.scroll_to(y=40, animate=False)
                await pilot.pause()
                await pilot.resize_terminal(55, 18)
                self.assertEqual(feed.scroll_y, 40)
                first = app.query_one("#first", Button)
                first.focus()
                await pilot.pause()
                self.assertTrue(feed.can_view_entire(first))
                self.assertIs(app.focused, first)
                self.assertEqual(len(feed.children), 102)

        asyncio.run(check())

    def test_stream_batches_bursts_and_flushes_before_finalization(self) -> None:
        async def check() -> None:
            app = ConversationTestApp(activity=False)
            async with app.run_test() as pilot:
                await app.stream_assistant_delta("First")
                await pilot.pause()
                markdown = app.query_one(CopyableMarkdown)
                # Hold the next paint so the test is independent of machine speed.
                markdown._next_append = monotonic() + 10
                for part in (" second", " third", " fourth"):
                    await app.stream_assistant_delta(part)
                self.assertEqual(markdown.source, "First")
                await markdown.finish_stream()
                self.assertEqual(markdown.source, "First second third fourth")
                self.assertIsNone(markdown._flush_timer)

        asyncio.run(check())

    def test_hidden_shell_renders_latest_output_on_spinner_tick(self) -> None:
        async def check(directory: str) -> None:
            app = ReupApp(Config(cwd=Path(directory), cloud_auth_enabled=False))
            with patch.object(app, "_bootstrap_after_mount", new_callable=AsyncMock):
                async with app.run_test(size=(100, 30)) as pilot:
                    app._set_startup_state(False)
                    app.animation_level = "none"
                    feed = app.query_one(ConversationScroll)
                    await feed.mount(Static("Earlier message\n" * 80))
                    await app.add_tool_call_start(
                        name="shell", call_id="demo", arguments={"command": "echo hi"},
                        tool_kind=None,
                    )
                    await pilot.pause()
                    feed.scroll_home(animate=False)
                    await pilot.pause()
                    app._is_turn_running = True
                    card = app._tool_widgets["demo"]
                    self.assertFalse(app.screen.can_view_partial(card))
                    with patch.object(app, "_render_live_shell_progress") as render:
                        for payload in ("first", "first and second"):
                            await app._update_tool_call_progress(
                                name="shell", call_id="demo", output=payload,
                                metadata={"running": True}, exit_code=None,
                            )
                        render.assert_not_called()
                        app._tick_top_indicator()
                        render.assert_called_once()
                        self.assertEqual(render.call_args.args[0].payload, "first and second")
                    app._is_turn_running = False

        with TemporaryDirectory() as directory:
            asyncio.run(check(directory))

    def test_wheel_bursts_apply_sensitivity_once_per_event(self) -> None:
        async def check() -> None:
            app = ConversationTestApp(activity=False)
            async with app.run_test(size=(80, 20)) as pilot:
                await pilot.pause()
                feed = app.query_one(ConversationScroll)
                bottom = feed.max_scroll_y
                for wheel, delta in ((events.MouseScrollUp, -1), (events.MouseScrollDown, 1)):
                    start = feed.scroll_y
                    for _ in range(5):
                        feed.post_message(wheel(feed, 1, 1, 0, delta, 0, False, False, False))
                    await pilot.pause()
                    await pilot.wait_for_scheduled_animations()
                    expected = start + 5 * delta * app.scroll_sensitivity_y
                    self.assertEqual(feed.scroll_y, expected)
                    self.assertEqual(feed.scroll_target_y, expected)
                    self.assertEqual(feed._following, expected == bottom)

        asyncio.run(check())

    def test_streaming_respects_manual_scroll_and_resumes_at_bottom(self) -> None:
        async def check(activity: bool, mouse: bool) -> None:
            app = ConversationTestApp(activity)
            async with app.run_test(size=(80, 20)) as pilot:
                feed = app.query_one(ConversationScroll)
                await pilot.pause()
                self.assertGreater(feed.max_scroll_y, 0)
                self.assertEqual(feed.scroll_y, feed.max_scroll_y)

                await app.stream_assistant_delta("First paragraph.\n\n")
                await pilot.pause(0.35)
                self.assertEqual(feed.scroll_y, feed.max_scroll_y)

                if mouse:
                    feed.post_message(events.MouseScrollUp(
                        feed, 1, 1, 0, -1, 0, False, False, False
                    ))
                else:
                    feed.focus()
                    await pilot.press("pageup")
                await pilot.pause()
                await pilot.wait_for_scheduled_animations()
                position = feed.scroll_y
                self.assertLess(position, feed.max_scroll_y)

                for i in range(3):
                    await app.stream_assistant_delta(f"More content {i}.\n\n" * 5)
                    await pilot.pause()
                    self.assertEqual(feed.scroll_y, position)
                    if activity:
                        self.assertIs(feed.children[-1], app._activity_widget)
                await app.finalize_streaming_message()
                await pilot.pause()
                self.assertEqual(feed.scroll_y, position)

                # Ordinary scrolling back to the bottom restores following.
                feed.scroll_to(y=feed.max_scroll_y, animate=False)
                await pilot.pause()
                await app.stream_assistant_delta("Another response.\n\n" * 10)
                await pilot.pause(0.35)
                self.assertEqual(feed.scroll_y, feed.max_scroll_y)

                # Loading a conversation intentionally resets to its latest message.
                feed.scroll_home(animate=False)
                await pilot.pause()
                feed.scroll_end(animate=False)
                await pilot.pause()
                await app.stream_assistant_delta("After loading.\n\n" * 10)
                await pilot.pause(0.35)
                self.assertEqual(feed.scroll_y, feed.max_scroll_y)

        for activity in (False, True):
            for mouse in (False, True):
                with self.subTest(activity=activity, mouse=mouse):
                    asyncio.run(check(activity, mouse))

    def test_stream_keeps_completed_blocks_and_flushes_corrected_final_text(self) -> None:
        async def check() -> None:
            app = ConversationTestApp(activity=False)
            async with app.run_test() as pilot:
                await app.stream_assistant_delta("Completed paragraph.\n\nNext paragraph")
                await pilot.pause()
                markdown = app.query_one(CopyableMarkdown)
                first_block = markdown.children[0]
                for fragment in (" continues.", "\n\n", "Last paragraph."):
                    await app.stream_assistant_delta(fragment)
                await app.finalize_streaming_message()
                self.assertIs(markdown.children[0], first_block)
                self.assertEqual(
                    markdown.source,
                    "Completed paragraph.\n\nNext paragraph continues.\n\nLast paragraph.",
                )

                await app.stream_assistant_delta("An incorrect response.")
                await app.finalize_streaming_message("The corrected response.")
                last_markdown = app.query(CopyableMarkdown).last()
                self.assertEqual(last_markdown.source, "The corrected response.")

        asyncio.run(check())

    def test_incremental_code_fence_updates_display_and_clipboard(self) -> None:
        async def check() -> None:
            app = ConversationTestApp(activity=False)
            async with app.run_test() as pilot:
                await app.stream_assistant_delta("```python\nprint('first')")
                await pilot.pause()
                block = app.query_one(CopyableCodeBlock)
                await app.stream_assistant_delta("\nprint('second')\n```\n")
                await app.finalize_streaming_message()
                self.assertIs(app.query_one(CopyableCodeBlock), block)
                self.assertEqual(block.code, "print('first')\nprint('second')")
                self.assertIn("second", str(block.query_one("#code-content", Static).render()))
                block.action_copy_code()
                self.assertEqual(app.clipboard, block.code)

        asyncio.run(check())

    def test_follow_moves_in_steps_and_stops_when_user_scrolls_away(self) -> None:
        async def check() -> None:
            app = ConversationTestApp(activity=False)
            async with app.run_test(size=(80, 20)) as pilot:
                await pilot.pause()
                feed = app.query_one(ConversationScroll)
                start = feed.scroll_y
                await feed.mount(Static("New line\n" * 30))
                await pilot.pause(0.06)
                self.assertGreater(feed.scroll_y, start)
                self.assertLess(feed.scroll_y, feed.max_scroll_y)
                feed.scroll_to(y=5, animate=False)
                await feed.mount(Static("More new content\n" * 20))
                await pilot.pause(0.35)
                self.assertEqual(feed.scroll_y, 5)
                feed.scroll_end(animate=False)
                await pilot.pause()
                await feed.mount(Static("Latest content\n" * 10))
                await pilot.pause(0.35)
                self.assertEqual(feed.scroll_y, feed.max_scroll_y)

        asyncio.run(check())

    def test_follow_respects_disabled_animations(self) -> None:
        async def check() -> None:
            app = ConversationTestApp(activity=False)
            app.animation_level = "none"
            async with app.run_test(size=(80, 20)) as pilot:
                feed = app.query_one(ConversationScroll)
                await feed.mount(Static("New content\n" * 30))
                await pilot.pause()
                self.assertEqual(feed.scroll_y, feed.max_scroll_y)

        asyncio.run(check())
