# Subagents as session work

The limits and workflow below define Subagents v2. The delivery order records the single-writer integration milestone before parallel writing.

## Product direction

The main agent owns delegation in the conversation. It breaks the user's task into assignments, chooses suitable profiles, and asks the session service to create and start workers. The service validates the scope and starts each worker when capacity is available. The user sees who owns the work and can inspect, steer, or stop it while the main agent continues. Each worker owns one assignment. The main agent owns synthesis and integration.

A profile supplies reusable role instructions and capability defaults. The runtime creates a worker instance for each attempt using that profile and the brief from the parent. Built-in profiles cover the normal workflow. The main agent can also select configured custom profiles.

For example, a user asks iTE to trace a flaky test, have another agent inspect its CI history, and then recommend a fix. iTE opens one compact group in the feed. It shows two assignments, their state, and the current activity of each. The user presses Enter on the CI assignment, sees the scope and recent evidence, and sends “focus on retry behavior.” When both finish, iTE synthesizes the evidence and links back to each assignment. The group remains available when the user returns to the chat.

## Full workspace CRUD

Subagents v2 must support creating, reading, updating, and deleting workspace files as part of a delegated implementation. The release requires an **Implementer** with scoped CRUD, a **Reviewer** with scoped read access, and a parent-owned path from the reviewed proposal to the user's checkout. The read-only milestone is groundwork for this release.

| Operation | Assignment and integration behavior |
| --- | --- |
| Create | Add files within the granted paths. Include new files and their modes in the proposal. Treat an existing destination in the user's checkout as a collision. |
| Read | Inspect assigned source and dependencies within read scope. Reviewers can inspect the exact proposed tree and its diff. |
| Update | Edit files in scope. Renames require permission to remove the old path and create the new one. Preview both paths and any content changes. |
| Delete | Remove files within the delete scope of the isolated worktree. Surface each removal and its prior content in change review. Evaluate the parent session's permissions again before removing anything from the user's checkout. |

Users can inspect, steer, and stop assignments. Ask the main agent in the conversation to retry interrupted work or delegate a follow-up. Stopping execution preserves saved work. Discarding a proposal and removing its worktree are separate actions. Archived records retain their review and integration history.

## Baseline before v2

| Area | Current behavior | Product consequence |
| --- | --- | --- |
| Execution | Profiles register as individual blocking tools. The background runtime calls the same tool's executor and reinterprets its result. `/init` invokes the runtime directly. | The same work follows different lifecycle and rendering paths depending on who started it. [Worker executor](../../src/ite/tools/subagent.py), [runtime](../../src/ite/agent/subagent_runtime.py), [init](../../src/ite/commands/init.py) |
| User controls | `/subagent` lists, creates, and deletes profiles. Reup has distinct cards for blocking calls and waits. Remote renders tool-call payloads. | A person can configure a profile, but must rely on the main model to manage a live run. [Commands](../../src/ite/commands/subagent.py), [Reup](../../src/ite/ui/reup/_streaming.py), [remote host](../../src/ite/remote/host.py) |
| Assignment | A launch carries a profile name and goal text. Unknown names can resolve to the investigator. Active runs deduplicate on profile and normalized goal. A batch can start runs before rejecting a later request. | Scope, intent, and retry identity are implicit. The parent has to inspect responses to tell what started. [Tools](../../src/ite/tools/builtin/subagent_runtime_tools.py), [runtime](../../src/ite/agent/subagent_runtime.py) |
| Recovery | Session snapshots retain up to 50 terminal records. The live status trail is a short list of recent messages. Child event consumption extracts selected progress and output. | Reopening a chat can recover a result summary. It cannot reconstruct an interrupted assignment, a full evidence trail, or a user instruction sent to that worker. [Runtime](../../src/ite/agent/subagent_runtime.py), [worker executor](../../src/ite/tools/subagent.py) |
| Policy and cost | The worker copies configuration and applies its tool list. The background spawn tools use coarse mutation metadata. Batch size and per-profile attempts are bounded independently. | There is no single delegation contract for current parent scope, approval routing, and aggregate resource limits. [Worker configuration](../../src/ite/tools/subagent.py), [spawn tools](../../src/ite/tools/builtin/subagent_runtime_tools.py) |

## The model

