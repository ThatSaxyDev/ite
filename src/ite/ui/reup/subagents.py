"""Reup views for session-owned delegated work."""

from __future__ import annotations

from collections import Counter
from typing import ClassVar

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Static
from textual.widgets.option_list import Option

from ite.agent.subagent_runtime import SubagentRun, SubagentRuntime
from ite.ui.reup.tool_views import render_numbered_unified_diff


def activity(run: SubagentRun) -> str:
    if run.status == "queued":
        return run.queue_reason or "Waiting to start"
    if run.status == "stopping":
        return "Waiting for the worker to stop"
    if run.termination == "handoff_failed":
        return run.error or run.current_activity
    if run.review_evidence_note:
        return run.review_evidence_note
    if run.proposal:
        labels = {"pending": "Patch ready", "approved": "Review approved", "applied": "Applied"}
        return labels.get(run.proposal["status"], run.proposal["status"].capitalize())
    return run.summary or run.current_activity or run.error or ""


def details(run: SubagentRun) -> Text:
    body = Text()

    def section(label: str, content: str) -> None:
        if content:
            if body:
                body.append("\n\n")
            body.append(label + "\n", style="bold")
            body.append(content)

    section("Review evidence" if run.review_evidence_note else "Latest update", activity(run))
    if run.summary and run.summary != activity(run):
        section("Result", run.summary)
    section("Findings", "\n\n".join(run.findings))
    if run.review and run.review["notes"] != run.review_evidence_note:
        section("Review notes", run.review["notes"])
    if run.proposal:
        section("Proposed changes", "\n".join(run.proposal["paths"]))
    section("Assignment", run.goal)
    section("Shared context", run.context)
    section("Recent activity", "\n".join(
        event["message"] for event in run.activity_history[-6:]
        if event["message"] != run.current_activity
    ))
    section("Files inspected", "\n".join(run.inspected_files))
    section("Instructions", "\n".join(
        f"{item['status'].capitalize()} · {item['text']}" for item in run.instructions
    ))
    metadata = [f"Agent  {run.run_id}"]
    if run.group_id:
        metadata.append(f"Group  {run.group_id}")
    if run.repository:
        metadata.append(f"Repository  {run.repository}")
    if run.review_commit:
        metadata.append(f"Commit  {run.review_commit}")
    if run.write_paths:
        metadata.append(f"Write scope  {', '.join(run.write_paths)}")
    if run.proposal:
        metadata.append(f"Proposal  {run.proposal['revision']}")
    section("Run details", "\n".join(metadata))
    return body


def role_label(run: SubagentRun) -> str:
    return {
        "codebase_investigator": "Investigation",
        "code_reviewer": "Code review",
        "implementer": "Implementation",
        "verification_reviewer": "Verification",
    }.get(run.subagent, run.subagent.replace("_", " ").capitalize())


def status_label(run: SubagentRun) -> str:
    if run.termination == "handoff_failed":
        return "Handoff failed"
    if run.status == "completed" and run.review_evidence_note:
        return "Insufficient evidence"
    return {"completed": "Finished", "cancelled": "Stopped", "timeout": "Timed out"}.get(
        run.status, run.status.capitalize()
    )


def status_counts(runs: list[SubagentRun]) -> str:
    counts = Counter(status_label(run).lower() for run in runs)
    order = ("running", "queued", "blocked", "stopping", "insufficient evidence", "handoff failed", "finished", "failed", "timed out", "stopped", "interrupted")
    return " · ".join(f"{counts[status]} {status}" for status in order if counts[status])


