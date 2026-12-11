import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from textual.content import Content

from ite.agent.agent import Agent
from ite.agent.events import AgentEvent
from ite.config.config import Config, ModelConfig
from ite.ui.reup.app import ReupApp, ReupPromptTextArea


class ReupPromptTextAreaTests(unittest.TestCase):
    def test_inherits_textarea_paste_binding(self) -> None:
        bindings = {
            part.strip()
            for binding in ReupPromptTextArea.BINDINGS
            for part in str(binding.key).split(",")
        }

        self.assertIn("ctrl+v", bindings)


def test_next_prompt_follows_turn_and_wraps_before_tab_acceptance(tmp_path) -> None:
    suggestion = (
        "Add a regression test that opens the model picker with a long model name "
        "and checks that the full label is readable when the terminal window is "
        "narrow enough to wrap the text over several lines."
    )

    async def scenario() -> None:
        config = Config(
            cwd=tmp_path,
            cloud_auth_enabled=False,
            model=ModelConfig(name="test-model", source_kind="custom"),
        )
        async with Agent(config) as agent:
            app = ReupApp(config)
            app.agent = agent
            answer = "The model picker truncates long labels."
            request_started = asyncio.Event()
            release_suggestion = asyncio.Event()

            async def run(*_args, **_kwargs):
                yield AgentEvent.text_complete(answer)
                yield AgentEvent.agent_end(answer)

            async def predict(messages, **kwargs):
                assert "Check the model picker." in messages[1]["content"]
                assert answer in messages[1]["content"]
                assert kwargs["purpose"] == "next prompt suggestion"
                request_started.set()
                await release_suggestion.wait()
                return suggestion

            with (
                patch.object(agent, "run", run),
                patch.object(agent.session.client, "complete_text", side_effect=predict) as complete,
                patch.object(app, "_bootstrap_after_mount", new_callable=AsyncMock),
                patch.object(app, "auto_save", new_callable=AsyncMock),
                patch.object(app, "_queue_session_tabs_refresh"),
                patch.object(app, "_prefetch_cloud_caches"),
            ):
                async with app.run_test(size=(100, 32)) as pilot:
                    prompt = app.query_one("#prompt", ReupPromptTextArea)
                    prompt.focus()
                    await app.run_agent_message("Check the model picker.")
                    await asyncio.wait_for(request_started.wait(), timeout=2)
                    assert not app._is_turn_running
                    assert prompt.text == ""
                    worker = next(worker for worker in app.workers if worker.group == "next-prompt")
                    release_suggestion.set()
                    await worker.wait()
                    await pilot.pause()
                    assert prompt.placeholder == suggestion

                    await pilot.resize_terminal(52, 32)
                    await pilot.pause()
                    assert prompt.placeholder == suggestion
                    lines = Content.from_text(suggestion).wrap(prompt.content_size.width)
                    assert len(lines) > app.MAX_PROMPT_LINES
                    assert prompt.content_size.height >= len(lines)
                    for index, line in enumerate(lines):
                        rendered = "".join(segment.text for segment in prompt.render_line(index))
                        assert line.plain.rstrip() in rendered
                    assert prompt.text == ""

                    with patch.object(app, "handle_prompt_palette_key", return_value=True):
                        await pilot.press("tab")
                        assert prompt.text == ""
                        assert prompt.placeholder == suggestion

                    await pilot.press("tab")
                    assert prompt.text == suggestion
                    assert prompt.placeholder == ""
                    assert app.focused is prompt
                    assert not app._is_turn_running

                    prompt.clear()
                    await pilot.pause()
                    request_started.clear()
                    release_suggestion.clear()
                    app._queue_next_prompt_suggestion(agent.session, "Check the model picker.", answer)
                    await asyncio.wait_for(request_started.wait(), timeout=2)
                    worker = next(worker for worker in app.workers if worker.group == "next-prompt")
                    await pilot.press("x", "backspace")
                    assert worker.is_cancelled
                    assert prompt.text == prompt.placeholder == ""

                    complete.side_effect = RuntimeError("provider unavailable")
                    app._queue_next_prompt_suggestion(agent.session, "Check the model picker.", answer)
                    worker = next(worker for worker in app.workers if worker.group == "next-prompt")
                    await worker.wait()
                    assert prompt.text == prompt.placeholder == ""

    asyncio.run(scenario())