- **Profile** is a reusable configuration with an ID, purpose, provenance, instructions, capabilities, and budget defaults. Keep the built-in, user, and workspace TOML sources. Show where the effective profile came from, what it can do, and any validation errors. Bind a resolved profile revision to each launch.
- **Assignment** is one durable unit of delegated work. Store its ID, owner, group, initiating turn, objective, expected result, explicit context references, granted capabilities, and budget. Give a user instruction or retry request its own recorded identity.
- **Attempt** is an execution of an assignment. Keep status, timestamps, model and usage, and outcome per attempt. An interrupted attempt can be retried under the same assignment, preserving the evidence and reason for the retry.
- **Result** is a typed handoff with a summary, evidence, remaining questions, and links to artifacts or proposed changes. Distinguish tool-observed evidence from the worker's claims. Keep verbose output in the detail view and give the parent a bounded summary with stable references.
- **Change proposal** is an immutable revision produced by an Implementer. Record the assignment, attempt, repository, base commit, captured baseline changes, exact before and after entries, and verification evidence. Bind reviews and approvals to the effective diff. Track proposal state independently so a completed attempt can have a proposal awaiting review, in conflict, applied, or discarded.

Use one session-owned service to validate assignments, own state transitions, publish revisioned events, and persist records. The main agent submits assignments through its delegation tools. Keep an internal adapter for system-owned workflows such as `/init`. The TUI and remote controls inspect, steer, and stop assignments through the same service and consume the same snapshots and events. A successful spawn acknowledges acceptance. A completed attempt produces a separate event, even while the parent is generating or the conversation is idle.

Treat cancellation as a request until the worker has quiesced. Persist enough state to surface an interrupted attempt after restart and permit an explicitly started retry. Use request IDs to make reconnect and command retries idempotent. Return a structured error for each rejected batch item alongside IDs for accepted items. Make completion events replayable and deduplicate them by ID when the parent takes delivery. Record whether the parent used the result.

## Context sharing and handoff

### What a worker receives

The parent supplies a brief and selects relevant context. The session service resolves and validates these inputs at dispatch, then stores a revisioned record with the assignment. Reup detail shows the brief, governing instruction sources, and shared references. The same contract applies whether the main agent delegated on its own or the user requested delegation in the conversation.

| Context | Sharing rule |
| --- | --- |
| Instructions and authority | Load the applicable trusted iTE and repository instructions for the assigned paths, the resolved profile revision, and relevant user requirements and corrections. Carry the current permissions and mode as runtime grants. Authorization comes from the owning session and is checked at dispatch, during execution, and at integration. |
| Objective and decisions | Include the overall task in a short summary, the worker's objective and acceptance criteria, related plan items, and the decisions it must honor. Include the latest user correction affecting the assignment. Mark parent assumptions and unresolved questions explicitly. |
| Workspace and evidence | Include the repository, destination checkout, worker read and write scope, and exact baseline where applicable. Share files, diff revisions, artifacts, selected messages, or earlier agent results by scoped reference with source and version. Copy a short excerpt only when it helps the worker start. Resolve references through the worker's read grant. |
| Budget and tools | Provide the permitted tools and relevant limits, including model context, usage, and deadline. Obtain any provider credentials through the existing runtime plumbing and keep credentials out of the brief and model context. |

Budget context against the worker's model window. Include mandatory instructions, explicit user constraints, the objective, and acceptance criteria first. Fit supporting context by relevance, using source references when excerpts consume too much space. Hold launch with a specific reason if mandatory context will not fit or required evidence is unavailable. Optional missing evidence appears as a gap in the brief. A retry can reuse valid references and known findings, with a fresh revision when inputs, scope, or the baseline change.

### What stays isolated

Each attempt has its own transcript, model context, compaction, tool results, and scratch work. Full parent history, unrelated tool output, private memory, other chats, sibling transcripts, and live composer text stay in their owning contexts. Relevant parts can be shared deliberately where the grant permits. Pass assets and attachments as scoped references. Share a user's correction through a recorded instruction if it arrives after dispatch. Changes to authority are enforced by the runtime independently of that instruction stream.

Workers read the agreed workspace view. Implementers make changes in their assigned worktrees. Reviewers read immutable proposals. Siblings receive one another's findings through explicit parent routing or a declared dependency. Store active assignment IDs, context revisions, and pending handoffs in session state so parent compaction and reconnect preserve continuity. [Context compaction lifecycle](context-compaction.md)

### What comes back

