# Shell Card Rendering Overhaul — Implementation Plan

Status: final plan. Direction agreed; no code written yet.
Scope: how `shell` / `shell_start` / `shell_poll` / `shell_send` / `shell_stop` results are represented in the Reup chat feed.

Grounding: `DESIGN.md` §10 (Tool Cards), §12 (Syntax, Code, and Dense Data), §14 (Scrollbars / terminal economics).

## Problem

The shell card is a raw terminal dump in a chat bubble. From three live screenshots:

- Long single-line JSON/tabular output is clipped at the card edge and lost.
- JSON, tracebacks and tabular output are not parsed or styled.
- `exited • exit 0` is shown above a Python traceback (pipeline exit code masks the failure).
- stdout and stderr are visually identical.
- Full outputs dump inline with no truncation or expand affordance.
- `No output` / running states take a full card; the header icon carries no status.
- The command line wraps badly and `in .` is always shown.

## Where shell rendering lives today

| Layer | File | Functions |
|---|---|---|
| Tool execution / payload | `src/ite/tools/builtin/shell.py` | main shell run (PTY merge, `--- STDERR ---` markers, exit handling, metadata), `ShellStartTool`, `ShellPollTool`, `ShellSendTool`, `ShellStopTool` |
| Result model | `src/ite/tools/base.py` | `ToolResult` (`exit_code`, `metadata`, `truncated`) |
| Pure renderers | `src/ite/ui/reup/tool_views.py` | `split_shell_payload` (:1473), `collapse_terminal_rewrites` (:1484), `render_terminal_payload` (:1578), `render_terminal_snapshot_payload` (:1594), `shell_session_state` (:1619), `shell_session_status_label` (:1633), `shell_spinner_frame` (:1646), `render_shell_command_line` (:1651), `render_shell_running_card` (:1674), `render_shell_result_payload` (:1695), `truncate_for_tool` (:352), `render_text_payload` (:1065) |
| Card widget | `src/ite/ui/reup/widgets/tool_cards.py` | `ShellToolCard` (:17), `CompactToolCard` (:46, has the disclosure model to reuse) |
| Feed orchestration | `src/ite/ui/reup/_streaming.py` | `_shell_card_icon_and_style` (:1605), `_tool_completion_icon_and_style` (:1625), `_build_shell_session_card_content` (:1749), `_render_shell_session_card` (:1837), `_update_tool_call_progress` (:1860), tool-start branch (:2326-2393), completion branch (:2524-2547), `shell_poll`/`shell_stop` branch (:2882-2914) |
| Running-card refresh | `src/ite/ui/reup/_threads.py` | running shell call refresh (:990-1025) |
| Styling | `src/ite/ui/reup/styles/conversation.tcss` | `.block.shell-card` (:844), `.block.tool.running.shell-card` (:854), `.shell-card-header` (:858), `.shell-card-scroll` (:864), `.shell-card-body` (:921) |
| Tests | `tests/test_reup_command_palette.py` | `test_shell_payload_split_strips_stderr_markers` (:3404), `test_collapse_terminal_rewrites_*` (:3412-3447), `test_render_shell_result_payload_uses_compact_terminal_body` (:3449), `test_shell_session_state_uses_backend_status_when_present` (:3472) |

Key root cause: `render_terminal_payload` returns a single plain `Text` for the whole payload. `.shell-card-scroll` is `overflow-y: auto` only, so long lines clip horizontally. There is no content-type detection anywhere on the shell path.

## Design decisions (the judgment calls)

These are the points where a naive version of the plan would be wrong. Each is a constraint on the implementation below.

- **D1 — Exit code is annotation, not truth.** The shell runs through `/bin/bash -c`, so `process.returncode` is the *pipeline's last command*. We cannot recover a masked failure; we can only annotate honestly: `exit 0` + stderr present gets a warning badge, and when the command contains `|` we say the exit reflects the last command. Never render `exit 0` as green-clean above a traceback.
- **D2 — Content detection only where it earns its keep.** `DESIGN.md:326`: "Plain text output should look like terminal output, not like a syntax-highlight slab unless syntax is truly needed." JSON is pretty-printed only if it parses; a traceback is styled only if it is a real traceback; a table gets *at most one* horizontal scroll region. Everything else stays plain folded text.
- **D3 — Disclosure is shared, not copied.** `CompactToolCard` already owns expand/collapse. `ShellToolCard` gets the same behaviour through an extracted mixin, not a duplicate implementation.
- **D4 — Live path stays cheap; the smart path runs at completion.** `_update_tool_call_progress` re-renders on every chunk and heartbeat. JSON probing/table detection over a 64 KB payload on every progress tick is not acceptable. Live rendering uses folded plain text + spinner; full detection runs once when the call completes (and is memoized if ever needed live).
- **D5 — ANSI wins.** If `collapse_terminal_rewrites` output still contains escape codes, keep the existing `Text.from_ansi` path and skip all detection. ANSI output is already self-describing.

