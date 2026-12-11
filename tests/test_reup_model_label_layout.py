import asyncio
from pathlib import Path

from rich.cells import cell_len
from textual.app import App
from textual.widgets import DataTable, Static

from ite.ui.reup.app import ReupApp
from ite.ui.reup.composer_views import composer_meta_text
from ite.ui.reup.modals import ModelPickerModal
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