1. **Publish progress.** The group receives small activity updates and blockers while work is live. The parent can inspect a referenced event or ask for a targeted excerpt. Routine tool output stays available in attempt detail.
2. **Return a structured result.** The runtime associates the result with the assignment, attempt, context revision, and outcome. The worker returns a short answer to the brief, findings with source references and observed file versions where applicable, verification evidence, and open questions or blockers. Tool-observed facts, worker conclusions, and partial results are labeled separately. Evidence and output contribute information. The parent retains authority over subsequent instructions and actions.
3. **Attach changes as a proposal.** Capture actual worktree changes against the recorded baseline. Attach the immutable proposal revision, touched paths and operations, and observed check results. The Reviewer receives that exact revision. Attach findings to the same revision and link changes back through iTE's change review and integration flow. A partial patch from a stopped or failed attempt stays inspectable with its incomplete status.
4. **Deliver the handoff at the next parent step.** Place a compact result and stable references in the parent's pending handoffs. When the parent reaches a safe continuation or joins, it receives the result and can request evidence, delegate a follow-up, or synthesize a response. Use stable result IDs to deduplicate replay and record which results informed the final answer or patch. While the parent is idle, the group still exposes the finished result to the user. The user can refer to it in a later message to the main agent.

For example, the parent asks an investigator to find why login retries twice. The worker receives the relevant test and scheduler paths, the last user correction, and a read-only brief. It returns the two call sites with file and line references plus an unanswered question about CI. The parent gives an Implementer those two references and the agreed scope. The Implementer returns a patch revision, which a Reviewer receives along with the acceptance criteria and actual test results. The parent joins those handoffs before deciding what to apply.

## User experience in Reup

### Inspect, steer, and stop with /agents

`/agents` opens the current chat's assignment view. It shows live and queued work first, with completed work available in the same view. The empty state reads **No delegated work in this chat.** To request a worker, ask the main agent in the composer, for example “Have a separate agent review this patch.” Each assignment has a stable short ID, available in details and command completion. Complete eligible assignment or group IDs for controls, showing title and state beside each match. For an unknown or ambiguous target, keep the draft and offer matching choices.

| Command | Reup behavior |
| --- | --- |
| `/agents inspect agent_012` | Open the assignment detail view. The live group opens the same view with Enter on a selected row. Preserve the current composer draft and return focus to the source row or composer on close. |
| `/agents steer agent_012 Focus on the second retry and cite the scheduler` | Send a follow-up to that assignment. Without message text, open its **Send instruction** field. Show when the instruction is queued, delivered, or undeliverable. |
| `/agents stop agent_012` | Stop the named assignment. The detail view has the same **Stop agent** action. |
| `/agents stop --group group_005` | Stop that group's running and queued work. The group's action identifies its title and affected count. Completed results stay available. |

These controls dispatch directly to the session while the parent turn is streaming, idle, or waiting for a result. The main agent groups related assignments from an ordinary request, including later review work. Keep `/subagent` profile management available during migration.

Default new sessions to **Automatic** for eligible read-only delegation. The main agent can start independent investigations or reviews with concrete deliverables and a plausible speed or context benefit. Write-capable launches require the scoped grant and permissions described below. **Explicit** requires the user to ask the main agent to delegate. **Off** disables new delegation and keeps inspect, steer, and stop available for existing assignments.

### Steering and cancellation

- **Queued assignments.** Save a follow-up with the brief and deliver it when the agent starts. Show scope changes as a pending scope request that goes through permission and queue checks.
- **Running assignments.** Append follow-ups in order at the next safe point before the next model step or undispatched tool invocation. Show **Instruction queued** while the current operation finishes, and **Delivered** when the worker has accepted the instruction into its context. Preserve the instruction on reconnect and deduplicate retries by ID.
- **Finished or interrupted assignments.** Keep prior instructions and results in detail. To request a follow-up or retry, refer to the assignment in a message to the main agent. The main agent chooses whether to start another attempt and shows any planned reuse of context or worktree.
- **Stopping queued work.** Remove it from the scheduler and mark the row **Stopped** before worker or worktree provisioning starts.
- **Stopping running work.** Show **Stopping** after the request is accepted and **Stopped** after teardown. If the worker is still finishing an operation, say what is holding it up when known. Preserve captured findings and proposed changes. Stopping a single assignment or group leaves the parent turn and work in other groups available. Scope release and proposal discard follow the separate controls defined in the scheduling and integration sections.

### The live group in the conversation