## Point-by-point plan

Each point lists the files/functions to change and an acceptance check.

### 1. Wrap or scroll, never clip

Changes:
- `src/ite/ui/reup/styles/conversation.tcss` `.shell-card-scroll` (:864): keep `overflow-y: auto`, add `overflow-x: hidden`; `.shell-card-body` (:921) gets `width: 1fr; min-width: 0`.
- `src/ite/ui/reup/tool_views.py` `render_terminal_payload` (:1578) and `render_terminal_snapshot_payload` (:1594): plain text returns `Text(..., no_wrap=False, overflow="fold")`. The tabular path (point 2) keeps `no_wrap=True` and gets the only horizontal scroll region.
- `src/ite/ui/reup/widgets/tool_cards.py` `ShellToolCard.compose` (:27): keep the vertical scroll; no horizontal scrollbar on the default path.

Acceptance: a 300-char single-line payload renders its tail text in a 120-col console test (not clipped); plain output wraps.

### 2. Content-aware rendering

New pure helpers in `src/ite/ui/reup/tool_views.py`, dispatched from one entry point:
- `detect_shell_content_kind(text) -> str` returning `ansi | json | traceback | table | text`.
- `render_shell_json(text) -> Any`: `json.loads` probe, then `Syntax` via the existing `render_text_payload` (:1065) with the active theme; string values over ~120 chars collapsed to `"…(n chars)"`.
- `render_shell_traceback(text) -> Any`: real traceback only (`Traceback (most recent call last)` plus a final exception line); exception line in the error palette, frames dimmed.
- `render_shell_table(text) -> Any`: only when most non-empty lines contain runs of 2+ spaces; `no_wrap=True` inside the horizontal scroll region.
- `render_terminal_payload` becomes the dispatcher: ANSI check first (D5), then kind detection, plain fold as fallback.
- `src/ite/ui/reup/_streaming.py` `_build_shell_session_card_content` (:1749): stop calling `render_terminal_snapshot_payload` directly at ~1820; route through `render_shell_result_payload` so live and completed cards share one renderer. Live ticks get `detect=False` (D4); completion gets full detection.

Acceptance: JSON pretty-prints; traceback exception line is error-styled; table columns preserved; ANSI unchanged; plain text unchanged.

### 3. Honest status

Changes:
- `src/ite/tools/builtin/shell.py` main run (:972-1005): put `exit_code` into final metadata; remove the inline `Exit code: {n}` suffix from the output text (:980) since the card shows it structurally. Keep `success=exit_code == 0`.
- `src/ite/ui/reup/_streaming.py` `_build_shell_session_card_content` (:1810): exit badge rendered from the real exit code with semantic style (0 = muted/ok, non-zero = error). If `has_stderr` and exit == 0: warning badge plus `last command in pipeline` hint when the command contains `|` (D1). Never `exited • exit 0` in the "clean" style above a traceback.
- `_shell_card_icon_and_style` (:1605): `success` → ✓ green; `failed` → ✗ red; running → spinner; keep `idle` / `stopped` as distinct session states (do not collapse into the generic tool icon set, which has no session semantics). Align success/failed/running with `_tool_completion_icon_and_style` (:1625) only for those three states.

Acceptance: unit tests for (exit 0, no stderr), (exit 0, stderr), (exit 1), (running), (idle), (stopped).

### 4. stdout / stderr separation

Changes:
- `src/ite/tools/builtin/shell.py`: PTY path already tracks `has_stderr` / `stderr_bytes`; verify they reach final metadata (:993-1004) and keep the `--- STDERR ---` marker contract (:821).
- `src/ite/ui/reup/tool_views.py` `render_shell_result_payload` (:1695): replace the bare `stderr` label (:1746) with a styled section header (warning, top margin) and render stderr with the error tone.
- `src/ite/ui/reup/_streaming.py` `_build_shell_session_card_content` (:1823): currently tones the whole payload by `success`; split first (`split_shell_payload`) and tone each section independently.

Acceptance: mixed payload renders stdout in normal tone and stderr in warning tone with a header; existing `test_shell_payload_split_strips_stderr_markers` stays green.

### 5. Collapse long output by default

Changes:
- `src/ite/ui/reup/widgets/tool_cards.py`: extract the disclosure behaviour from `CompactToolCard` (:46-207) into a small mixin (`DisclosureCard`: compact/full blocks, `truncated`, `expanded`, `action_toggle_expanded`, click meta controls); `CompactToolCard` and `ShellToolCard` both use it (D3).
- `src/ite/ui/reup/tool_views.py` `render_shell_result_payload` (:1695): add `max_lines`; when exceeded return preview plus `Text("… +N lines · [expand]", style=meta)`.
- `src/ite/ui/reup/_streaming.py` `_build_shell_session_card_content` (:1820): replace `max_chars=64000` with the counted truncation path so byte count and truncated flag are known; completion branch (:2524) passes compact and full views.

