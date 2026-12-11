import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

from rich.cells import cell_len
from textual.app import App
from textual.widgets import DataTable, Static

from ite.config.config import Config
from ite.ui.reup.app import ReupApp
from ite.ui.reup.composer_views import composer_meta_text
from ite.ui.reup.modals import ModelPickerModal, ThinkingLevelModal
from ite.ui.reup.model_labels import compact_model_label


LONG_MODEL = "hf.co/mradermacher/DeepSeek-V4-Pro-Qwen3.5-4B-UNCENSORED-heretic-GGUF:Q8_0"


def test_long_model_picker_stays_readable_and_selects_full_id():
    async def scenario():
        entry_id = f"saved:{LONG_MODEL}"
        modal = ModelPickerModal(LONG_MODEL, [{
            "model_name": LONG_MODEL, "entry_id": entry_id, "provider": "Ollama",
            "context_window": 1_000_000, "capabilities": ["text", "reasoning"],
        }], current_entry_id=entry_id)
        results = []

        class PickerApp(App):
            CSS_PATH = [Path(__file__).resolve().parents[1] / "src/ite/ui/reup" / path for path in ReupApp.CSS_PATH]

            def on_mount(self):
                self.push_screen(modal, callback=results.append)

        async with PickerApp().run_test(size=(120, 36)) as pilot:
            table = modal.query_one("#models", DataTable)
            for width in (120, 60, 94):
                await pilot.resize_terminal(width, 36)
                await pilot.pause()
                assert not table.show_horizontal_scrollbar
                assert table.virtual_size.width <= table.content_size.width
                assert "Context" in [column.label.plain for column in table.ordered_columns]
                assert "DeepSeek" in table.get_row_at(0)[0].plain
                assert "Q8_0" in table.get_row_at(0)[0].plain
                assert LONG_MODEL in str(modal.query_one("#model-picker-selection", Static).content)
            await pilot.press("enter")
            await pilot.pause()
            assert results[0]["model_name"] == LONG_MODEL
            assert results[0]["entry_id"] == entry_id

    asyncio.run(scenario())


def test_composer_preserves_the_model_name_and_variant():
    text, _, model_hitbox, *_ = composer_meta_text(
        cwd=Path.cwd(), model_name=LONG_MODEL, plan_enabled=False, branch_label="main",
        available_width=68, show_context=False, show_usage=False,
    )
    assert cell_len(text.plain) <= 68
    assert "DeepSeek" in text.plain
    assert "Q8_0" in text.plain
    assert "hf.co" not in text.plain
    assert model_hitbox[1] > model_hitbox[0]
    assert cell_len(compact_model_label("org/模型名稱名稱名稱:量化", 10)) <= 10


def test_subq_reasoning_picker_defaults_to_high_and_saves_max(tmp_path):
    async def scenario():
        config = Config(cwd=tmp_path, model={"name": "subq-savant-1.4", "source_kind": "bundled"})
        app = ReupApp(config)
        app._bundled_models_cache = [{"model_name": config.model_name, "label": "SubQ Savant"}]
        with (
            patch.object(app, "_bootstrap_after_mount", AsyncMock()),
            patch.object(app, "_queue_session_tabs_refresh"),
            patch.object(app, "_reset_active_provider_client", AsyncMock()) as reset,
            patch("ite.ui.reup._composer.save_system_config") as save,
        ):
            async with app.run_test(size=(110, 32)) as pilot:
                assert "High ▾" in app._composer_meta_text().plain
                picker = asyncio.create_task(app._open_thinking_level_modal_from_meta())
                await pilot.pause()
                assert isinstance(app.screen, ThinkingLevelModal)
                table = app.screen.query_one(DataTable)
                assert [table.get_row_at(index)[0] for index in range(table.row_count)] == ["Low", "High", "Max"]
                assert table.cursor_row == 1
                await pilot.press("down", "enter")
                await asyncio.wait_for(picker, timeout=2)
                assert save.call_args.kwargs["reasoning_effort"] == "max"
                assert "Max ▾" in app._composer_meta_text().plain
                reset.assert_awaited_once()

    asyncio.run(scenario())


def test_catalog_reasoning_profile_controls_the_terminal_picker(tmp_path):
    async def scenario():
        config = Config(cwd=tmp_path, model={"name": "example-model", "source_kind": "bundled"})
        app = ReupApp(config)
        app._bundled_models_cache = [{
            "model_name": "example-model", "label": "Example",
            "reasoning": {"levels": ["none", "medium", "high"], "defaultLevel": "medium"},
        }]
        with (
            patch.object(app, "_bootstrap_after_mount", AsyncMock()),
            patch.object(app, "_queue_session_tabs_refresh"),
            patch.object(app, "_reset_active_provider_client", AsyncMock()),
            patch("ite.ui.reup._composer.save_system_config") as save,
        ):
            async with app.run_test(size=(110, 32)) as pilot:
                assert "Medium ▾" in app._composer_meta_text().plain
                picker = asyncio.create_task(app._open_thinking_level_modal_from_meta())
                await pilot.pause()
                table = app.screen.query_one(DataTable)
                assert [table.get_row_at(i)[0] for i in range(table.row_count)] == ["Off", "Medium", "High"]
                await pilot.press("down", "enter")
                await asyncio.wait_for(picker, timeout=2)
                assert save.call_args.kwargs["reasoning_effort"] == "high"

    asyncio.run(scenario())