Each group appears once, at the delegation point in the feed. The header contains a short task title and state counts. A row shows a task title, a readable state, and the latest useful activity, queue reason, or result. Keep state and action feedback visible without color. Use Reup's active theme, quiet surfaces, compact spacing, and restrained color. [Reup design guide](../../DESIGN.md)

```text
Diagnose login retries                         1 running · 1 queued · 1 done

› Check CI retry history          Running     Comparing retry logs
  Review the retry patch          Queued      Waiting for the patch
  Trace retry scheduling          Done        Found two retry entry points

  Enter  Inspect                               Stop group
```

At narrow widths, put the activity or blocker below the title and state. Keep the state and focused action legible while wrapping or truncating long titles. Show up to three rows at first, prioritizing work that needs a decision or is still active, with **Show all** for larger groups. Keep revealed rows in stable order and preserve selection as state changes. The user can collapse the group to its title and counts, then reopen it for results. Keep focus, expansion, and the feed's scroll position anchored during updates.

Render actionable states in plain language, such as **Queued · Waiting for a slot**, **Queued · Overlaps with Update login handler**, **Needs approval**, **Stopping**, and **Interrupted**. Completed Implementer rows can also show the proposal state, such as **Patch ready**, **In review**, or **Applied**. Provide the blocking assignment or approval as a selectable item. Group counters come from assignment state, so completion updates the existing card even while the main agent is streaming or idle.

### Assignment detail and keyboard flow

Use a side panel at wider sizes and a focused overlay on narrow terminals. At the top show the objective, profile, state, and repository or context scope. Follow with current activity, evidence or result, then expandable attempt history and usage. Show worktree, proposal revision, and **View changes** for implementation assignments. Open patches in iTE's existing change review. Surface failures and pending approvals beside the relevant action. Keep raw tool logs behind an explicit expansion.

Tab moves between the composer, visible groups, and panel actions. Up and Down move within a focused group or assignment list. Enter opens the selected item or activates its focused action. Escape closes the detail or cancels an unsent action and restores focus. The default action on an assignment row is **Inspect**. Single-agent and group stop remain named, separate actions. Preserve keyboard access at narrow sizes and make status understandable in themes with reduced color.

## Permissions and coordination

Default investigations and reviews to read-only. An implementation brief names the repository, read roots, writable paths, allowed operations, expected deliverable, and verification budget. Grant create, update, and delete separately so an Implementer can edit a directory, add tests, and remove only the obsolete files named in the brief. Scope changes go through the same permission and approval checks as launch.

The effective grant is the intersection of current session policy, profile capabilities, and the assignment's explicit scope. Evaluate launch, each child tool invocation, and integration independently. Enforce resolved path boundaries, including both sides of renames and symlink targets. Workspace profiles can narrow authority. Preserve plan, learning mode, and restricted-mode rules across model tools, direct commands, and remote controls. Route any prompt required by the existing permissions policy to the owning session with the assignment, operation, target, and paths visible. A Reviewer provides a technical verdict. Authorization stays with the owning session. [Unified permissions](permissions.md)

A worktree isolates the checkout and shares Git metadata with the repository. Shell and integrations can run with the user's operating-system permissions today. Start delegated writes with scoped file tools and reserve Git administration and integration for the parent. Automatic delegated execution that can write files requires an executor that enforces filesystem and process boundaries, including for verification commands and hooks. Until that executor is available, the parent can run checks through the existing approval path and attach observed results. [Unified permissions](permissions.md)

Default to a configurable session budget of 2 million subagent tokens and enforce per-attempt deadlines. Charge provider-reported usage, including retries, to the assignment. At the session limit, block further dispatch and let active assignments finish. Release waits for blocked assignments and report the budget alongside their status. Report deadline expiry, cancellation, and provider failures separately.

## Concurrency and scheduling

| Limit per session | Default | Configurable range |
| --- | --- | --- |
| Active subagent attempts | **4** | **1–16**, with a hard maximum of 16 |
| Active write-capable attempts, once parallel writing ships | **2** | **1–8**, with a hard maximum of 8 |

Read-only investigators, Reviewers, and Implementers share the total limit. With two or more slots, cap effective writer concurrency at one below the total to leave room for inspection or review. A one-slot session runs implementation and review in sequence. The first Full CRUD milestone allows one active Implementer. The parallel implementation milestone enables the default of two. The parent turn is outside the subagent count, and provider capacity and session budgets may lower effective concurrency. Four slots support two disjoint Implementers, a Reviewer, and an investigator. Sixteen is the initial ceiling to test for cost, provider pressure, and coordination overhead.

