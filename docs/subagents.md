# Subagents

The main agent delegates work to specialists when parallel investigation, implementation, or review would help. You can also request it in plain language, for example, “Have a separate agent review this patch for regressions.” iTE chooses a profile and prepares the assignment.

## Inspect and control assignments

Open `/agents` to see the current chat's work. Reup shows live groups in the conversation and updates them as agents run, wait, or finish. Press Enter on a group to inspect its assignments.

| Command | What it does |
| --- | --- |
| `/agents inspect agent_012` | Show the brief, scope, activity, findings, and any patch. |
| `/agents steer agent_012 Focus on login retry behavior` | Queue a correction for delivery to the selected agent. |
| `/agents stop agent_012` | Stop one queued or running assignment. |
| `/agents stop --group group_005` | Stop queued and running assignments in one group. |

Stopping preserves saved findings and changes. Ask the main agent to retry an interrupted assignment.

For a commit review, iTE pins the exact commit and gives reviewers its diff and matching source tree. **Insufficient evidence** marks a worker that finished without reading the full diff, recording a verdict, or obtaining enough evidence for its conclusion.

## Delegated implementation

An Implementer can create, read, update, rename, or delete files within its grant in an isolated Git worktree. Its patch goes to an independent Reviewer, and the main agent applies the approved revision through the session's permission flow. The apply result enters the normal change history and leaves existing staged work staged. If relevant destination files have changed, the main agent can refresh a mergeable proposal and send the new revision for review. Conflicts remain visible for resolution.

## Concurrency

A session defaults to **4 active subagents**, including **up to 2 active Implementers**. The configurable maxima are **16 total** and **8 writers**. Disjoint work can run while overlapping writes wait for the earlier proposal to be integrated or discarded. The batch submission limit is eight requests.

Tune these settings using iTE configuration.

```toml
subagent_delegation = "automatic"
subagent_max_active = 4
subagent_max_writers = 2
subagent_token_budget = 2000000
```

With `explicit`, ask the main agent to delegate. With `off`, existing work stays visible and controllable. The default session budget is 2 million provider-reported tokens across subagents. When it is reached, assignments awaiting dispatch are marked **Blocked** and active assignments can finish. iTE Cloud bundled usage limits are enforced separately.

## Profiles

`/subagent list` shows available profiles. `/subagent create` and `/subagent delete <name>` manage custom workspace profiles in `.ite/subagents/`. Configure local inspection tools for custom readers. Scoped writes use the Implementer workflow.

[Subagents v2 design](design/subagents-v2.md)