class DelegationStatus(Static, can_focus=True):
    """Keep agents reachable when the parent scrolls past the delegation card."""

    BINDINGS: ClassVar[list[BindingType]] = [("enter", "inspect", "Open agents")]
    DEFAULT_CSS = """
    DelegationStatus {
        display: none;
        height: 1;
        margin: 0 5;
        color: $primary;
    }
    DelegationStatus:focus, DelegationStatus:hover { background: $panel; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.runtime: SubagentRuntime | None = None
        self._label = ""

    def sync(self, runtime: SubagentRuntime | None) -> None:
        runs = runtime.list_runs() if runtime is not None else []
        self.runtime = runtime
        self.display = bool(runs)
        active = [run for run in runs if run.status in {"running", "queued", "stopping"}]
        counts = status_counts(active or runs)
        if 0 < self.content_size.width < len("Agents  ·  ") + len(counts):
            counts = counts.replace("insufficient evidence", "incomplete")
        if counts != self._label:
            self._label = counts
            label = Text("Agents", style="bold underline", no_wrap=True, overflow="ellipsis")
            label.append(f"  ·  {counts}", style="not bold not underline")
            self.update(label)

    def action_inspect(self) -> None:
        if self.runtime is not None:
            self.app.push_screen(AgentsScreen(self.runtime))

    def on_click(self) -> None:
        self.action_inspect()


class DelegationGroup(Static, can_focus=True):
    BINDINGS: ClassVar[list[BindingType]] = [("enter", "inspect", "Inspect")]
    COMPONENT_CLASSES: ClassVar[set[str]] = {"agent-active", "agent-failed", "agent-muted"}
    DEFAULT_CSS = """
    DelegationGroup { height: auto; margin: 0 0 1 0; padding: 0 1; background: $surface; }
    DelegationGroup:focus, DelegationGroup:hover { background: $panel; }
    DelegationGroup .agent-active { color: $primary; }
    DelegationGroup .agent-failed { color: $warning; }
    DelegationGroup .agent-muted { color: $foreground-muted; }
    """

    def __init__(self, runtime: SubagentRuntime, group_id: str):
        super().__init__()
        self.runtime = runtime
        self.group_id = group_id
        self._rendered: Text | None = None

    def refresh_group(self) -> None:
        runs = [run for run in self.runtime.list_runs() if run.group_id == self.group_id]
        body = Text(no_wrap=True, overflow="ellipsis")
        body.append("Delegated work", style="bold")
        muted = self.get_component_rich_style("agent-muted")
        if counts := status_counts(runs):
            separator = "\n" if 0 < self.content_size.width < len(body.plain) + 5 + len(counts) else "  ·  "
            body.append(separator + counts, style=muted)
        highlighted = sorted(runs, key=lambda run: run.status not in {"running", "queued", "stopping"})
        for run in highlighted[:3]:
            role, label = role_label(run), status_label(run)
            body.append("\n" + role, style="bold")
            state_style = {
                "running": "agent-active", "stopping": "agent-active",
                "failed": "agent-failed", "timeout": "agent-failed", "blocked": "agent-failed",
            }.get(run.status, "agent-muted")
            if run.review_evidence_note:
                state_style = "agent-failed"
            narrow = 0 < self.content_size.width < len(role) + 5 + len(label)
            body.append(("\n  " if narrow else "  ·  ") + label,
                        style=self.get_component_rich_style(state_style))
            if run.review_evidence_note:
                note = run.review_evidence_note
            elif run.status == "completed" and not run.proposal:
                if run.findings:
                    count = len(run.findings)
                    note = "1 finding" if count == 1 else f"{count} findings"
                elif run.summary:
                    note = "Result ready"
                else:
                    note = ""
            else:
                note = activity(run)
            if note:
                body.append("\n  " + note.splitlines()[0].strip(), style=muted)
        body.append("\nOpen agents" + (f" ({len(runs)})" if len(runs) > 3 else ""), style="underline")
        if body != self._rendered:
            self._rendered = body
            self.update(body)

    def action_inspect(self) -> None:
        self.app.push_screen(AgentsScreen(self.runtime, group_id=self.group_id))

    def on_click(self) -> None:
        self.action_inspect()


class AgentsScreen(ModalScreen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [("escape", "close", "Close")]
    COMPONENT_CLASSES: ClassVar[set[str]] = {"agents-dim", "agents-warning"}

    def __init__(self, runtime: SubagentRuntime, *, group_id: str | None = None,
                 run_id: str | None = None, focus_instruction: bool = False):
        super().__init__()
        self.runtime = runtime
        self.group_id = group_id
        self.selected = run_id
        self.focus_instruction = focus_instruction
        self._rows: dict[str, Text] = {}
        self._detail: Text | None = None
        self._heading: Text | None = None
        self._overview = ""
        self._show_patch = False
        self._patch_revision: str | None = None
        self._patch = Text()

    def compose(self) -> ComposeResult:
        with Vertical(id="agents-dialog", classes="modal"):
            with Horizontal(id="agents-header"):
                yield Static("Subagents", classes="modal-title")
                yield Static(id="agents-overview")
                yield Button("Esc ×", id="agent-close", compact=True, tooltip="Close inspector")
            with Horizontal(id="agents-body"):
                yield OptionList(id="agent-runs", compact=True, markup=False)
                with Vertical(id="agent-inspector"):
                    yield Static(id="agent-heading")
                    with VerticalScroll(id="agent-scroll"):
                        yield Static(id="agent-detail")
            yield Input(placeholder="Steer selected agent · Enter to send", id="agent-instruction")
            yield Static(id="agent-feedback")
            with Horizontal(id="agents-actions"):
                yield Button("View patch", id="agent-patch", compact=True)
                yield Button("Stop agent", id="agent-stop", compact=True)
                yield Button("Stop group", id="agent-stop-group", compact=True)

    def on_mount(self) -> None:
        self.set_class(self.app.size.width < 88, "agents-compact")
        self.set_class(self.app.size.height < 22, "agents-short")
        self._refresh()
        instruction = self.query_one(Input)
        if self.focus_instruction and not instruction.disabled:
            instruction.focus()
        else:
            self.query_one(OptionList if self.selected else "#agent-close").focus()
        self.set_interval(0.35, self._refresh)

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < 88, "agents-compact")
        self.set_class(event.size.height < 22, "agents-short")

    def _refresh(self) -> None:
        options = self.query_one(OptionList)
        all_runs = self.runtime.list_runs()
        runs = [run for run in all_runs
                if self.group_id is None or self.group_id == run.group_id]
        if not any(run.run_id == self.selected for run in runs):
            self.selected = runs[0].run_id if runs else None
        compact = self.has_class("agents-compact")
        roles = Counter(role_label(run) for run in runs)
        muted = self.get_component_rich_style("agents-dim", partial=True)
        warning = self.get_component_rich_style("agents-warning", partial=True)
        current: dict[str, Text] = {}
        for run in runs:
            role = role_label(run)
            title = f"{run.run_id}  {role}" if roles[role] > 1 else role
            marker = "› " if run.run_id == self.selected else "  "
            row = Text(marker + title, no_wrap=True, overflow="ellipsis")
            row.stylize("bold")
            needs_attention = run.review_evidence_note or run.status in {"failed", "timeout", "blocked"}
            row.append(
                ("  ·  " if compact else "\n  ") + status_label(run),
                style=warning if needs_attention else muted,
            )
            current[run.run_id] = row
        for key in self._rows.keys() - current.keys():
            options.remove_option(key)
        for key, row in current.items():
            if key not in self._rows:
                options.add_option(Option(row, id=key))
            elif row != self._rows[key]:
                options.replace_option_prompt(key, row)
        self._rows = current
        if self.selected is not None:
            index = options.get_option_index(self.selected)
            if options.highlighted != index:
                options.highlighted = index
                options.scroll_to_highlight()
        options.display = bool(runs)
        overview = status_counts(runs)
        if overview != self._overview:
            self._overview = overview
            self.query_one("#agents-overview", Static).update(Text(overview))
        run = next((run for run in runs if run.run_id == self.selected), None)
        heading = self.query_one("#agent-heading", Static)
        heading.display = run is not None
        if run:
            label = Text(role_label(run), no_wrap=True, overflow="ellipsis")
            label.stylize("bold")
            needs_attention = run.review_evidence_note or run.status in {"failed", "timeout", "blocked"}
            label.append(f"  ·  {status_label(run)}", style=warning if needs_attention else muted)
            if label != self._heading:
                self._heading = label
                heading.update(label)
        body = details(run) if run else Text("No delegated work in this chat yet.")
        if run and self._show_patch and run.proposal:
            revision = run.proposal["revision"]
            if revision != self._patch_revision:
                try:
                    _, patch = self.runtime.preview_proposal(run.run_id)
                    self._patch = render_numbered_unified_diff(patch.decode(errors="replace"))
                except (OSError, ValueError) as error:
                    self._patch = Text(str(error))
                self._patch_revision = revision
            body = self._patch
        if body != self._detail:
            self._detail = body
            self.query_one("#agent-detail", Static).update(body)
        active = bool(run and run.status in {"queued", "running"})
        instruction = self.query_one(Input)
        instruction.disabled = not active
        instruction.display = active
        self.query_one("#agent-stop", Button).display = active
        group_active = bool(run and any(
            related.group_id == run.group_id and related.status in {"queued", "running"}
            for related in all_runs
        ))
        self.query_one("#agent-stop-group", Button).display = group_active
        patch_button = self.query_one("#agent-patch", Button)
        patch_button.display = bool(run and run.proposal)
        patch_button.label = "Details" if self._show_patch else "View patch"
        self.query_one("#agents-actions").display = any((active, group_active, patch_button.display))

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_index == event.option_list.highlighted and event.option_id != self.selected:
            self.selected = event.option_id
            self._show_patch = False
            self._patch_revision = None
            self._feedback("")
            self._refresh()
            self.query_one("#agent-scroll", VerticalScroll).scroll_home(animate=False)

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
        if event.button.id == "agent-close":
            self.action_close()
            return
        if not self.selected:
            return
        if event.button.id == "agent-patch":
            self._show_patch = not self._show_patch
            self.query_one("#agent-scroll", VerticalScroll).scroll_home(animate=False)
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
        feedback = self.query_one("#agent-feedback", Static)
        feedback.update(Text(message))
        feedback.display = bool(message)

    def action_close(self) -> None:
        self.dismiss()