The existing limit of eight requests per spawn batch stays a submission limit. Accepted assignments can queue, and separate calls share the same session limits. The scheduler counts an attempt from worker startup through teardown. A cancellation or timeout keeps its capacity reserved until execution has stopped. A queued assignment or a quiescent proposal awaiting review, revision, or approval holds no worker slot. A live worker waiting on a tool approval still uses one. Provider backoff can pause new dispatch without losing queued work or retrying it under a new identity.

### Queueing overlapping writes

1. **Declare and normalize scope.** Before dispatch, resolve the destination checkout and the repository-relative files or directory trees an Implementer can write. Compare complete path components using the target filesystem's path rules. File-versus-directory prefixes overlap when one can affect the other. Claims cover both ends of a rename and the subtree of a directory deletion. An unspecified narrower scope requires a repository-wide claim on that checkout. Read-only reviews use immutable snapshots and need no write claim.
2. **Reserve before starting.** One scheduler admission decision acquires a worker slot and reserves all write scopes for the assignment. Across sessions managed by the same host, compare claims for the same destination checkout. Acquire all scopes together for cross-repository work so an assignment can never wait while holding part of its claim. Keep checkout preflight in force for external writers and other hosts.
3. **Run the oldest eligible assignment.** A blocked write stays in queue behind the earlier conflicting assignment. Later writes to those same paths keep their order. Disjoint work can use free slots while an overlap is blocked. Give a ready Reviewer precedence when its review can unblock a waiting write, then give the next available slot to the oldest eligible assignment. Show the blocking assignment and paths, or the capacity or approval the run is waiting on.
4. **Hold the claim through handoff.** Free the worker slot when the Implementer stops, and retain its write claim while the proposal awaits review, revision, apply, or conflict resolution. Release the claim after integration, explicit discard, or a deliberate decision to release it and park the proposal. A parked proposal needs fresh preflight and review if its effective diff changes. Restore pending claims with their assignments after restart. Show interrupted claims and provide a way to resolve them. A stop request alone never releases an active claim.
5. **Start successors on a fresh baseline.** After a claim is released, recheck permissions, scope, dependencies, and destination before provisioning the next worktree. A successor that explicitly depends on its predecessor waits until that proposal is applied or the dependency is revised by the parent. A successor blocked only by path overlap can proceed after release on the current target. Scope expansion must pass the same queue rules. If an expansion is blocked, the Implementer can continue within its existing grant or yield and requeue for the full scope, avoiding circular waits.

For example, an Implementer changes files under `src/auth/`. A second Implementer requesting `src/auth/login.py` queues behind it. A third request covering `docs/` can use the other writer slot, and the Reviewer can inspect the first proposal as soon as it is available. After the first proposal is applied, the queued login assignment starts from the updated checkout.

## Implementer and Reviewer flow

1. **Assign.** The parent delegates to an Implementer with an objective, acceptance criteria, repository, path scope, and CRUD grant. The run card shows the owner, scope, and baseline. Schedule overlapping write assignments in order by default. Independent assignments can run in parallel once the parallel implementation milestone ships.
2. **Implement.** The worker changes its isolated checkout, requests additional scope when needed, and reports checks or blockers. At handoff, iTE captures the full diff against the recorded baseline, rejects out-of-scope changes, and freezes the proposal. Attach observed check results and label any worker-reported claims separately.
3. **Review.** A separate Reviewer receives the brief, exact patch, base and proposed trees, and available verification evidence. They check acceptance criteria, regressions, unintended removals, and missing verification. Findings cite paths and lines and identify what must be resolved before integration. Use a separate scratch checkout or the parent verification path for checks that produce files.
4. **Revise.** Send findings back to the Implementer or let the parent prepare a new revision. Preserve earlier revisions and reviews. When the proposed content or effective merge diff changes, require review of the new revision and reevaluate any required approval.
5. **Integrate.** Show the proposal, deletions, check results, and Reviewer findings in iTE's change review. The parent applies through the session's permissions after preflight succeeds and any required approvals are granted.

## Worktree isolation and baseline

