# Session carry-over ("continue this in a new session")

Status: implemented (Phases 1-4)
Scope: `ite/` runtime (CLI + TUI + remote), surfaces in `ite_remote/` and `ite-cloud-web/`

## Implementation notes

Carry-over is a **written brief**, not a transcript copy. `build_handoff_snapshot()`
summarises the session with a dedicated instruction (`get_handoff_prompt`) and
stores the result as the single first user message of the new session. Raw
history, tool output, and prior turns are not carried across. The new session
therefore starts clean and its context cost is the brief, not the transcript.

| Piece | Location |
|---|---|
| `parent_session_id` on snapshots | `ite/src/ite/agent/session_manager.py` |
| `Session.build_handoff_snapshot()` | `ite/src/ite/agent/session.py` |
| Handoff instruction | `get_handoff_prompt()` in `ite/src/ite/prompts/system.py` |
| `/fork` + `/continue` | `ite/src/ite/commands/session.py` |
| `fork_session` tool | `ite/src/ite/tools/builtin/fork_session.py` |
| Tool labels/icons | `ite/src/ite/ui/tool_narrative.py` |
| Pending-switch flag | `Session.pending_fork_session_id` |
| Safe-point switch | `_apply_pending_session_fork` (`_turn.py`, `_threads.py`) |
| Prompt contract | `ite/src/ite/prompts/system.py` |
| Remote button | `ite_remote/lib/remote/screens/threads_tab.dart` |
| Web docs | `ite-cloud-web/src/pages/docs/LocalWorkflowSections.tsx` |
| Tests | `ite/tests/test_session_fork.py` |


## 1. Problem

A user types:

> carry over what we are doing now to a new session

Today the runtime cannot do this. There is no fork/continue primitive exposed
to the agent or to the user, so the prompt resolves to improvisation. The
failure is silent: the user believes the next session will contain the work,
and it does not.

## 2. What happens today

1. The text is not a slash command, so it goes to `Agent.run()` as an ordinary
   user message (`ite/src/ite/ui/reup/_turn.py:1184` only dispatches commands
   that start with `/`).
2. The model has no session/thread tool. The registered tool set contains no
   create-session, fork, or carry-over tool (see
   `ite/src/ite/tools/builtin/` and `ite/src/ite/tools/registry.py`).
3. The model falls back to the only session-adjacent affordance it has:
   `memory`. It typically writes a summary to `short_term` or `episodic` and
   tells the user to run `/new`.
4. `/new` (`ite/src/ite/commands/general.py:101`, registered at `:228`) does
   not carry context. In the rich UI it delegates to
   `_start_new_thread` (`ite/src/ite/ui/reup/_threads.py:1083`), which
   auto-saves the old session and constructs a plain empty
   `Session` (`:1105`). In the fallback path
   (`general.py:130-140`) it does the same.
5. `short_term` is session-scoped and is cleared on exit
   (`general.py:38-46` -> `MemoryManager.clear_session_short_term`,
   `ite/src/ite/memory/manager.py:718`), so even the improvised note is not a
   reliable carrier.

Net result: silent data loss of the user's working context, plus a wrong
instruction (`/new`) presented as the answer.

## 3. Root causes

Three separate gaps, each independently sufficient to break the request:

| # | Gap | Evidence |
|---|---|---|
| 1 | No agent-callable session primitive | no session tool in `tools/builtin/` |
| 2 | `/new` is destructive-only, no fork | `_threads.py:1083-1119`, `general.py:101-152` |
| 3 | `short_term` memory does not survive a session switch | `manager.py:718`, `general.py:38-46` |

The persistence machinery to solve this already exists and is unused for this
purpose: `Session.snapshot_kwargs()` (`ite/src/ite/agent/session.py:625`)
serialises the full message list plus plan/goal/learning state, and
`SessionManager.save_session` / `load_session`
(`ite/src/ite/agent/session_manager.py:306`, `:417`) round-trips it.

## 4. Design

Add **fork** as the carry-over primitive. `/new` stays as-is (deliberately
clean slate); fork is a separate, explicit operation.

Semantics:

- **Fork** = new `session_id`, copied transcript and working state, parent
  session left intact on disk. Non-destructive, so it is safe to expose to the
  agent and to a button in the web/remote UI.
- **Carry-over content** = full message history (not a lossy LLM summary),
  because the snapshot format already supports it and a summary would silently
  drop file paths and decisions. If context is near the compaction threshold,
  compact the forked copy's transcript rather than summarising at fork time.
