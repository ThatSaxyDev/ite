"""Measure chat scroll paints including ANSI encoding, excluding terminal I/O.

Run with .venv/bin/python scripts/bench_conversation_scroll.py.
The default follows the display. Set TEXTUAL_FPS to compare a fixed rate.
"""

from __future__ import annotations

import asyncio
from itertools import pairwise
from time import perf_counter

from ite.ui.reup.refresh_rate import configure_textual_refresh

# Match the CLI's startup order. Textual caches the screen period on import.
configure_textual_refresh()

from textual import constants, events
from textual.app import App, ComposeResult

from ite.ui.reup.markdown_widget import CopyableMarkdown
from ite.ui.reup.widgets.conversation import ConversationScroll


class ScrollProbe(App[None]):
    feed: ConversationScroll | None = None
    frames: list[tuple[float, int]]

    def compose(self) -> ComposeResult:
        with ConversationScroll():
            for i in range(150):
                yield CopyableMarkdown(
                    f"Message {i} with **bold** and `code`.\n\nSecond paragraph here."
                )

    def _display(self, screen, renderable) -> None:
        # Headless Textual normally skips serialization altogether.
        if hasattr(renderable, "render_segments"):
            renderable.render_segments(self.console)
            if self.feed is not None:
                row = self.feed.scroll_offset.y
                if row != self.frames[-1][1]:
                    self.frames.append((perf_counter(), row))
        super()._display(screen, renderable)


async def main() -> None:
    app = ScrollProbe()
    async with app.run_test(size=(140, 45)) as pilot:
        feed = app.query_one(ConversationScroll)
        for rate in (30, 120):
            feed.scroll_end(animate=False)
            await pilot.pause(0.5)
            start = perf_counter()
            app.frames = [(start, feed.scroll_offset.y)]
            app.feed = feed
            for index in range(rate):
                await asyncio.sleep(max(0, start + index / rate - perf_counter()))
                feed.post_message(
                    events.MouseScrollUp(feed, 1, 1, 0, -1, 0, False, False, False)
                )
            await pilot.wait_for_scheduled_animations()
            app.feed = None
            frames = app.frames
            gaps = [1000 * (b[0] - a[0]) for a, b in pairwise(frames)]
            rows = frames[0][1] - frames[-1][1]
            print(
                f"limit={constants.MAX_FPS} events={rate} rows={rows}/{rate * app.scroll_sensitivity_y:g} "
                f"paints in first second={sum(t < start + 1 for t, _ in frames[1:])} "
                f"max gap={max(gaps, default=0):.1f} ms"
            )


if __name__ == "__main__":
    asyncio.run(main())