- **One managed checkout per write assignment.** Resolve the real Git repository from the assignment's paths and link the worktree to that repository. For cross-repository work, the main agent groups a separate scoped assignment, worktree, baseline, and proposal for each repository. Run Git against each repository's own path. Shared-tree writes are outside the initial release.
- **Pin the base.** Default to the committed tree. When the task depends on local work, explicitly capture the in-scope staged and unstaged content needed by the assignment, including user-selected untracked files. Record the commit and exact captured versions. Diff the deliverable against that captured baseline so the user's existing work stays out of the proposal. Keep the user's checkout and index intact during setup.
- **Preserve recovery.** Persist the repository identity and worktree location with the assignment. After interruption, show what survived and let the user inspect it, ask the main agent to retry, or discard it through the proposal workflow. Preserve unsubmitted or unapplied work until it is captured in a recoverable proposal or the user discards it. Clean up only worktrees managed by the assignment service.

## Merge and recovery

1. **Preflight.** Resolve the destination repository and checkout, enforce the touched-path grants, and compare current target versions with the captured baseline. Show creates, edits, renames, deletions, and mode changes. Bind any approval to the repository, destination, and exact effective diff.
2. **Prepare away from the user's checkout.** When affected paths match the baseline, prepare the reviewed patch as submitted. For a diverged text edit, use the captured base, current target, and proposed content for a three-way merge. Surface create collisions, delete-versus-edit, concurrent renames, and incompatible binary or mode changes as conflicts. If preparation changes the effective diff, send it back through review before integration.
3. **Apply per repository.** Serialize integration through iTE per checkout and recheck target versions immediately before writing. Preserve existing unrelated changes and staged state. Journal preimages and apply progress so interruptions are recoverable. Restore partial writes only when the affected files still match iTE's applied versions. If an external edit intervenes, preserve it and surface the conflict. Report outcomes per repository if only part of a cross-repository assignment applies.
4. **Verify and record.** Record the applied revision, review, approval where required, and observed post-apply checks. Failed verification leaves a visible result with the patch and a safe revert or fix path. Applying updates the working tree. Committing or publishing is a separate user-authorized action.

## Delivery order

| Slice | What ships | How to verify |
| --- | --- | --- |
| 1. Visible work | Session-owned records and events, bounded context briefs and structured result handoffs, one Reup group with detail and stop, concurrency limits and a visible queue, and compatibility adapters for current tools and `/init`. | Give the parent a long chat with a late correction and unrelated tool output. Confirm the worker receives the correction and scoped evidence, then compact or reopen the chat and verify the result is delivered once. Submit more than four assignments across separate calls and verify dispatch limits and teardown. Exercise a configured limit of one and the sixteen-worker ceiling. |
| 2. User control | Assignment inspection, follow-up delivery, targeted and group stop, reconnect, profile provenance, session policy and budgets, and a remote view backed by the same contract. The main agent handles retries and new assignments. | Ask the main agent to delegate in the composer. While it streams, use only the keyboard to inspect, steer, and stop one agent while a sibling continues. Stop a group with queued and running work, then reopen the chat and inspect the saved results. Reconnect during instruction delivery and verify each event appears once. Check an 80×24 terminal, a wide terminal, light and dark themes, and plan and learning mode grants. |
| 3. Full CRUD and integration | One scoped Implementer and one read-only Reviewer, managed worktrees, immutable proposals, integration through change review, and interrupted apply recovery. This is the Subagents v2 release milestone. | In one assignment, read a source file, add a test, edit the implementation, rename a fixture, and remove an obsolete file. Review the exact patch and apply it while preserving existing staged, unstaged, and untracked work. Exercise out-of-scope writes, a denied delete, create collisions, delete-versus-edit, changed review content, cancellation, and an interrupted apply. |
| 4. Parallel implementation | Two active writers by default, checkout-wide coordination across sessions, group status, and path-aware scheduling for dependent and overlapping assignments. | Fill the writer slots, queue an overlapping write, and start an eligible Reviewer. Confirm disjoint work bypasses blocked writes and the queued writer starts from the integrated baseline. Exercise rename and directory overlap, scope expansion, restored claims, and partial multi-repository integration. |

Track time to useful evidence, end-to-end task time, model usage, duplicated investigation, and the share of results the parent actually uses. Measure queue time by blocker, concurrency, and provider throttling. Compare representative repository investigation, independent reviews, and sequential debugging with delegation enabled and disabled. Use the results to tune the default policy before increasing concurrency or enabling nested delegation.
