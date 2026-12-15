from __future__ import annotations

import re
from typing import Any

from rich.console import Group
from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import Static


class ShellToolCard(Vertical):
    can_focus = True
    BINDINGS = [
        Binding("enter", "toggle_expanded", "Expand output", show=False),
        Binding("space", "toggle_expanded", "Expand output", show=False),
    ]

    def __init__(
        self,
        *,
        classes: str | None = None,
    ) -> None:
        super().__init__(classes=classes)
        self._header = Static(classes="shell-card-header")
        self._command = Static(classes="shell-card-command")
        self._meta = Static(classes="shell-card-meta")
        self._body = Static(classes="shell-card-body")
        self.expanded = False
        self._compact_body: Any = None
        self._full_body: Any = None
        self.truncated = False

    def compose(self) -> ComposeResult:
        yield self._header
        yield self._command
        yield self._meta
        with VerticalScroll(classes="shell-card-scroll"):
            yield self._body

    def set_shell_content(self, *, header: Any, body: Any) -> None:
        self._header.update(header)
        self._body.update(body)
        if self.is_mounted:
            self.call_after_refresh(self._scroll_terminal_end)

    def set_shell_sections(
        self,
        *,
        header: Any,
        command: Any,
        meta: Any,
        body: Any,
    ) -> None:
        self._header.update(header)
        self._command.update(command)
        self._meta.update(meta)
        self._body.update(body)
        if self.is_mounted:
            self.call_after_refresh(self._scroll_terminal_end)

    def set_shell_expandable_content(
        self,
        *,
        header: Any,
        compact_body: Any,
        full_body: Any,
        truncated: bool = True,
    ) -> None:
        self._header.update(header)
        self._compact_body = compact_body
        self._full_body = full_body
        self.truncated = truncated
        self._body.update(full_body if self.expanded else compact_body)
        if self.is_mounted:
            self.call_after_refresh(self._scroll_terminal_end)

    def action_toggle_expanded(self) -> None:
        if not self.truncated or self._full_body is None:
            return
        self.expanded = not self.expanded
        self._body.update(self._full_body if self.expanded else self._compact_body)
        if self.is_mounted:
            self.call_after_refresh(self._scroll_terminal_end)

    def _scroll_terminal_end(self) -> None:
        try:
            viewport = self.query_one(".shell-card-scroll", VerticalScroll)
        except NoMatches:
            return
        viewport.scroll_end(animate=False)


class CompactToolCard(Static):
    can_focus = True
    BINDINGS = [
        Binding("enter", "toggle_expanded", "Toggle details", show=False),
        Binding("space", "toggle_expanded", "Toggle details", show=False),
        Binding("m", "toggle_full", "More / less", show=False),
    ]

    def __init__(
        self,
        *,
        classes: str | None = None,
    ) -> None:
        super().__init__(classes=classes)
        self.expanded = False
        self.has_completed_content = False
        self._header: Text | None = None
        self._compact_blocks: list[Any] = []
        self._full_blocks: list[Any] = []
        self.stack_key = ""
        self._stack_child_mode = False
        self.dedupe_key = ""
        self.tool_name = ""
        self.path_key = ""
        self.title_text = ""
        self.truncated = False
        self.overflow_blocks: list[Any] = []
        self.show_full = False
        self.more_style = ""
        self.less_style = ""

    def set_tool_content(
        self,
        *,
        header: Text,
        compact_blocks: list[Any],
        full_blocks: list[Any],
        expanded: bool,
        truncated: bool = False,
        overflow_blocks: list[Any] | None = None,
        show_full: bool = False,
        more_style: str = "",
        less_style: str = "",
    ) -> None:
        self._header = header
        self._compact_blocks = list(compact_blocks)
        self._full_blocks = list(full_blocks)
        self.overflow_blocks = list(overflow_blocks or [])
        self.truncated = bool(truncated)
        self.more_style = more_style
        self.less_style = less_style
        self.expanded = expanded
        self.show_full = show_full
        self.has_completed_content = True
        self._refresh_content()

    def set_stack_child_mode(self, enabled: bool) -> None:
        if self._stack_child_mode == enabled:
            return
        self._stack_child_mode = enabled
        if self.has_completed_content:
            self._refresh_content()

    def refresh_header(self, header: Text, *, expanded: bool | None = None) -> None:
        self._header = header
        if expanded is not None:
            self.expanded = expanded
        self._refresh_content()

    def action_toggle_expanded(self) -> None:
        if not self.has_completed_content:
            return
        self.expanded = not self.expanded
        self.show_full = False
        self._refresh_content()

    def action_toggle_full(self) -> None:
        if not (self.expanded and self.truncated):
            return
        self.show_full = not self.show_full
        self._refresh_content()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "toggle_full":
            return self.expanded and self.truncated
        return super().check_action(action, parameters)

    def on_click(self, event: events.Click) -> None:
        control = event.style.meta.get("tool_card_control")
        if control == "header":
            event.stop()
            self.action_toggle_expanded()
        elif control == "overflow":
            event.stop()
            self.action_toggle_full()

    def _refresh_content(self) -> None:
        header = self._disclosure_header()
        header.stylize(Style(meta={"tool_card_control": "header"}))
        renderables: list[Any] = [header]
        if self.truncated and self.expanded:
            label = "[less]" if self.show_full else "[more]"
            style = self.less_style if self.show_full else self.more_style
            toggle = Text(label, style=style or "bold")
            toggle.stylize(Style(meta={"tool_card_control": "overflow"}))
            renderables.append(toggle)
        renderables.extend(self._visible_blocks())
        self.update(Group(*renderables))

    def _disclosure_header(self) -> Text:
        header = Text()
        header.append("▾ " if self.expanded else "▸ ", style="bold")
        if self._stack_child_mode:
            header.append_text(self.stack_child_header())
            return header
        if self._header is not None:
            header.append_text(self._header.copy())
        return header

    def stack_title(self) -> Text:
        return self._header.copy() if self._header is not None else Text("Tool calls")

    def plural_stack_title(self) -> Text:
        title = self.stack_title()
        plain = title.plain
        pluralized = pluralize_tool_title(plain)
        if pluralized == plain:
            return title
        return _replace_text_plain(title, pluralized)

    def stack_child_header(self) -> Text:
        for block in self._compact_blocks:
            if isinstance(block, Text):
                plain = block.plain.strip()
                if plain:
                    return _strip_repeated_child_prefix(block.copy())
            if isinstance(block, str) and block.strip():
                return Text(block.strip())
        return self.stack_title()

    def _visible_blocks(self) -> list[Any]:
        if not self._stack_child_mode:
            if not self.expanded:
                return self._compact_blocks
            if self.truncated and self.show_full and self.overflow_blocks:
                return self.overflow_blocks
            return self._full_blocks
        if not self.expanded:
            return []
        blocks = (
            list(self.overflow_blocks)
            if self.truncated and self.show_full and self.overflow_blocks
            else list(self._full_blocks)
        )
        child_header = self.stack_child_header().plain.strip()
        if (
            blocks
            and isinstance(blocks[0], Text)
            and blocks[0].plain.strip() == child_header
        ):
            return blocks[1:]
        return blocks