- **Name** = parent title + " (continued)", so both threads are findable.
- **Provenance** = store `parent_session_id` on the snapshot so the UI can show
  lineage later.

### 4.1 Agent-callable tool

`fork_session` tool (name TBD), gated to the interactive surfaces where session
switching is meaningful:

```
fork_session(reason?: string) -> { session_id, title }
```

It must not silently swap the session out from under a running turn. It
creates the new session and records a pending switch; the UI performs the swap
at the same safe point `_start_new_thread` uses (between turns, when
`run_state(...).is_turn_running` is false).

### 4.2 Slash command

`/fork` (alias `/continue`) in `ite/src/ite/commands/`:

- No args: fork current session.
- `--from <session_id>`: fork a saved session without switching to it.
- Delegates to the rich UI's `_start_forked_thread` when available, mirroring
  the `_start_new_thread` delegation pattern at `general.py:102-105`.

### 4.3 Prompt contract

Add a short section to the system prompt
(`ite/src/ite/prompts/system.py`, near the session-memory guidance at `:473`)
telling the model:

> When the user asks to continue work in a new session/thread, call
> `fork_session`. Do not write carry-over state to `short_term` and do not
> tell the user to run `/new` — `/new` starts empty.

This closes the improvisation path at its source.

### 4.4 Surfaces

- **TUI**: thread nav action "Continue in new thread".
- **Remote** (`ite_remote/`): `/fork` already works for free, because remote
  sends slash commands as text over the socket
  (`ite_remote/lib/remote/notifiers/remote_runtime_notifier.dart:674`) and the
  runtime dispatches them through the same registry
  (`_turn.py:1184`). Add a menu entry next to `/new`
  (`ite_remote/lib/remote/screens/threads_tab.dart:50`).
- **Web**: docs row alongside `/new` in
  `ite-cloud-web/src/pages/docs/LocalWorkflowSections.tsx:279,518`.

## 5. Implementation phases

**Phase 1 — plumbing (no UI change)**
1. Add `parent_session_id` to `SessionSnapshot` with a backward-compatible
   default (`session_manager.py`), so old snapshots still load.
2. Add `Session.fork_snapshot()` returning a `SessionSnapshot` with a fresh id,
   copied messages/transcript state/plan/goal/usage, and the parent's
   `workspace_path`.
3. Tests for round-trip, id uniqueness, and old-snapshot compatibility.

**Phase 2 — command**
4. Add `/fork` handler + registration; reuse the existing resume machinery
   (`commands/session.py:279 _resume_session_by_id`) to load the forked
   snapshot instead of duplicating restore logic.
5. Rich-UI `_start_forked_thread` in `_threads.py` modelled on
   `start_new_thread` but seeding the new `Session` from the forked snapshot.
6. Tests: `/fork` preserves N messages and leaves the parent file intact.

**Phase 3 — agent tool + prompt**
7. Implement `fork_session` with pending-switch semantics; wire into
   `_turn.py` safe point.
8. Add the prompt section; add a regression test asserting the model is
   instructed to prefer the tool (prompt snapshot test, consistent with
   existing prompt tests).

**Phase 4 — surfaces**
9. TUI action, remote menu entry, web docs row.

## 6. Testing

- Unit: snapshot fork preserves messages, plan state, goal state, usage, and
  sets `parent_session_id`.
- Unit: parent session file is byte-identical after a fork.
- Integration: `/fork` in the fallback (non-rich) path produces a session whose
  `message_count` equals the parent's.
- Integration: `fork_session` tool called mid-turn does not swap the agent's
  session until the turn ends.
- Regression: `/new` still yields an empty session (must not be accidentally
  changed to fork).
- Regression: the old prompt path ("tell the user to run /new") is gone.

## 7. Risks and open questions

- **Context size.** Forking a near-full context means the child immediately
  compacts. Decide whether to compact at fork time or on first child turn.
- **Remote/web expectations.** If web shows a thread list, fork must appear
  there or users will see an orphan thread. Needs a `sync` pass on the cloud
  side — out of scope for Phase 1-3.
- **Run-in-flight.** The pending-switch design above is the minimum safe
  behaviour; confirm the exact safe point with the TUI owner before Phase 3.
- **Do not overload `/new`.** Keeping `/new` empty is deliberate: users rely on
  it to escape a contaminated context.

## 8. Out of scope

- Cross-workspace forks.
- Forking into a different model.
- Server-side (cloud) session lineage or sharing.
