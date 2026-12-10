"""Reup views for session-owned delegated work."""

from __future__ import annotations

from collections import Counter
from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import Container, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, Static

from ite.agent.subagent_runtime import SubagentRun, SubagentRuntime
from ite.ui.reup.tool_views import render_numbered_unified_diff


def activity(run: SubagentRun) -> str:
    if run.status == "queued":
        return run.queue_reason or "Waiting to start"
    if run.status == "stopping":
        return "Waiting for the worker to stop"
    if run.proposal:
        labels = {"pending": "Patch ready", "approved": "Review approved", "applied": "Applied"}
        return labels.get(run.proposal["status"], run.proposal["status"].capitalize())
    return run.summary or run.current_activity or run.error or ""


def details(run: SubagentRun) -> Text:
    sections = [f"{run.goal}\n{run.run_id} · {run.subagent} · {run.status}"]
    if run.group_id:
        sections.append("Group: " + run.group_id)
    if run.repository:
        sections.append(f"Repository: {run.repository}")
    if run.write_paths:
        sections.append(f"Scope: {', '.join(run.write_paths)}")
    if run.context:
        sections.append(f"Shared context\n{run.context}")
    if summary := activity(run):
        sections.append(summary)
    sections.extend(run.findings)
    if run.review:
        sections.append(run.review["notes"])
    if run.proposal:
        sections.append("Proposal " + run.proposal["revision"][:12] + "\n"
                        + "\n".join(run.proposal["paths"]))
    if run.inspected_files:
        sections.append("Evidence\n" + "\n".join(run.inspected_files))
    if run.instructions:
        sections.append("Instructions\n" + "\n".join(
            f"{item['status'].capitalize()} · {item['text']}" for item in run.instructions
        ))
    return Text("\n\n".join(sections))


class DelegationGroup(Static, can_focus=True):
    BINDINGS: ClassVar[list[BindingType]] = [("enter", "inspect", "Inspect")]
    DEFAULT_CSS = """
    DelegationGroup { height: auto; margin: 0 0 1 0; padding: 0 1; background: $surface; }
    DelegationGroup:focus { background: $panel; }
    """

    def __init__(self, runtime: SubagentRuntime, group_id: str):
        super().__init__()
        self.runtime = runtime
        self.group_id = group_id
        self._rendered = ""

    def refresh_group(self) -> None:
        runs = [run for run in self.runtime.list_runs() if run.group_id == self.group_id]
        counts = Counter(run.status for run in runs)
        header = "Delegated work  " + " · ".join(f"{count} {status}" for status, count in counts.items())
        rows = [f"{run.run_id}  {run.status.capitalize()}  {run.goal[:60]}"
                + (f"\n  {activity(run).splitlines()[0][:100]}" if activity(run) else "")
                for run in runs[:3]]
        control = "Enter  Inspect" + (f" all {len(runs)}" if len(runs) > 3 else "")
        rendered = "\n".join([header, *rows, control])
        if rendered != self._rendered:
            self._rendered = rendered
            self.update(Text(rendered))

    def action_inspect(self) -> None:
        self.app.push_screen(AgentsScreen(self.runtime, group_id=self.group_id))

    def on_click(self) -> None:
        self.action_inspect()


class AgentsScreen(ModalScreen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [("escape", "close", "Close")]
    DEFAULT_CSS = """
    AgentsScreen { align: center middle; }
    AgentsScreen > Container { width: 92%; max-width: 96; height: 90%; background: $surface; padding: 0 1; }
    AgentsScreen DataTable { height: 2fr; min-height: 4; }
    AgentsScreen VerticalScroll { height: 3fr; min-height: 3; }
    AgentsScreen Input { height: 3; }
    AgentsScreen Button { height: 3; width: 100%; }
    """

    def __init__(self, runtime: SubagentRuntime, *, group_id: str | None = None,
                 run_id: str | None = None, focus_instruction: bool = False):
        super().__init__()
        self.runtime = runtime
        self.group_id = group_id
        self.selected = run_id
        self.focus_instruction = focus_instruction
        self._rows: dict[str, tuple[str, str, str]] = {}
        self._detail = ""
        self._show_patch = False

    def compose(self) -> ComposeResult:
        with Container():
            yield Static("Delegated work")
            yield DataTable(id="agent-runs", cursor_type="row")
            with VerticalScroll():
                yield Static(id="agent-detail")
            yield Input(placeholder="Send an instruction and press Enter", id="agent-instruction")
            yield Button("View patch", id="agent-patch")
            yield Button("Stop agent", id="agent-stop")
            yield Button("Stop group", id="agent-stop-group")
            yield Static(id="agent-feedback")

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        for key, label in (("id", "Agent"), ("status", "State"), ("goal", "Assignment")):
            table.add_column(label, key=key)
        self._refresh()
        instruction = self.query_one(Input)
        if self.focus_instruction and not instruction.disabled:
            instruction.focus()
        else:
            table.focus()
        self.set_interval(0.35, self._refresh)

    def _refresh(self) -> None:
        table = self.query_one(DataTable)
        runs = [run for run in self.runtime.list_runs()
                if self.group_id is None or self.group_id == run.group_id]
        current = {run.run_id: (run.run_id, run.status.capitalize(), run.goal[:65]) for run in runs}
        for key in self._rows.keys() - current.keys():
            table.remove_row(key)
        for key, cells in current.items():
            if key not in self._rows:
                table.add_row(*map(Text, cells), key=key)
            elif cells != self._rows[key]:
                for column, value in zip(("id", "status", "goal"), cells, strict=True):
                    table.update_cell(key, column, Text(value))
        self._rows = current
        if self.selected not in current:
            self.selected = next(iter(current), None)
        run = self.runtime.get_run(self.selected) if self.selected else None
        body = details(run) if run else Text("No delegated work in this chat.")
        if run and self._show_patch and run.proposal:
            try:
                _, patch = self.runtime.preview_proposal(run.run_id)
                body = render_numbered_unified_diff(patch.decode(errors="replace"))
            except (OSError, ValueError) as error:
                body = Text(str(error))
        if body.plain != self._detail:
            self._detail = body.plain
            self.query_one("#agent-detail", Static).update(body)
        active = bool(run and run.status in {"queued", "running"})
        self.query_one(Input).disabled = not active
        self.query_one("#agent-stop", Button).disabled = not active
        self.query_one("#agent-stop-group", Button).disabled = not bool(run and any(
            related.group_id == run.group_id and related.status in {"queued", "running"}
            for related in self.runtime.list_runs()
        ))
        self.query_one("#agent-patch", Button).disabled = not bool(run and run.proposal)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.selected = str(event.row_key.value)
        self._show_patch = False
        self._refresh()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self.selected:
            try:
                self.runtime.steer(self.selected, event.value)
                event.input.value = ""
                self._feedback("Instruction queued.")
            except ValueError as error:
                self._feedback(str(error))
        self._refresh()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if not self.selected:
            return
        if event.button.id == "agent-patch":
            self._show_patch = not self._show_patch
        else:
            selected = self.runtime.get_run(self.selected)
            ids = [self.selected]
            if event.button.id == "agent-stop-group" and selected:
                ids = [run.run_id for run in self.runtime.list_runs() if run.group_id == selected.group_id]
            result = await self.runtime.cancel(run_ids=ids)
            self._feedback("Stopped " + ", ".join(result["cancelled_run_ids"])
                           if result["cancelled_run_ids"] else "Stop requested.")
        self._refresh()

    def _feedback(self, message: str) -> None:
        self.query_one("#agent-feedback", Static).update(Text(message))

    def action_close(self) -> None:
        self.dismiss()
