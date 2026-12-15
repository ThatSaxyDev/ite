# iTE Computer with Dexter

**Proposed implementation plan · 12 December 2026 · iTE CLI**

**Decision.** Ship computer use as an optional local capability. A normal iTE install gets the management commands and help text only. It downloads no model, starts no helper, requests no macOS permissions and adds no computer tools to the agent prompt. The user must choose to install, pass a local capability check and separately enable the feature. Each control session needs a fresh local grant.

This is a design document. The commands, thresholds and interfaces below are proposals. No runtime has been installed or benchmarked for this plan.

## The first experience to build

> “On my local app, check whether a narrow window hides the filters. Fix it if it does, then check again.”

1. iTE starts the development server using its existing tools. A test fixture opens a disposable window with synthetic data. The user selects that window and sees the proposed action and expected result.
2. iTE checks the filter state using app instrumentation or accessibility. If the target needs a visual interaction, Dexter receives one short instruction such as “Click Filters”. A local check confirms the panel opened and fits inside the viewport.
3. If it fails, iTE reports the observed state. Distinguish an agent miss from a product bug by reproducing the failure with a deterministic test before editing code.
4. The coding agent makes the change through its usual permissions, runs the regression test and requests a fresh check against the same viewport. The result includes the before and after observations, the test command and any step that could not be verified.

The first milestone is one verified click in a test window. The full repair loop follows once the control and verification paths are trustworthy. Prefer existing code, test and structured UI tools whenever they can establish the same result. Dexter earns its place on visually rendered controls that those tools struggle to operate.

## How this fits the earlier design

Keep the [earlier computer-use draft](computer-use-implementation-plan.md) as background for observation, approval, execution and verification. For the Dexter path this plan replaces its assumptions about unconditional tool registration, workspace enablement and a required Jev provider. The current iTE planner breaks a goal into steps. Dexter predicts pointer movements. Local code owns authorization, input delivery and verification. No new planner subscription is required.

Start with interactive Reup sessions on Apple silicon macOS. Defer unattended operation, keyboard entry, remote activation from iTE Remote, Linux and Windows clients, hosted inference, billing and quantization. No cloud fallback on incompatible hardware. The user's existing coding model may still be remote.

## What the installer must account for