def pluralize_tool_title(title: str) -> str:
    text = str(title or "").strip()
    match = re.search(r"[A-Za-z]", text)
    prefix = text[: match.start()] if match else ""
    label = text[match.start() :] if match else text
    custom = {
        "Checked folder": "Checked folders",
        "Saved file": "Saved files",
        "Updated file": "Updated files",
        "Applied patch": "Applied patches",
        "Matched files": "Matched file groups",
        "Fetched page": "Fetched pages",
        "Fetched webpage": "Fetched webpages",
        "PDF loaded": "PDFs loaded",
        "Image loaded": "Images loaded",
        "Commit created": "Commits created",
        "Tool completed": "Tools completed",
    }
    if label in custom:
        return f"{prefix}{custom[label]}"
    if label.endswith(" ready"):
        return text
    words = label.split()
    if len(words) >= 2 and (
        words[0].endswith(("ed", "ing")) or words[-1].endswith("ed")
    ):
        return text
    if not label or label.endswith("s"):
        return text
    if len(words) >= 2:
        last = words[-1]
        if last.endswith("y") and len(last) > 1 and last[-2].lower() not in "aeiou":
            words[-1] = last[:-1] + "ies"
        elif last.endswith(("s", "x", "z", "ch", "sh")):
            words[-1] = last + "es"
        else:
            words[-1] = last + "s"
        return f"{prefix}{' '.join(words)}"
    return f"{prefix}{label}s"


def _replace_text_plain(source: Text, plain: str) -> Text:
    replacement = Text()
    replacement.append(plain, style=source.style)
    return replacement


def _strip_repeated_child_prefix(source: Text) -> Text:
    plain = source.plain.strip()
    for prefix in ("Checked ", "Completed reading ", "Finished searching "):
        if plain.startswith(prefix):
            return _replace_text_plain(source, plain)
    return source


class ToolCardStack(Vertical):
    can_focus = True
    BINDINGS = [
        Binding("enter", "toggle_expanded", "Toggle stack", show=False),
        Binding("space", "toggle_expanded", "Toggle stack", show=False),
    ]

    def __init__(
        self,
        *,
        stack_key: str,
        title: Text,
        classes: str | None = None,
    ) -> None:
        super().__init__(classes=classes)
        self.stack_key = stack_key
        self.expanded = False
        self._title = title
        self._header = Static(classes="tool-stack-header")
        self._body = Vertical(classes="tool-stack-body")

    def compose(self) -> ComposeResult:
        yield self._header
        yield self._body

    async def add_card(self, card: CompactToolCard) -> None:
        card.set_stack_child_mode(True)
        if card.parent is not self._body:
            try:
                await card.remove()
            except Exception:
                pass
            await self._body.mount(card)
        self._refresh_content()

    def action_toggle_expanded(self) -> None:
        self.expanded = not self.expanded
        self._refresh_content()

    def on_click(self, event: events.Click) -> None:
        if event.widget is self._header:
            event.stop()
            self.action_toggle_expanded()

    def _refresh_content(self) -> None:
        count = len(self._body.children)
        header = Text()
        header.append("▾ " if self.expanded else "▸ ", style="bold")
        header.append_text(self._title.copy())
        header.append(f"  ({count})", style="dim")
        self._header.update(header)
        self._body.display = self.expanded

    def refresh_title(self, title: Text) -> None:
        self._title = title
        self._refresh_content()

    def has_child_with_dedupe_key(self, dedupe_key: str) -> bool:
        if not dedupe_key:
            return False
        return any(
            isinstance(child, CompactToolCard)
            and getattr(child, "dedupe_key", "") == dedupe_key
            for child in self._body.children
        )
