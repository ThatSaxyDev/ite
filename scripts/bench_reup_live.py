"""Exercise the mounted Reup UI with synthetic input, without a model or shell.

Run with .venv/bin/python scripts/bench_reup_live.py --sizes 50 150 500 1000
Use --terminal in an interactive terminal to include Textual's output driver.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from itertools import pairwise
from math import ceil
from pathlib import Path
from resource import RUSAGE_SELF, getrusage
from tempfile import TemporaryDirectory
from time import perf_counter, process_time
from unittest.mock import AsyncMock, patch

from ite.ui.reup.refresh_rate import configure_textual_refresh

# Match the CLI's startup order. Textual caches the screen period on import.
configure_textual_refresh()

from textual import constants, events
from textual.containers import Container
from textual.widgets import TextArea

from ite.config.config import Config
from ite.ui.reup.app import ReupApp
from ite.ui.reup.markdown_widget import CopyableMarkdown
from ite.ui.reup.widgets.conversation import ConversationScroll


async def run(size: int, terminal: bool, repeats: int = 1) -> list[str]:
    results = []
    with TemporaryDirectory() as directory:
        app = ReupApp(Config(cwd=Path(directory), cloud_auth_enabled=False))
        display = app._display
        frames = []
        feed = None

        def record(screen, renderable):
            if not terminal and hasattr(renderable, "render_segments"):
                renderable.render_segments(app.console)
            display(screen, renderable)
            if frames and renderable is not None:
                y = feed.scroll_offset.y
                if y != frames[-1][1]:
                    frames.append((perf_counter(), y))

        async def drive(pilot):
            nonlocal feed
            app._set_startup_state(False)
            feed = app.query_one(ConversationScroll)
            prompt = app.query_one("#prompt", TextArea)
            app._message_count = size
            app._refresh_empty_state()
            await feed.mount(
                *(
                    Container(
                        CopyableMarkdown(
                            f"Message {i} with **emphasis** and `code`.\n\n"
                            + (
                                "```python\nprint('hello')\n```"
                                if i % 10 == 0
                                else "A second paragraph."
                            )
                        ),
                        classes="block assistant",
                    )
                    for i in range(size)
                )
            )
            await app.add_tool_call_start(
                call_id="bench",
                name="shell",
                tool_kind=None,
                arguments={"command": "echo benchmark"},
            )
            await asyncio.sleep(0.6)
            for live in (False, True) * repeats:
                app._is_turn_running = live
                feed.scroll_end(animate=False)
                await asyncio.sleep(0.25)
                start = perf_counter()
                cpu = process_time()
                frames.append((start, feed.scroll_offset.y))
                text = ""
                for i in range(120):
                    await asyncio.sleep(max(0, start + i / 120 - perf_counter()))
                    up = i < 90
                    wheel = events.MouseScrollUp if up else events.MouseScrollDown
                    feed.post_message(
                        wheel(feed, 1, 1, 0, -1 if up else 1, 0, False, False, False)
                    )
                    if live:
                        chunk = f" word{i}" if i % 25 else "\n\nNext"
                        text += chunk
                        await app.stream_assistant_delta(chunk)
                        if i % 4 == 0:
                            await app._update_tool_call_progress(
                                call_id="bench",
                                name="shell",
                                output="line\n" * i,
                                metadata={"running": True},
                                exit_code=None,
                            )
                        if i % 12 == 0:
                            prompt.insert("x")
                await pilot.wait_for_scheduled_animations()
                elapsed = perf_counter() - start
                gaps = sorted(1000 * (b[0] - a[0]) for a, b in pairwise(frames))
                if not gaps:
                    raise RuntimeError(
                        f"No movement, viewport={feed.size} max={feed.max_scroll_y}"
                    )
                rss = getrusage(RUSAGE_SELF).ru_maxrss / (
                    1024**2 if sys.platform == "darwin" else 1024
                )
                results.append(
                    f"size={size} live={live} limit={constants.MAX_FPS} paints/s={sum(t < start + 1 for t, _ in frames[1:])} "
                    f"rows={frames[0][1] - frames[-1][1]} first={1000 * (frames[1][0] - start):.1f}ms "
                    f"p95={gaps[ceil(0.95 * len(gaps)) - 1]:.1f}ms max={max(gaps):.1f}ms "
                    f">50ms={sum(g > 50 for g in gaps)}/{len(gaps)} elapsed={elapsed:.2f}s "
                    f"cpu={(process_time() - cpu) / elapsed:.0%} peak={rss:.0f}MiB"
                )
                frames.clear()
                if live:
                    widget = app._streaming_widget.query_one(CopyableMarkdown)
                    await app.finalize_streaming_message()
                    assert widget.source == text and prompt.text.endswith("x" * 10)
            app._is_turn_running = False
            app.exit()

        with (
            patch.object(app, "_bootstrap_after_mount", new_callable=AsyncMock),
            patch.object(app, "_display", record),
        ):
            await app.run_async(
                headless=not terminal,
                size=None if terminal else (140, 45),
                auto_pilot=drive,
            )
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", nargs="+", type=int, default=[150])
    parser.add_argument("--terminal", action="store_true")
    parser.add_argument(
        "--repeats", type=int, default=1, help="Pairs of idle and live runs per app"
    )
    args = parser.parse_args()
    if args.repeats < 1 or min(args.sizes) < 1:
        parser.error("sizes and repeats must be positive")
    for count in args.sizes:
        for result in asyncio.run(run(count, args.terminal, args.repeats)):
            print(result, flush=True)