| Evidence checked on 12 December 2026 | Consequence |
| --- | --- |
| [Model snapshot](https://huggingface.co/SteelmanLabs/Dexter-1-0.8B/tree/145b45ae6225c1623f0da38c93705b7cb0a6a4c6) totals 4,456,386,883 bytes, about 4.46 GB or 4.15 GiB. The main weight file is 4,433,456,944 bytes. | Display the model and runtime sizes separately. Measure the complete download, installed size and peak temporary space on a clean Mac before release. |
| [Dexter server dependencies](https://github.com/Steelman-Labs/dexter/blob/959f53a545d23359ad28ee374ba9b7fcd1718692/server/pyproject.toml) require Python 3.13, Torch, MLX on Darwin and a sibling interfaces package. [iTE](../../pyproject.toml) supports Python 3.11 and up. | Build a versioned companion with its own interpreter, client, server and locked dependencies. Keep them out of the core wheel and standalone executable. |
| [Upstream setup](https://github.com/Steelman-Labs/dexter/tree/959f53a545d23359ad28ee374ba9b7fcd1718692) provides a macOS client and MLX server. The [model card](https://huggingface.co/SteelmanLabs/Dexter-1-0.8B) reports 700 ms or more per Mac prediction and unreliable gestures. | Start with clicks. Qualify scroll and drag separately. Do not advertise the paired planner benchmark as on-device accuracy. |
| [Upstream MCP tools](https://github.com/Steelman-Labs/dexter/blob/959f53a545d23359ad28ee374ba9b7fcd1718692/mcp/src/dexter_mcp/tools.py) can default to the main display, return images, prompt for hosted setup and continue queued actions after returning. | Use MCP privately behind an adapter. A successful call does not establish completion or confinement. Test the client at the point of input delivery. |

These revisions are research references. Review release artifacts, licenses, attribution and dependency notices before selecting a shipping revision.

## User journey and state transitions

| Proposed command | Behavior |
| --- | --- |
| `ite computer check` | Run offline, read-only checks. Report eligible for trial, unsupported or temporarily blocked, with the reason and remedy. Never capture a frame. |
| `ite computer install` | Repeat checks, show bytes, storage location and permissions needed later. Ask before downloading. Verify artifacts, run a synthetic smoke test and leave the feature disabled. |
| `ite computer benchmark` | Replay bundled synthetic frames locally without real mouse input. Report measured performance and eligible gestures. Allow reruns after freeing resources. |
| `ite computer enable` | Require a qualified build and local user confirmation. Explain and request Screen Recording and Accessibility only as needed. Run a guided disposable-window check before allowing live use. |
| `/computer` in Reup | Show readiness, select a target, explain data sharing, grant one action, show progress and stop. Use the same service as the CLI. |
| `ite computer status` | Show version, disk use, readiness, permission gaps, active session and last benchmark. Do not warm the model. |
| `ite computer stop` | Cancel the active session across iTE processes and release input. Keep installation and enabled preference. |
| `ite computer disable` | Stop immediately, revoke grants, remove tools and persist disabled state. Keep artifacts. |
| `ite computer update` | Show the delta, verify and stage the new build, retest, then switch atomically. Preserve the previous working version on failure. Invalidate old grants. |
| `ite computer uninstall` | Disable first. Preview and delete only owned files. Explain how to revoke macOS permissions. Preserve shared caches and unrelated user data. |

Installation, machine eligibility, the enabled preference and an active grant are independent. Store preferences in user-owned state outside workspace TOML merging. A cloned project, prompt, MCP configuration, environment override or resumed thread cannot grant access. Recheck eligibility on use and fail closed after permission loss, a stale benchmark or a changed runtime. A disabled user never sees unsolicited installation prompts.

### Determine whether a system can handle it

1. **Before download** check native arm64, supported macOS builds, Metal availability, memory and free disk. Derive the OS and memory support table from tested machines. Calculate peak space from uncached downloads, unpacking, model storage, rollback and a measured reserve. Explain shortfalls in GiB. Do not guess a RAM cutoff from parameter count.
2. **After download** load the pinned model, verify MLX execution and replay a fixed set of known frames. Measure cold start, warm p50/p95 prediction time, peak memory, pressure and correct target selection. Reject CPU fallback, failed loads, sustained critical memory pressure or timeouts. Bind results to chip, OS, model and runtime versions.
3. **Before live use** test a disposable window with a randomized button and decoys. Initial candidate gate per gesture is at least 19 verified successes in 20 trials, zero wrong-target inputs and p95 completion within five seconds for clicks. These are proposed product gates, not measured performance. Calibrate on the hardware matrix before beta. Keep failed gestures unavailable. If clicks fail, leave control disabled and offer retry or removal.
4. **During use** suspend on pressure, lost focus, display changes or expired permissions. Report the reason locally. Never silently switch providers or lower the safety checks.

Use the M4 Pro with 24 GB as the first reference machine. Include a lower-memory Apple silicon Mac, a second chip generation, unsupported hosts and simulated low-disk conditions before claiming broader support.

## Implementation map

| Area in the iTE repository | Proposed change |
| --- | --- |
| [Click entry point](../../src/ite/main.py), [commands](../../src/ite/commands/) and [Reup](../../src/ite/ui/reup/) | Add a lazy command group and slash command. Display download progress, cancellation, active window, stop shortcut and plain-language failures. |
| `src/ite/computer_use/` | Add a small standard-library-first manager for preflight, manifests, installation, benchmark results, process ownership and session state. Put ML imports in the companion only. |
| [MCP client](../../src/ite/tools/mcp/client.py) and [registry](../../src/ite/tools/registry.py) | Reuse private stdio transport where safe. Register a narrow wrapper only in eligible interactive sessions. Refresh cached schemas on state changes. Recheck grants at invocation even for stale tool calls. |
| [Safety](../../src/ite/safety/) and [tool policy](../../src/ite/tools/policy.py) | Apply existing denials first, then a separate local control grant. Exclude headless, remote, subagent and background execution. General auto-approval cannot bypass this gate. |
| [Tests](../../tests/) and [release scripts](../../scripts/) | Add fake hardware, a fake companion, a disposable fixture app, packaging checks and a manual macOS acceptance runbook. |

### Distribution and lifecycle

- Release a signed, versioned macOS companion with a stable identity for OS permissions. Verify a signed manifest containing supported OS and architecture, protocol version, pinned revisions, URLs, byte counts and SHA-256 digests. Test both Python tool installs and standalone iTE builds without relying on system Python or an existing uv installation.
- Stage downloads under the user data directory. Use one installer lock, resumable downloads, digest verification and atomic activation. Store model files once per revision. Test cancellation, interrupted upgrades and offline restart. Never execute a downloaded setup script from a workspace.
- Start one supervised companion on first authorized use. Prefer private IPC. If the upstream WebSocket is retained, bind only to loopback, require per-launch authentication and verify process ownership. Never attach to an arbitrary listener on port 8765. Permit one controller per desktop.
- End capture immediately after each action. Unload idle inference after a proposed two minutes. On disable, exit or crash, revoke the lease, clear the queue, release held input and terminate owned children. A companion watchdog must also handle abrupt parent death.

### One action from request to result

1. The planner proposes a short pointer instruction and a checkable expected state. The user chooses the window locally. Bind a single-use grant to the session, process, window, allowed region, gesture and deadline. The planner cannot supply a new window ID or widen the region.
2. Capture only the selected window. Verify identity, foreground ownership, geometry and occlusion before dispatching **each** input event. Reject clicks outside the allowed region, unexpected dialogs, secure fields and ambiguous targets. Treat screen text as untrusted data.
3. Submit one instruction with an explicit view, no queued follow-ups and a hard deadline. Observe until terminal status or cancellation, then close and confirm input has stopped. If upstream cannot enforce these checks, adapt its client or use a dedicated input broker. Block live release until this works.
4. Verify the result independently using a fixture assertion, accessibility state or a local visual check. Return a structured outcome such as `verified`, `unverified`, `blocked`, `cancelled` or `timed_out`. Include the check used and elapsed time. Never retry an uncertain click automatically.
5. Provide a visible active indicator and a global stop shortcut independent of the model and terminal focus. On user takeover, shortcut or timeout, invalidate the grant before clearing pending input. Require fresh approval to resume.

Limit the first beta to disposable development targets. Exclude credentials, purchases, sending messages, publishing, deletion and security settings. If scope cannot be established, hand control back. A filesystem sandbox alone does not constrain desktop input.

### Privacy boundary

Frames stay in the local companion by default. Strip image blocks, OCR text, window titles and raw action reports before they reach the model context, history, debug logs, telemetry or remote bridge. Return only allowlisted result fields. Explain that the configured planner can receive those fields. Do not record sessions by default. Test offline operation after installation and inspect outgoing traffic and stored transcripts using synthetic sensitive markers. Any future screenshot sharing requires a separate preview and explicit permission.

## Delivery order and release gates

| Milestone | Deliverable | Exit evidence |
| --- | --- | --- |
| 0 · Feasibility | Isolated upstream spike on the reference Mac with synthetic data. Compare a standard button and a custom-drawn target. | Record total bytes, memory, latency, accuracy and cancellation behavior. Decide whether the upstream client can safely enforce boundaries. Stop here if local clicks are unusable. |
| 1 · Optional installer | Management CLI, isolated artifacts, preflight, smoke test and uninstall. | Clean installs work across packaging methods. An untouched iTE install makes zero Dexter requests and exposes zero Dexter tools. Corrupt downloads and failed upgrades recover cleanly. |
| 2 · Controlled local beta | Reup target picker, one-click wrapper, independent verifier, visible stop and watchdog. | Pass the qualification suite. No input after revocation, no out-of-window events, no leaked frame data. Demonstrate forced process death and focus theft. |
| 3 · Developer workflow | Reproduce the filter-panel bug, repair it and repeat the check. | Run against broken and fixed fixtures. Show that agent misses, product bugs and unverifiable results produce distinct reports. Compare against a deterministic-only baseline. |
| 4 · Wider availability | Publish support matrix, measured storage requirements, troubleshooting, privacy notes and rollback instructions. | Validate fresh install, upgrade, disable and removal on each supported configuration. Enable additional gestures only after separate qualification. |

**First engineering ticket.** Build the disposable test window and measurement harness before changing iTE's installer. Record a baseline for click success, wrong targets, cold load, warm p95, peak memory and stop latency. Force a window switch midway through a gesture. This determines whether to reuse or adapt the client and whether the Mac experience warrants shipping.

### Regression checklist

- [ ] Run unit and integration tests with a fake runtime on ordinary CI. Run real input tests only on a dedicated consenting Mac with synthetic data.
- [ ] Exercise missing permissions, stale grants, malicious workspace settings, direct MCP bypass attempts, remote requests and two competing sessions.
- [ ] Simulate network interruption, full disk, tampered artifacts, an occupied port, orphaned processes and failed rollback.
- [ ] Test Retina scaling, multiple displays, moving windows, overlays, sleep and wake, manual takeover and emergency stop during a held gesture.
- [ ] Confirm the default wheel, standalone distribution, startup path and prompt have no Dexter dependencies, downloads or tool schemas.
- [ ] Run the existing pytest, Ruff and mypy checks. Document measured results and unresolved limitations before promoting a build.

## What comes after a successful beta

Prioritize repeatable visual QA for local web apps, then desktop apps and Flutter simulators. Let users save a verified workflow as reviewable steps with explicit assertions and fresh grants on replay. Consider mobile review of sanitized results separately from remote control. Hosted inference, if ever offered, needs its own consent, data-handling and cost design. None of these extensions changes the default opt-in decision.