Acceptance: long payload shows preview + affordance; toggling shows full; existing compact-terminal test still passes.

### 6. Clean command block

Changes:
- `src/ite/ui/reup/tool_views.py` `render_shell_command_line` (:1651): replace the 2-col `Table.grid` command cell with a wrapped `Text` that has a hanging indent (continuation lines align under the command, not under `$`); omit the `in {cwd}` row when the resolved path equals the current working directory.
- `src/ite/ui/reup/_streaming.py` `_build_shell_session_card_content` (:1774): pass `arguments.get("cwd")` as `shell_cwd` too (currently only `md.get("cwd")`); skip the command block when it was already shown in the start card.
- `display_path` stays the single path formatter.

Acceptance: wrapped command keeps hanging indent; `in .` disappears when cwd matches.

### 7. Metadata row per card

Changes:
- `src/ite/ui/reup/tool_views.py`: new `render_shell_meta_row(metadata, exit_code, duration_ms) -> Text` producing `exit 0 · 1.2s · 4.3 KB · 2.1 KB stderr · truncated` (only present fields).
- `src/ite/tools/builtin/shell.py`: add `duration_ms` to final metadata (:993).
- `src/ite/ui/reup/_streaming.py` `_build_shell_session_card_content` (:1792-1818) and `render_shell_result_payload` summary: replace ad-hoc summary with `render_shell_meta_row`.
- `_update_tool_completion` already has `truncated` and `exit_code` (:2449-2459); pass them through.

Acceptance: meta row shows exit, duration, sizes, stderr size, truncated flag; absent fields omitted.

### 8. Compact trivial states + status icon

Changes:
- `src/ite/ui/reup/widgets/tool_cards.py` `ShellToolCard`: `compact` mode renders the header line only (no scroll body) for `No output` and completed single-line results.
- `src/ite/ui/reup/_streaming.py` `_build_shell_session_card_content`: running state gets spinner (`shell_spinner_frame` :1646) plus elapsed seconds; `No output` gets one muted line, no full body.
- `src/ite/ui/reup/styles/conversation.tcss` `.block.tool.running.shell-card { min-height: 12 }` (:854): keep a *bounded* live region instead of removing it wholesale. Set `min-height: 4; max-height: 18` so streaming does not jump between 1-row and 12-row layouts.
- Icons: per point 3, unify only success/failed/running. `src/ite/ui/tool_narrative.py` `shell*` icons (:47-51) stay the neutral fallback.

Acceptance: no-output card is one row; running card is stable between heartbeats; icon differs per state.

## Shared plumbing (do first)

1. `src/ite/tools/builtin/shell.py`: final metadata gains `duration_ms`, `exit_code`; remove the inline `Exit code:` suffix from the output text.
2. `src/ite/ui/reup/tool_views.py`: `ShellPayloadView` dataclass (`stdout`, `stderr`, `kind`, `truncated`, `total_lines`, `stderr_bytes`) produced by one `parse_shell_payload(payload, metadata)` used by every renderer.
3. `src/ite/ui/reup/_streaming.py` `_build_shell_session_card_content` becomes the single entry point; `render_shell_result_payload` is only called from inside it.

## Performance guard (D4)

- `_update_tool_call_progress` (:1860) and `_threads.py` refresh (:990) call the builder with `detect=False`: folded plain text, spinner, meta row, no JSON/table probing.
- Full detection runs in `_update_tool_completion` (:2524) once, on the final payload.
- `collapse_terminal_rewrites` is already O(n) over the payload; do not add regex passes over the full payload per tick.

## Test plan

- `tests/test_reup_command_palette.py`: keep the four existing shell tests; add per-point tests (wrap, JSON, traceback, table, stderr tone, exit styling incl. exit-0-with-stderr, truncation/expand, meta row, compact no-output, ANSI precedence).
- Same style as existing tests: `Console(file=StringIO(), width=120)`.

## Risks

- PTY output is interleaved, so `split_shell_payload` can only split on markers; treat it as best-effort and never reorder content.
- Pipeline exit codes are unrecoverable; the UI promise is annotation only (D1).
- Horizontal scrollbars are terminal-cell thick (`DESIGN.md` §14); exactly one is allowed and only for tables.
- `max-height: 18` on `.shell-card-scroll` plus expansion: expansion grows the card content, the viewport stays bounded.
- Disclosure mixin touches `CompactToolCard`, which is used by every non-shell tool card; keep its existing tests green.

## Out of scope

- `src/ite/ui/reup/legacy/*` snapshots (not touched).
- Non-shell tool cards beyond the disclosure mixin extraction.
