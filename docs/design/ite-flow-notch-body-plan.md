# iTE Flow — Computer Use (The Notch Body, macOS Swift app)

**Status:** Draft for review — design only, nothing here is implemented
**Owner:** David
**Last updated:** 2026-12-22
**Feature name:** **iTE Flow** (decided 2026-12-22; supersedes the working name "computer use" — see §0)
**Platform scope:** **macOS only for now** (macOS 26+, Swift target `native/flow/`); Windows/Linux bodies are out of scope until further notice (§17)
**Target machine:** MacBook Pro M4 Pro (Mac16,7), 14-core CPU / 20-core GPU, 24 GB, macOS 27.2
**Related:**
- `docs/design/computer-use-implementation-plan.md` — the earlier Jev-perception loop (2026-09-19; note: its claim that `computer_use/jev.py` exists is stale — `src/ite/computer_use/` is empty as of 2026-12-22)
- `docs/design/dexter-integration-plan.md` — local capability framing (2026-12-12)
- `docs/design/open-island-ite-bridge-plan.md`, `docs/design/open-island-attention-plan.md` — notch/approval wire contract, **clean-room**

> **Licensing guardrail (carried forward, must keep):** `ite/` is MIT. The clone at
> `ite/open-vibe-island/` is **GPLv3** and its docs say no Swift from it may enter this
> repo. This plan borrows *ideas and public Apple API knowledge only*. The Swift code
> below is a new, clean-room Swift target (`native/flow/` inside this repo), not a fork.

---

## 0. The name: iTE Flow (and the dictation collision we have to clear)

**Flow** is the product name for the whole computer-use feature described in this
document: live natural voice, the notch body, the engine, a connected or local planner,
Flow skills. "Computer use" stays the category word; **Flow** is the brand.

**Vocabulary (use consistently):**

| Term | Means |
|---|---|
| **iTE Flow** / **Flow** | The feature, user-facing (always capital-F) |
| **Flow session** | One live listening session (`off → live → hearing → thinking → acting → needs-you → done`) |
| **Flow body** | The Swift app (`iTE Flow.app`, `native/flow/`) — the only process holding TCC permissions |
| **Flow engine** | The Python daemon (`ite.flow`, `src/ite/flow/`, launched via `ite flow serve`) — reasoning only, zero permissions |
| **Flow notch** / **Flow overlay** | The notch UI surfaces; the annotation layer |
| **Flow skills** | Taught/replayed deterministic routines (§9.7) |

**Identifiers (name applied to the proposals throughout):**
- same `ite/` repo, Swift target under `native/flow/`; bundle id `live.kiishi.ite.flow`
- socket `~/Library/Application Support/iTe/flow.sock`; audit dir `~/Library/Application Support/iTe/flow/audit/`; skills dir `…/iTe/flow/skills/`
- config table `[flow]` (engine/planner/body choices); dictation's `[voice]` stays as is
- CLI `ite flow` (`ite flow serve`, `ite flow status`, `ite flow doctor`); TUI slash `/flow`

**The collision.** "Flow" is already the name of iTE's TUI **voice dictation**:
- slash command `/flow` — `src/ite/commands/flow.py`, help catalog `src/ite/commands/help_catalog.py:21`
- `Ctrl+S` toggle in Reup — `src/ite/ui/reup/app.py:353`, `modals.py:511`, implemented in `_composer.py:1400–1563`
- notices and the key-setup modal are both titled **"Flow"** — `_composer.py:1416–1563`, `modals.py:967`
- its config lives under `[voice]` (`voice.enabled`, `voice.groq_api_key`) — the table name does **not** collide.

Unrelated but worth knowing: the Flutter rewrite uses the third-party `flow_ui` package
(`FlowChatScreen`, `IteFlowMessage`, `FlowToolPart` in `flutter-tui-ui-parity-plan.md`).
Those are library identifiers — keep them, but never call our feature "Flow UI".

**Resolution (implemented 2026-12-22 — D0 done):**
1. **Dictation becomes "Dictate".** Slash `/dictate` (alias `/voice`), notice titles
   "Dictate", modal titled "Voice dictation", composer control label "dictate 🎙".
   `Ctrl+S` and the `[voice]` config stay unchanged. Code: `commands/flow.py` →
   `commands/dictate.py`, plus `commands/__init__.py`, `help_catalog.py`,
   `_composer.py`, `composer_views.py`, `_threads.py`, `_turn.py`, `_helpers.py`,
   `app.py`, `modals.py`, `shared.tcss`, `remote/host.py` (notice text), tests,
   `docs/linux-dictation-audio.md`. No config migration.
2. **`/flow` is reassigned to the feature:** `/flow status` (engine, permissions,
   planner), `/flow serve` (run engine), `/flow on|off` (session). For now `/flow`
   prints "Dictation is now `/dictate`; `/flow` is reserved for iTE Flow." and opens
   nothing; `/flow setup <key>` is still redacted by the history helper.
3. **Order:** the rename is Phase P0 (a tiny TUI change); no Flow command ships while
   `/flow` still means dictation.
4. **Writing rule:** unqualified "Flow" in docs/UI means computer use; dictation is "Dictate".

---

## 1. The thesis in five lines

1. **The notch is Flow's face.** It is the always-there, ambient, glanceable surface:
   mic state, what was heard, what's happening, what needs your approval. It is not a
   chat window and must never be one.
2. **The Swift app is the body, not the brain.** All TCC-gated power — microphone, screen
   capture, Accessibility, event posting — lives in one signed `.app`. The Python engine
   reasons; it gets zero macOS permissions.
3. **Natural voice means a live session, not a push-to-talk key.** A session opens (click
   the notch, a hotkey, later a wake word), then it just listens: VAD → streaming ASR with
   end-of-utterance → act on stable partials → barge-in on new speech.
4. **Fast is a feel, not a model.** Time-to-first-effect and time-to-silence decide whether
   it beats Skydive; both are engineered in Swift-side budgets, not bought with a bigger model.
5. **Trust is enforced in the body.** Policy, confirmations, capture exclusions and
   "user input always wins" are deterministic code at the executor. The planner never
   holds authority over side effects.

---

## 2. The feel: one task, second by second

| t | What you do / say | Notch | Overlay | What runs |
|---|---|---|---|---|
| 0.0 s | Click the notch once (or hotkey). | Pill goes live: soft ring + mic glyph. Earcon. | — | Session opens; mic hot; VAD + streaming ASR start. |
| 4.2 s | "take this chart" *(mouse hovers the Chart window)* | Caption streams under the notch; unstable words shimmer. | Hovered window gets a subtle outline labelled **1**; the other chart-like window **2**. | `AXUIElementCopyElementAtPosition` + window hit-test; candidate badges. |
| 4.9 s | "— the one on the right —" | "1" drops, "2" stays. | 3 fades. | Rules pick "right"/"2"; no planner call needed. |
| 5.6 s | "…and put the numbers in the sheet" | Caption ends, collapses to one line. | Ring pulses on "Numbers.xlsx" tab. | EOU fires → planner request (connected iTE model) with last frame + AX candidates. |
| 5.9 s | — | Tiny scrolling action line: `clicking tab Numbers.xlsx` | Agent cursor glides to tab, click ripple. | Line-DSL stream: action 1 dispatched on arrival. |
| 7.8 s | — | `typing 12 rows…` | — | AX-first: reads Chart via OCR, writes cells; user's mouse keeps priority. |
| 12.4 s | *You start talking: "actually, put it in the Q4 sheet"* | Caption appears mid-flight; status switches to "redirecting". | Held action fades. | Barge-in: cancel planner stream, finish current atomic action, re-plan with new utterance. |
| 19.0 s | — | Pill shows ✓ for 1.5 s, then returns to live. | — | Session still armed until idle timeout or "that's all". |

That film is the acceptance test for the whole project. If any row feels slow or unclear,
the corresponding section below has a budget for it.

---

## 3. Angles most people miss

These are the things that will decide whether this feels magical or half-baked. Each is
expanded in the section noted.

| # | Angle | Where |
|---|---|---|
| 1 | **Our overlay must be invisible to our own eyes.** Captions, numbered badges and the agent cursor must be excluded from the frames the planner sees (`sharingType = .none`, filter-level app exclusion, `showsCursor = false`), or the model reads its own captions and clicks its own pointer. | §8.2 |
| 2 | **TCC belongs to the bundle.** Only the signed Swift app calls ScreenCaptureKit, AX, CGEvent, mic. A Python sidecar gets the wrong "responsible process" identity and permission UX becomes a support nightmare. | §5.2 |
| 3 | **Synthetic vs human input is the control-plane boundary.** Tag every event we post (`userData`); "user took control" counts only untagged/physical input. Without this the agent's own pointer cancels the agent. | §9.3 |
| 4 | **Don't steal key focus.** Clicking "Approve" makes the notch panel key; the agent's next keystroke goes to the notch instead of the app. Restore focus to the target app *before* dispatching. | §6.3 |
| 5 | **Deictic language is the natural killer feature.** "Click this" while your cursor hovers → `AXUIElementCopyElementAtPosition`; ambiguous "reply to that" → numbered labels on screen, say the number. Nobody else does this well. | §11.5, §8.6 |
| 6 | **Background-AX vs foreground-drive.** `AXPress` on a background app needs no pointer and no focus — the agent can work in a window while you keep typing elsewhere. The notch shows which mode is active and only "takes over" when pixels are required. | §9.2 |
| 7 | **Speak-injection is real.** An always-on mic hears a YouTube video saying "Hey iTe, delete everything". Gate on echo-reference (is it coming out of our own speakers?) and, optionally, an on-device speaker-verification embedding. | §7.5 |
| 8 | **Voice approval is spoofable.** Anything that can play audio can say "yes, send it". Irreversible actions require a *physical* confirmation (click in the notch / key), bound to a nonce, expiring in ~20 s. | §10.2 |
| 9 | **Localhost is an attack surface.** Any web page can send requests to `127.0.0.1`, and WebSockets don't enforce CORS. Use a 0600 Unix socket + per-launch token + peer code-signature check. Never a bare TCP port. Same warning for `dexter-server`'s WS. | §5.3, §10.1 |
| 10 | **A held mouse button is a loaded gun.** Every mouse-down must have a guaranteed mouse-up even if the engine dies mid-drag; modifiers must never stick. The body owns watchdogs and cancels. | §6.3 |
| 11 | **The cost of seeing.** 5K frames at 10 fps to a frontier planner is financially absurd. Change-gated keyframes + AX diffs + prompt caching; a live cost meter in the expanded notch; token budget per task. | §8.4, §13 |
| 12 | **Screen-share and privacy awareness.** Pause capture while a screen share/call is active, on secure input (`IsSecureEventInputEnabled`), on DRM-blank frames, on lock/sleep. Window-only capture mode by default for privacy. | §8.5 |
| 13 | **Two clocks decide "fast": TTFE and time-to-silence.** Time-to–first–effect (visible pixel change) and how fast the agent *shuts up* when interrupted. Measure those per task; model tokens/s is irrelevant. | §13 |
| 14 | **Teach-by-demonstration beats any model on repeated work.** An explicit "teach" window records your own actions (with an unmistakable indicator) and compiles a deterministic routine + skill. Next run: 0 LLM calls, sub-ms per step. | §9.7 |
| 15 | **Notches vary; monitors don't have one.** Derive geometry from `NSScreen.safeAreaInsets` / `auxiliaryTopLeftArea` / `auxiliaryTopRightArea`; fallback to a top-centre pill under the menu bar; handle menu-bar auto-hide, fullscreen, Stage Manager, display hotplug, clamshell. | §11.1 |
| 16 | **Licensing is a design constraint.** Open Island is GPLv3, iTE is MIT. Clean-room Swift sub-project, own git repo; Open Island stays a protocol/behaviour reference only. | §5.5 |
| 17 | **Accessibility is product, not polish.** Hands-free control is an accessibility feature; the notch UI itself needs VoiceOver, differentiate-without-colour, reduce-motion, caption scaling, and non-audio state cues. | §11.8 |
| 18 | **Audio tokens vs transcripts.** Skydive streams voice into the model as audio tokens; we stream transcripts. Transcripts are faster to debug, cheaper, and work with any model; keep prosody signals (energy, rate, pause) as metadata and leave a seam for a realtime audio model later. | §7.2 |
| 19 | **Perceived speed is made in the first 100 ms.** Earcon on dispatch, optimistic overlay animation, streamed caption, never a spinner-less silent pause > 300 ms. | §11.7, §13 |
| 20 | **What we can beat Skydive on** is not model IQ: frictionless natural conversation, pointing/deixis, background work, privacy modes, teach/replay speed, transparency, cost. What they win on for now: frontier competence, video-native audio streaming, distribution. Be honest in the pitch. | §18 |

---

## 4. What the notch is — and is not

### 4.1 Three surfaces, one body

```
                 ╭───────────────╮
                 │   THE NOTCH   │  ← state, live captions (1–2 lines), tiny action line,
                 │ (closed pill) │     approval / "which one?" cards when expanded
                 ╰───────────────╯
 ─────────────────────────────────────────────────────────────────────────────
   ANNOTATION LAYER (click-through, per display, never captured)
     agent cursor · target ring · click ripple · numbered candidate badges ·
     planner notes/arrows that fade after ~2.5 s

   EXPANDED PANEL (drops from the notch, transient)
     plan lines as they stream · action log · cost meter (optional) ·
     pause/resume · settings · planner endpoint state
```

Rules:
- **Closed is the default.** Closed pill + captions appear without any click.
- **Expanded is transient and dismissive.** Hover-intent or click opens; pointer leaves
  and it collapses; a pending approval keeps it open.
- **Annotations are a separate window layer**, not part of the notch panel, so they can
  sit on any display, over any app, and be excluded from capture independently.

### 4.2 Body state machine

| State | Entered when | Closed pill | Caption line (under notch) | Sound |
|---|---|---|---|---|
| `off` | No session; fresh launch | Invisible / zero-size | — | — |
| `live` (armed) | Session opened; no speech | Mic glyph + slow breathing ring | — | Session-open earcon |
| `hearing` | VAD detects speech | Waveform bars | Streaming transcript, unstable tokens dimmed | Soft tick (optional) |
| `thinking` | Planner request in flight | Shimmer ring | Last utterance stays; ellipsis | — |
| `acting` | Action dispatched | Steady "busy" ring | `clicking Save…` + step count | — |
| `needs-you` | Confirm / ambiguity / stuck | Amber ring; panel auto-expands | Card (see §11.4, §11.5) | Chime + optional trackpad haptic |
| `paused` | Physical user input detected | "You're in control" chip | `Paused — say "continue" or click Resume` | — |
| `done` | Task reports done | Brief ✓ (1.5 s) then `live` | One-line summary fades | Success earcon |
| `degraded` | Planner unreachable / engine down | Grey ring, offline badge | `Planner offline — local commands only` | Error earcon |

Invariant: **mic hot iff state ∈ {live, hearing, thinking, acting, needs-you, paused, done, degraded}**, and that is always visibly encoded (mic glyph present, ring animated), never colour-only.

### 4.3 Interaction inventory (v1)

| Gesture | Effect |
|---|---|
| Click closed pill | Toggle session (open if off, pause/resume if live) |
| Hover with intent (~180 ms) | Peek: expand panel; collapses on pointer leave unless a card is pending |
| Right-click | Menu: pause listening · privacy curtain · planner endpoint · settings · quit |
| Drag files onto the notch | Attach as task context ("summarise this PDF and email it") |
| `Esc Esc` (global) | Hard stop: cancel planner, release held input, mute turn, keep session live |
| Global hotkey (configurable; default TBD — see §18) | Toggle session without the mouse |
| Voice "stop" / "wait" / "cancel" | Immediate stop words handled in the body (<50 ms), no planner |
| Physical mouse move / click / key | User takeover: pause agent pointer control immediately (§9.3) |

### 4.4 Visual non-negotiables

- **Glanceable in <300 ms at arm's length.** State must be readable from the ring shape and the first 2–3 words of caption; never rely on reading a paragraph.
- **The notch is the camera housing; the mic indicator lives there.** A live session must be unmistakable to the user *and* to anyone standing behind them.
- **Blend, don't box.** On a notched display the closed state merges with the hardware notch cut-out; expanded surfaces grow out of it and sit below the menu bar — never sideways over status items.
- **Motion is short and purposeful:** 120–200 ms springs; nothing loops faster than ~1 Hz except an active-progress indicator. Reduce Motion → cross-fades only.
- **No chat bubbles, no logs in the closed state.** History lives in the expanded panel, not ambiently.

---

## 5. System shape: body vs engine

```
┌────────────────────────────── iTE Flow.app (Swift 6, signed, non-sandboxed) ─────────────────────────────┐
│  NotchUI + Overlay (AppKit/SwiftUI/Core Animation)        Diagnostics: OSSignposter, JSONL audit, HUD  │
│  Voice: AVAudioEngine → VAD → streaming ASR (EOU) → session FSM                                          │
│  Eyes: ScreenCaptureKit → change gate → JPEG/HEVC keyframes → ring buffer; Vision OCR; AX snapshots      │
│  Hands: AX actions · CGEvent synth (tagged) · input monitor · mode lease · watchdogs · focus restore     │
│  Policy: action classes · confirmations · privacy scopes (in-app, not configurable by the planner)      │
│  BrainLink: Unix-socket NDJSON client · handshake/auth · engine supervisor                                │
└───────────────────────────────────────────────┬──────────────────────────────────────────────────────────┘
                                                │  ~/Library/Application Support/iTe/flow.sock  (0600)
┌───────────────────────────────────────────────▼──────────────────────────────────────────────────────────┐
│  Engine (Python, `src/ite/flow/` daemon; no TCC permissions)                                     │
│  tick loop · rolling frame/action context · line-DSL parser · OpenAI-compatible planner client (from      │
│  iTE config / iTE Cloud or any baseURL+model+key) · gates (rules; optional laya sidecar) · Hands client   │
│  (AX via body · CGEvent via body · Dexter WS sidecar for AX-blind apps · Holo/local planner via OpenAI-   │
│  compatible endpoint)                                                                                     │
└──────────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

### 5.1 Who owns what

| Concern | Body (Swift) | Engine (Python) |
|---|---|---|
| Microphone, VAD, streaming ASR, EOU | **Owns** | — |
| Session FSM, barge-in, stop words, instant command grammar | **Owns** (sub-ms, works offline) | Hears about decisions |
| ScreenCaptureKit, downscale, change gate, frame ring | **Owns** | Pulls latest keyframe(s) |
| Vision OCR, AX snapshot, hit-test at point | **Owns** | Receives structured observations |
| Action dispatch & verification of effect | **Owns** (executor, policy) | Requests actions, reads results |
| Policy / confirmations / rate limits / audit | **Owns** | Cannot override |
| Notch + overlay rendering, sounds, haptics | **Owns** | Sends UI intents (`state`, `caption`, `overlay`, `confirm.request`) |
| Planner, context, DSL parsing, planning memory | — | **Owns** |
| Local model sidecars (Dexter, laya, Holo) | Not in-process | **Owns** (spawned/monitored) |
| Configuration | Reads endpoint + prefs for display | Reads iTE config (single source of truth) |

Instant grammar (scroll, next tab, open app, press a shortcut, "again", "a little more", numeric disambiguation) is evaluated **in the body** before the engine is ever consulted. That is what makes routine control sub-ms and independent of any model.

### 5.2 Why TCC lives only in the body

macOS attributes Screen Recording, Accessibility, Input Monitoring and Microphone to a
signed app bundle (and its "responsible process"). A Python child started by the app may
inherit responsibility on some versions and not others; a user-launched `ite` CLI is its
own mess (Terminal owns the permission, and `CGEvent.post` from the child depends on the
caller being trusted). Rules:

- The `.app` is the only process calling `SCStream`, `AXUIElement*`, `CGEvent.post`, `AVAudioEngine` input.
- The engine talks to the body over the socket; it never imports `pyobjc` for capture or input when running under the body.
- The body responds to `capabilities` at handshake; if a permission is missing, the engine knows what it cannot ask for, and the notch tells the user exactly what to grant.
- Consequence: the body must expose everything a planner needs as structured RPC (`observations.ax`, `observations.ocr`, `frames.get`, `actions.perform`), not shell out to Python.

### 5.3 Wire contract (proposed; not yet specified)

- **Socket:** `~/Library/Application Support/iTe/flow.sock`, directory `0700`, socket `0600`, created by the engine or body with an exclusive lock (single instance).
- **Handshake:** `hello {protocol: 1, role, build, token}` → `welcome {engine_version, capabilities, planner_profile}`. The body launches the engine with `--socket <path> --token <random 32 B>`; token is passed via env or fd, never argv. Engine must verify every peer by `LOCAL_PEERCRED` audit token → code-signing identity == our team/bundle; body verifies the engine's own signature. A browser page cannot open a Unix socket; that alone removes the localhost-CSRF/WS class.
- **Framing:** length-prefixed or NDJSON; UTF-8; max frame size enforced; backpressure via drop-oldest for `frame` events, bounded queue for `action.result`.
- **Body → engine events:** `session.state`, `speech.partial {text, stable_prefix_len}`, `speech.final {text, eou_ms, prosody}`, `speech.stop {reason}`, `input.takeover`, `frame.available {id, ts, display, scale, rect, digest}`, `action.result {id, status: ok|noop|stale|denied|error, effect_ms, evidence}`, `confirm.result {id, approved}`, `mode.changed`.
- **Engine → body:** `ui.state {state, caption?, action_line?}`, `frames.get {ids}` (reply carries JPEG), `observations.ax {query}` (reply candidates), `actions.perform {id, steps:[…], mode}` (body validates policy), `confirm.request {id, risk, summary, expires_s}`, `overlay.show {kind, …}`, `session.close`.
- **Action DSL stays line-oriented** (same idea as OpenDive/Freefall): `click "Save"`, `click at 412,88`, `click #3`, `type "…"`, `press cmd+s`, `scroll down 2`, `open "Safari"`, `wait 300`, `pointer "the blue OK"`, `annotate …`, `done "…"`. The body executes each complete line as it arrives; the parser lives in both (canonical grammar in the engine, an instant subset in the body).

### 5.4 Engine supervision and failure semantics

- Body launches the engine on first session (lazy), watches the socket, restarts with exponential backoff, and shows `degraded` in the notch with a one-click "details".
- **Engine death while an action is in flight** → body immediately releases all synthetic buttons/modifiers, cancels overlay animations, reverts to `live` with the instant grammar only.
- Engine never writes to TCC-protected APIs; a wedged engine can therefore never wedge input.
- Version skew: body and engine exchange protocol version + build; mismatch → refuse to start session, show "update iTE".

### 5.5 Licensing & repo boundary

- **Same repository, separate build target:** the Swift body lives in `ite/native/flow/` (SwiftPM package + scripts). It is *not* inside the Python package (`src/ite/`), so the PyPI wheel and non-macOS builds are unaffected, while body and engine ship from one release tag. Bundle id `live.kiishi.ite.flow` (reverse-DNS of `ite.kiishi.live`; the older `space.kiishi.ite.*` ids predate the live domain and are not the convention for Flow).
- No source copied from `ite/open-vibe-island/` (GPLv3) — it is gitignored/untracked (`open-vibe-island/` in `.gitignore`), read only for geometry lessons and socket-bridge context. Keep a provenance note in `native/flow/docs/PROVENANCE.md`; a CI check rejects Swift files under `native/flow/` that match copied blocks or import that folder.
- Ideas that are public/obvious (a borderless `NSPanel` at `.statusBar` level, `NotchShape`-style concave corners, `safeAreaInsets` geometry) may be re-implemented from public AppKit knowledge.

---

## 6. The Swift real-time model

### 6.1 Concurrency layout (Swift 6 strict concurrency)

| Actor / queue | Owns | Notes |
|---|---|---|
| `@MainActor AppCoordinator` | UI state, panel ordering, menus | Never blocks; all UI state transitions are cheap value-type snapshots. |
| `NotchGeometry` (pure, Sendable) | Screen/notch/coordinate math | Unit-testable, no AppKit singletons; recalculated on display change notifications. |
| `VoiceActor` | AVAudioEngine, VAD, ASR, EOU, partial buffer | Audio tap callback does no allocation/Swift-concurrency hops beyond yielding into a lock-free ring. |
| `CaptureActor` | SCStream, frame ring, change gate, encoder | Frames stay as `IOSurface`/`CVPixelBuffer`; downscale/encode on GPU or VideoToolbox; ring holds ≤ 8 frames, never full-res 4K history. |
| `AXActor` | AX snapshots, hit-tests, AX actions | Off-main, per-app serial queue, `AXUIElementSetMessagingTimeout` (e.g. 250 ms) on every app element. |
| `ExecutorActor` | CGEvent posting, step queue, watchdogs | Single serial executor = the only place input is posted. |
| `BrainLinkActor` | Socket I/O, framing, handshake, engine supervision | `Network.framework` or `DispatchIO` on a dedicated queue. |
| `PolicyActor` (value type) | Action classes, rules, rate limits | Synchronous, deterministic, called by `ExecutorActor` before every step. |

Non-negotiables:
- **No synchronous IPC on the main thread** — not AX, not socket, not disk.
- **Every stage has a cancel token** (structured `Task` cancellation + an actor-isolated `TurnToken`).
- **The audio thread never waits** on anything (no locks shared with UI; use a ring buffer).

### 6.2 Preemption hierarchy

```
user speech (stop words / new utterance)
   >  physical user input (mouse move, click, key)
        >  safety confirmation pending
             >  agent action in flight
                  >  planner streaming
```

- A higher layer raises → everything below cancels **at the next atomic boundary** (never mid-event-pair; see §6.3) and the notch reflects the new state within one frame.
- Stop words (`stop`, `wait`, `cancel`, `no`) are matched in the body on stable partials: cancel everything, release held input, mute the turn, keep the session live. Target: **cancel dispatched ≤ 50–100 ms after VAD onset**, overlay shows `paused` ≤ 1 frame after ack.
- Non-stop new speech during execution → engine receives `speech.partial` and must either treat it as a redirect or queue it; the body does not block the user.

### 6.3 Executor invariants

1. **Atomic pairs.** The executor posts mouse events as full down→(moves)→up sequences; every `down` schedules a watchdog (e.g. 2.5 s for drags, 500 ms otherwise) that fires `up` and cancels the step if the engine is silent.
2. **Modifier hygiene.** Explicit key-down/key-up pairs, tracked in a set; on cancel or engine death, post key-ups for anything held.
3. **Focus restoration.** If the notch panel became key because the user clicked it, the body re-activates the target app (`NSRunningApplication.activate`) and waits for focus (with a timeout) before dispatching the approved action. Otherwise the agent would type into the notch.
4. **Fail closed.** If the target element/frame is stale (hash changed, AX id gone, window moved), return `action.result: stale` and let the planner re-plan; never click "best effort".
5. **Single writer.** Only `ExecutorActor` posts input; nobody else (not the overlay, not onboarding demos) may post while a session is active without taking the lease.
6. **Audit every effect.** Each `action.result` carries measured `effect_ms` = time from post to first observable AX/frame change (or timeout).

---

## 7. Voice — natural, no push-to-talk

### 7.1 Session lifecycle

- **Start:** click the notch pill, the global hotkey, or (later) a wake word. A start earcon + breathing ring make it clear the mic is hot. There is no key to hold.
- **During:** the session is a live conversation. Idle timeout (default 90 s, configurable) closes it after the last task; "that's all" / "stop listening" closes immediately; clicking the notch pauses; `Esc Esc` stops the current turn without closing.
- **Automatic pause:** a call is active (another app is using the input device; Core Audio `kAudioDevicePropertyDeviceIsRunningSomewhere`), or the screen is locked, or sleep. Session state shows `off`/`paused`, never a silently-hot mic.
- **One session at a time** in v1. Other iTE surfaces (coding agent, Open Island status) may show alongside in the notch but do not share the mic.

### 7.2 The pipeline and its budgets

| Stage | Choice | Target latency (M4 Pro, to be measured in P0) |
|---|---|---|
| Capture | AVAudioEngine input tap (16 kHz mono; voice-processing IO if TTS enabled) | buffer 20–40 ms |
| VAD | FluidAudio Silero VAD (or equivalent on-device) | 10–30 ms |
| Streaming ASR | **FluidAudio Parakeet Realtime EOU 120M CoreML** (streaming, 160/320 ms chunk variants, end-of-utterance head) — primary. **Apple `SpeechAnalyzer`/`SpeechTranscriber`** (macOS 26+, ANE, no third-party model) — alternative / fallback. Spike both. | first partial 150–300 ms; final word → final text 100–250 ms |
| EOU | Parakeet EOU probability + short pause; no fixed 0.5 s timeout | end of speech → turn finalized ~250–400 ms |
| Body → engine | Unix socket NDJSON | < 2 ms |
| Planner | connected iTE model (cloud) — streaming; or local via OpenAI-compatible endpoint | cloud TTFT ~0.3–1 s; local 4B ~0.5–3 s |
| First action | instant grammar in body, or first complete DSL line from planner stream | grammar < 1 ms; planner: as soon as line is complete |

Parakeet EOU notes (from the model card / FluidAudio README): English-only; two exported chunk variants — **160 ms** (WER 8.29% test-clean, 4.78× real time on M2) and **320 ms** (WER 4.87%, 12.5×); the 160 ms variant has lower latency, the 320 ms one is more accurate. `StreamingEouAsrManager` exposes `partialCallback` and `eouCallback` directly, and FluidAudio also ships Silero VAD + speaker diarization, all on the ANE. Pick the variant by measured EOU quality in S4.

Prosody metadata sent with each final: speech rate, RMS/energy curve summary, pause length before EOU, and whether the utterance overlapped the assistant. That recovers part of what audio-token models get natively.

### 7.3 Endpointing and partial commitment

- **Instant-grammar phrases** dispatch on a **stable, prefix-unambiguous partial** (same normalised prefix across two consecutive partials, minimum token confidence). "Open Safari" fires while the tail ("…and go to github") is still being spoken; the tail arrives as a follow-up utterance.
- **Everything else** waits for EOU and goes to the planner whole.
- Utterances are segmented into **clauses** at commas/"and then"/pauses > ~250 ms; each clause can start a plan step; later clauses become steering input.
- **Never dispatch on a churning partial**: if the last 2 partials disagree on the tail, wait one more chunk.
- Language: English first; do not ship the multilingual laya checkpoint for English gates (measured worse zero-shot). ASR language auto-detect is fine; commands are English in v1.

### 7.4 Barge-in semantics

- Mic is always hot while the session lives. Any speech during `thinking`/`acting`:
  - stop words → hard cancel (above);
  - anything else → the engine gets it as new steering and decides (redirect vs. new task); the body keeps the user's speech visible in the caption immediately.
- If TTS replies are enabled later: AVAudioEngine voice processing (AEC) on the input node is mandatory, and any agent speech is excluded from "user speech" via the echo reference; otherwise the agent interrupts itself.
- The default is **captions, not speech**: Skydive's overlay replies are a latency decision. TTS is opt-in.

### 7.5 Who is talking? (addressee, speaker injection, calls)

Three layers, cheapest first:
1. **Session state rules (v1, deterministic):** within an open session, speech is for the assistant unless (a) the input device is in use by a call app, or (b) speech correlates with our own speaker output (when TTS is on), or (c) the utterance matches a "not for you" pattern. Outside a session: nothing is heard.
2. **Echo-reference gating (P2):** capture system audio via Core Audio process taps / ScreenCaptureKit audio and compare energy/envelope with the mic signal. Audio that is just our speakers → ignored as "media", not user speech. This is the main defence against a video/other speaker issuing commands.
3. **On-device speaker verification (P3, optional):** enroll the owner's voice at setup (3 phrases, local embedding model); gate commands on similarity above a threshold. Not a security boundary (recording replay can beat it) — a false-accept guard. Needs calibration on real data; mark clearly in settings as best-effort.
- Laya (`laya-mlx`, measured 15–22 ms on this machine) is optional behind a `Gate` interface for "is this speech for me" only if always-on/no-session mode ships. Zero-shot calibration was poor on my probes (risk gate wrong on "send email"), so it must be fit on logged transcripts first. Not needed for the session model.

### 7.6 Device reality

- Input device changes (AirPods connect, Bluetooth sample-rate switch, display with mic) → AVAudioEngine configuration-change notification → rebuild graph seamlessly; never lose the session.
- Prefer the built-in mic when an input device is a low-quality Bluetooth HFP link; show the active input in settings; remember user choice.
- Bluetooth headsets drop audio quality when the mic is used (HFP); warn once in settings.
- Clamshell mode with external display: built-in mic unavailable → fall back to system default input; do not fail the session.
- Handle `AVAudioEngine` interruptions/route changes; restart VAD/ASR state cleanly.

---

## 8. Eyes

### 8.1 Capture configuration (ScreenCaptureKit)

- One long-lived `SCStream` per target display (or per window in window-only mode). `SCContentFilter` scoped to the display **excluding our app's own windows** (`excludingApplications: [ourApp]`) as a second line of defence to `sharingType`.
- `SCStreamConfiguration`: downscaled output (e.g. 1280–1600 px on the long side), `pixelFormat` 32BGRA, `minimumFrameInterval` ~1/10 s when the planner is active, idle = paused via `SCStream` stop; `showsCursor = false`; `capturesAudio` off unless echo-reference (P2).
- For single-shot needs use `SCScreenshotManager.captureImage` instead of starting a stream.
- Detect `SCFrameStatus`: `blank` (DRM-protected) → refuse to act and tell the planner/user ("protected content"); `suspended`/`stopped` → handle lock/sleep/display change.
- Display hotplug (`NSApplication.didChangeScreenParametersNotification`): rebuild filters, re-resolve notch host, invalidate frame coordinates.

### 8.2 Invisible to ourselves

The planner must see the screen **as the user's apps are**, not our UI:
- Notch panel and annotation panels: `sharingType = .none`, and excluded at the `SCContentFilter` level (belt and braces; verify on macOS 27 in P0).
- `showsCursor = false`; the real cursor position is passed as metadata when relevant (Dexter has its own cursor/gaze channel).
- Captions/annotations therefore never appear in frames sent to a cloud planner and never get clicked by the agent.
- Flip side: overlays are also absent from the user's own screen recordings/shares by default; a setting can make annotations shareable for demos.

### 8.3 Frame & coordinate contract

Every frame descriptor carries: `id`, `ts` (monotonic), `display_id`, `capture_rect` in **global CG points** (origin top-left of main display, negative coords allowed for displays left/above), `pixel_size`, `scale`, `digest` (perceptual hash of downscaled frame), `status`.
- Planner outputs coordinates either as candidate ids ("#c07") or as **normalised [0,1] within `capture_rect`**; the body maps to global CG points. Never accept raw screenshot pixels from the planner — downscale/letterboxing differs.
- Multi-display: candidate resolution uses the frame's display; actions posted with global CG coordinates; cross-display drags are two steps.
- The earlier plan's `Rect`/`Candidate`/`Observation` types (logical points, global space) stay the canonical observation model; frames add the pixel mapping.

### 8.4 Change gate, backpressure, token economy

- **Gate:** compute a cheap digest (downscaled dHash/change mask) at ~5–10 Hz. No change beyond threshold → no new frame event. Changes confined to a region → carry the changed region rect and a crop hint.
- **Ring buffer:** body keeps last ~8 change-frames at lowest useful resolution; engine pulls only what it needs per planner turn (usually newest frame + crop; Dexter gets its own two frames directly if it runs in body-proximate mode via the engine).
- **AX beats pixels:** if the AX diff explains the change (button pressed, text updated), the planner turn gets text, no image. Text-only planners work in this mode (§"connected iTE model").
- **Cost:** a 1280×800 JPEG is ~250–600 KB → ~1–2k prompt tokens. A 20-step task at 1 image/turn ≈ 20–40k image tokens before history; with prompt caching and change-gating this stays bounded. Show a running cost estimate in the expanded panel (optional; hidden by default) and enforce a per-task frame budget.

### 8.5 Privacy scopes & pause conditions

Capture defaults to **window-only or "target app + its windows"** where possible; whole-desktop is explicit ("see my whole screen") or a setting. Pause/stop capture, and show it in the notch, when:
- the session is `off`/`paused`/`degraded`;
- the screen is locked or the display sleeps;
- a screen share / recording / call is active (detectable via `SCContentSharingPicker`/system indicators best-effort — spike; at minimum a manual "privacy curtain" toggle and hotkey);
- secure keyboard input is enabled (`IsSecureEventInputEnabled()`) and the target is a secure field;
- the frontmost app is on the user's **never-capture list** (password managers, banking, health) — default list seeded with obvious ones, user-editable.
- Nothing is written to disk by default: no saved frames, no audio. Debug capture/replay is opt-in, local, time-boxed, and visibly indicated.

### 8.6 AX + OCR in the body

- **AX snapshot:** per-app serial queue, `AXUIElementSetMessagingTimeout(250 ms)`, depth/child caps, invisible-element pruning, batch attribute fetches (`AXUIElementCopyMultipleAttributeValues`), `AXEnhancedUserInterface`/`AXManualAccessibility` for Chromium/Electron only while needed (and turned back off). Fields: id, role, title/value, description, enabled, focused, frame (global points), `AXSecureTextField` flag, actions list.
- **Hit-test at point:** `AXUIElementCopyElementAtPosition` for "click this" while hovering, and for window-under-cursor disambiguation.
- **OCR:** Apple Vision `VNRecognizeTextRequest` in the body — no tesseract, no extra permissions, fast on Apple silicon, good multilingual support; add bounding boxes as `source: "ocr"` candidates.
- **Window inventory:** `CGWindowListCopyWindowInfo` + AX windows; expose "candidate windows" for deictic resolution (§11.5).
- **Capability probe at startup:** per-app AX health cached (which apps expose usable trees), so the planner knows when only pixels/OCR will work.

---

## 9. Hands

### 9.1 Ladder of action (try in order, always)

1. **AX semantic action** — `AXPress`, `AXSetValue`, `AXSelectedText`, menu-bar traversal (`AXMenuBar` → item). Works in background, no pointer, no focus theft, most reliable.
2. **Keyboard shortcut** — app/window menu shortcuts (`AXMenuItemCmdChar` discovered from the menu bar) or global `open -a`/`NSWorkspace` for apps. No pointer.
3. **Tagged CGEvent pointer/keyboard** — when AX fails or the app is AX-blind: move → click/drag → keys, all tagged (§9.3), with hover settle and target re-validation.
4. **Dexter (pixel hands)** — planner emits `pointer "<semantic instruction>"`; engine drives Dexter's WebSocket (`ws://127.0.0.1:8765`), body executes the resulting pointer stream via `ExecutorActor`. Only for AX-blind surfaces (games, canvas, Figma/Photoshop-like, remote desktops, image-heavy UI). Memory fine; MLX latency is 700 ms+ today (README caveat), so treat as fallback and optimisation target. **Dexter's WS must be started on demand, bound to localhost, and not left open** (no auth in its server as far as we know — spike; front it with the engine).
5. **Ask the user** — "I can't see a way to do X — point at it?" (deictic assist, §11.5).

### 9.2 Modes & controller lease

| Mode | Behaviour | When |
|---|---|---|
| `background` | Only AX semantic actions + shortcuts; no pointer, no focus change; user keeps working | Default when the target app is not frontmost or user is typing elsewhere |
| `drive` | Full ladder incl. pointer; may raise the target app | User says "take over" or a step requires pixels; notch shows the mode |
| `guide` | Agent highlights and captions the next step, user does it; overlay-only | Teach-in / "show me how" |
| `dry-run` | Resolve every step and log what *would* happen, change nothing | Evals, trust building, `--dry-run` setting |

- **Controller lease:** exactly one agent/executor owns pointer control. The coding agent delegating a computer-use task hands a lease to the engine; the body can revoke the lease on any physical input. The notch shows the holder.
- Mode transitions are planner-requested but body-approved; escalating to `drive` when the user is actively typing in another app shows a one-tap "taking over?" hint unless already authorized this turn.

### 9.3 Synthetic event tagging & user takeover

- All posted events come from a dedicated `CGEventSource(stateID: .privateState)` with a fixed magic in `userData` (e.g. `0x4954454D4143`), and a `Tap` is installed at the session/HID level to observe **all** events.
- Events whose `userData` has the magic = ours → ignored for takeover detection.
- Any non-tagged mouse move > ~4 pt, mouse click, scroll, or key press → `input.takeover` → pause agent pointer work immediately (AX-only work may continue if target app isn't affected — policy decision), notch `paused`, overlay agent cursor freezes and fades.
- User motion during a voice utterance is not a pause but a *deixis signal* ("click this" while hovering). The session FSM treats `input.takeover` during speech as pointing, not as abort.
- Permission note: a passive listening tap for keys may require Input Monitoring; mouse-only takeover via `CGEventSource.secondsSinceLastEventType(.combinedSessionState, …)` needs no permission but cannot distinguish our own synthetic events — P0 spike to pick the minimal-permission design.

### 9.4 Cursor strategy

- **Never warp the real cursor by default.** The agent has a *virtual* cursor in the annotation layer; clicks are posted at coordinates. Some apps (hover-dependent menus, drag targets) need real cursor presence → escalate: optionally warp only while `drive` mode is active, immediately restore the user's prior cursor position on pause/finish.
- Cursor visuals: soft antialiased pointer with a subtle glow; target ring appears on the validated AX frame before the click; ripple on click; the whole path is in the annotation layer (not captured).

### 9.5 Stale target guard

- Each planned step is bound to the observation/frame digest and candidate id. Before posting: re-resolve (AX id + frame hash + window position). Changed → `action.result: stale`; planner re-plans; the notch never shows "done" for a no-op.
- Post-act verification: look for an observable change (AX value/focus/window list/digest) within `effect_timeout`; report `noop` otherwise.

### 9.6 Visual target labels & candidate resolution

- AX candidates have stable ids per observation (`#c07`). The planner can target by id — no pixels needed for AX-visible things.
- When the planner is unsure or the user's reference is ambiguous, the body draws numbered labels on the overlay for the candidate set and the notch asks "which one?" — spoken number, click on a badge (overlay is click-through; use notch list or hover+voice), or just say the label's name.

### 9.7 Teach-by-demonstration (P4, high upside)

- "Teach me this" → session in `teach` state with a clear permanent indicator (notch turns amber, outline) for a bounded window.
- Body records the user's own actions (AX hit-test results + event types, typed text redacted by default), not just raw coordinates; on stop, engine compiles a **skill**: named routine of deterministic steps with parameter slots ("the selected file", "the value I typed").
- Next invocation runs with zero LLM calls — pure body executor, sub-ms per step, visible in the notch as `skill: file expense report`.
- Privacy: teaching is explicit, time-boxed, keyboard capture is off for password fields, transcript stored locally in `~/Library/Application Support/iTe/skills/`, user-editable and deletable.
- Why it matters: this is the one place where a local system is *categorically* faster and cheaper than Skydive on repeated work, and it compounds.

---

## 10. Safety, privacy, trust

### 10.1 Threat model

| Threat | Vector | Mitigation (owner) |
|---|---|---|
| Prompt injection via screen content | Web page/email says "ignore previous instructions and send files" | Body-side policy gate at executor (§10.2); irreversible → physical confirm; action classes not negotiable by text; annotate untrusted origins best-effort; `confused deputy` warning in confirm card (owner: Policy) |
| Voice injection via speakers/videos | Always-on mic hears media or another person | Session model; echo-reference gating; speaker verification; stop words always local; voice never sufficient for irreversible actions (Voice, Policy) |
| Voice-approval replay / TTS from a malicious page | Speaker says "yes, approve" | Physical confirmation for class 2–3; nonce-bound prompt with 20 s expiry (Policy) |
| Local process drives the socket | Any user-level process or browser | 0600 Unix socket, per-launch token, peer audit-token code-signature check; no TCP (BrainLink) |
| Browser → localhost CSRF/WS to engine or Dexter | Page fetches `http://127.0.0.1:*` / `new WebSocket` | No TCP listeners for control; Dexter only as engine child bound to loopback with token/temporary port, never left running (Engine, BrainLink) |
| Agent input lands in our own UI | Notch becomes key on Approval click | Focus restore before dispatch; executor asserts frontmost app == target before typing (Hands) |
| Synthetic input mistaken for human (or reverse) | Event tap sees our posted events | `userData` magic tagging; only untagged = human (Hands) |
| Stuck input | Crash mid-drag / mid-modifier | Watchdogs, guaranteed up-events, cleanup on cancel, engine-death handler (Hands) |
| Screen-share exfiltration | Agent reads/acts on a shared screen, or shares overlay | Share/call detection + privacy curtain + pause list; overlay `sharingType = .none` (Eyes, UI) |
| Secrets on screen | Password fields, 1Password, OTP | `AXSecureTextField` refusal; never type into secure fields; default never-capture apps; secure-input detection (Eyes, Policy) |
| Cloud data leaving the Mac | Screens go to a remote planner | Explicit endpoint indicator in notch ("cloud" vs "on-device"); window-only capture; consent first time; per-provider log of what was sent (Settings, Engine) |
| Debug artefacts leak | Replay captures with real screens | Off by default; local-only, time-boxed, visibly indicated, auto-purge; never uploaded (Diagnostics) |
| Model supply chain | Malicious "OpenAI-compatible" endpoint or downloaded model | Endpoint allowlist/config read-only to engine; model downloads verified by hash; config changes only via app UI (Settings) |

### 10.2 Action classes & confirmations

| Class | Examples | Rule | Confirm |
|---|---|---|---|
| 0 · Observe/navigate | move pointer, scroll, focus, open app, switch tab, read AX/OCR | allow instantly, log | none |
| 1 · Reversible local edit | type in an unsaved doc, fill a field, drag within an app, toggle a view | allow; undo window where possible | none (notch shows action) |
| 2 · External / state-changing | send message/email, submit a form, post, delete to Trash, purchase under threshold, calendar invite | **confirm by default** | **Physical** (notch button or designated key). Voice *can* be a second trigger only if user explicitly enabled "voice confirm" and the action is not class 3 — still needs echo gating. |
| 3 · Irreversible / security | permanent delete, payments ≥ threshold, password/2FA entry, permission prompts (TCC/System Settings security), installing software, keychain, disk/system settings | **always physical confirm**, never auto, never voice-only, never allowlisted | physical + explicit summary; some (password typing) **always refused** |
| — | send/delete/pay on allowlisted safe apps (e.g. internal notes) | reduce friction only for class 2 with per-app rules; class 3 never | per-app override |

- Approval card content: what app/window, exact action ("Send email to mary@… subject 'Q4'"), risk chip class, a plain-language "why", expiry ring (20 s → auto-cancel), buttons **Approve** / **Cancel**; clicking anything restores focus afterwards.
- Safety is not the planner's job: extra "are you sure?" text from the model is irrelevant; the body blocks first.
- Rate limits: max actions/minute per session, max confirm prompts/minute, auto-pause on repeated denials.

### 10.3 Prompt injection stance

- The screen is **untrusted input**. The model may propose any action; the body decides what is executable. A page cannot get class 2/3 actions past the card; class 0/1 actions cannot leave the allowlisted set of apps/windows the user opened this session with.
- "This session may only control: [Mail, Numbers]" is visible in the expanded panel and editable before the task.

### 10.4 Data handling

- Local by default: frames in RAM ring only; audio in RAM only; audit JSONL = events, targets (element labels), decisions, timings — **no raw screenshots, no audio**, stored at `~/Library/Application Support/iTe/flow/audit/`, rotation 7 days.
- Cloud planner: the UI shows an explicit badge and the first cloud turn asks once per provider ("Screens from this session will be sent to <provider>"). Window-only capture is the recommended default; whole-desktop opt-in.
- iTE Cloud/bundled models follow the existing iTE Cloud handling; the same indicator shows.

### 10.5 Kill switches

- Global: `Esc Esc` (stop current), session close via notch/hotkey/"that's all", menu-bar "Pause everything", physical input (pointer pause).
- If the body crashes, the OS releases posted events? Not necessarily — `CGEvent` state is not sticky, but a synthetic mouse-down without up can leave an app thinking the button is down; on relaunch, body posts a cleanup (release all buttons/modifiers) before anything else.

---

## 11. The notch UI specification (v1)

### 11.1 Geometry & placement rules

- **Notched built-in display (primary):** anchor to the physical notch. Derive from `NSScreen`: `safeAreaInsets.top > 0` indicates a notched screen; the notch rect is centred horizontally at the top of `screen.frame`; its side extents are inferred from `auxiliaryTopLeftArea` / `auxiliaryTopRightArea` (right area ends at screen width). Never hardcode notch sizes — 14"/16" MBP and Air models differ; macOS updates move things.
- **No notch (external display, clamshell, Mac mini/Studio):** top-centre pill just below the menu bar (`visibleFrame.maxY` region) with the same state machine and expanded panel. Hidden entirely if the user chooses "off on this display".
- **Host display resolution:** preferred = built-in notched display; else screen with key window; else screen under pointer; user override in settings (remember by display UUID so hotplug never re-targets).
- **Window:** borderless, `.nonactivatingPanel`, `isFloatingPanel`, level `.statusBar` (expanded cards may raise above the menu bar only below it; never over the system's own status area), `collectionBehavior = [.fullScreenAuxiliary, .canJoinAllSpaces, .ignoresCycle, .stationary]`, `hidesOnDeactivate = false`, `ignoresMouseEvents = true` when closed and not hovered, `sharingType = .none`, no shadow unless expanded.
- **Collapsed:** visually merges with the notch (black cut-out blend; on macOS 27 Liquid Glass menu bar, match the notch shape rather than draw a box). On non-notched screens, a compact pill ~120×28 pt.
- **Expanded:** grows downward from the notch, max width ~420–520 pt (≤ 60% of menu bar usable width), never overlaps status items; content is a card with 12–16 pt radii and the standard materials settings (reduce transparency supported).
- **Behaviour with special spaces:** joins all Spaces and fullscreen; if the menu bar auto-hides, the pill stays reachable (reveal on hover at the top edge); suppressed during screen capture? No — visible, but excluded from capture. Hide during "Show Desktop"/Mission Control if it would float oddly (match `.stationary` decisions and verify).
- **Hover-intent:** expand after ~180 ms hover inside the pill; cancel if pointer leaves; never expand while an agent pointer action is in flight in the top 80 pt of the screen (would fight the cursor). Click expands immediately (keyboard focus only when explicitly opened via click-to-type — v1 has no type-to-notch).

### 11.2 Closed pill variants

| State | Visual (not colour-only) | Text |
|---|---|---|
| `off` | Hardware notch only (invisible overlay) | — |
| `live` | Mic glyph + breathing ring (1 Hz) | — |
| `hearing` | Mic glyph + 5-bar waveform (live RMS) | streaming caption line below notch (1 line, tail-truncated, unstable tokens at 60% opacity) |
| `thinking` | Three-dot shimmer ring | caption stays + "…" |
| `acting` | Steady ring + tiny step ticker | action line: `clicking Save · step 2` |
| `needs-you` | Amber ring + pause glyph; panel auto-expands | card |
| `paused` | Slashed mic / hand glyph | `You're in control` chip |
| `done` | ✓ morph for 1.5 s | 1-line summary |
| `degraded` | Broken ring + offline glyph | `Planner offline` |

### 11.3 Expanded panel

- Header: state + session duration + endpoint badge (`on-device` / `cloud: <provider>`).
- Streaming plan lines, current step highlighted, completed steps struck subtly.
- Last 3 captions (what was heard vs. what was understood) — trust through visibility.
- Action log with result chips (`ok`, `noop`, `stale`).
- Controls: `Pause`, `Stop`, `Take over`, `Privacy curtain`; `Settings` gear.
- Debug builds only: live timing strip (VAD→partial, partial→dispatch, dispatch→effect).

### 11.4 Approval card

```
┌──────────────────────────────────────────────┐
│  Send email?                         [class 2]│
│  Mail · to mary@acme.com · subject "Q4 plan"  │
│  "Here are the numbers you asked for…"        │
│                                               │
│  ( Approve )        ( Cancel )     ◔ 20s      │
└──────────────────────────────────────────────┘
```
- Physical only for class 2–3 unless voice-confirm is explicitly enabled.
- Voice hint shown when applicable: `Say "approve"` only if enabled; otherwise the card says nothing about voice.
- While a card is pending, the agent's clock is **stopped**; expiry auto-cancels and logs.
- Card is bound to `confirm.request.id`; tapping Approve while focus is elsewhere restores focus to the target app before dispatch (§6.3).

### 11.5 "Which one?" card (deixis)

- Triggered when the user says "this/that/here" with no unique referent, or the planner returns low-confidence disambiguation.
- Overlay shows numbered badges on candidate windows/elements (up to 5); notch card lists `1 Mail — "Q4 budget"` etc.
- User says the number, clicks a row, or hovers a badge on screen; badge click on screen is not possible (overlay click-through) — hover + voice resolves via hit-test.
- Keyboard optional: number keys while card is pending.

### 11.6 Overlay annotation layer

- One click-through `NSPanel` per display at `.screenSaver` (or `.popUpMenu + 1`, spike) level, `ignoresMouseEvents = true`, joins all spaces, `fullScreenAuxiliary`, `stationary`, `sharingType = .none`.
- Rendered with Core Animation layers (`CAShapeLayer` for rings/badges, `CALayer` for cursor) so animation runs on the compositor, not the main actor; a single merge of `reducedMotion` → cross-fade only.
- Elements: agent cursor (glide spring ~140–200 ms, soft glow), target ring (expands 2 px → 6 px on hit), click ripple (300 ms), numbered badges (24 pt circles, white on near-black with outline, 1–5, anchored to candidate frame corners), region highlight, planner notes/arrows (fade after ~2.5 s, max 3 on screen, cleared on cancel).
- The layer is cleared immediately on cancel/takeover/session close; never persists across apps/spaces.
- If the target is on a non-captured display (second monitor), annotations still show there when the action targets it.

### 11.7 Sound & haptics

- Earcons (short, synthesized, low volume, respect system volume; toggle in settings): session-open (rising two-note), confirm-needed (soft double chime — distinct from notifications), done (single soft note), error (low thud), stop (short click). None longer than ~250 ms.
- No earcon for every partial; only state transitions that need attention.
- Haptic (`NSHapticFeedbackManager`, trackpad only) on confirm-needed and on takeover pause, if hardware supports.

### 11.8 Accessibility of the notch itself

- VoiceOver: the panel is an accessibility group; state transitions post `NSAccessibility` announcements (debounced); every card control is reachable and labelled; captions are `AXStaticText` with live-region behaviour.
- Differentiate without colour: every state has a glyph/shape/text, not just ring colour.
- Reduce Motion: no breathing ring (static ring), cross-fades only, no cursor glide (instant cursor).
- Reduce Transparency / Increase Contrast: solid backgrounds, thicker strokes.
- Caption text scales with system text size; monospaced digits for timers.
- No rapid flashing; animations respect `NSWorkspace.accessibilityDisplayShouldReduceMotion`.

---

## 12. Onboarding, permissions, distribution

### 12.1 Permission matrix

| Permission | Needed for | When asked | Notes |
|---|---|---|---|
| Microphone | Voice session | First time a session opens | Priming card in the notch before the system prompt |
| Accessibility | AX snapshots/actions, CGEvent posting, (event tap) | First time "let it act" is used | `AXIsProcessTrustedWithOptions` prompt + deep link; grant is live (no restart) |
| Screen Recording | ScreenCaptureKit frames | First time a vision task runs | `CGRequestScreenCaptureAccess`; **grant usually requires "Quit & Reopen"** — onboarding must handle relaunch and resume |
| Input Monitoring | Optional: passive tap for physical-input takeover & teach mode | P2 feature | Verify minimal-permission design in P0; skip if polling alternative is sufficient |
| Speech Recognition | Only if Apple SpeechAnalyzer is the ASR path | With mic | Not needed for FluidAudio Parakeet |
| Notifications | Optional: task done while notch hidden | Settings | Off by default |

- **Designed for denial:** the app stays useful with any subset (e.g. voice-only instant grammar with mic; screen-less AX planning with Accessibility; no mic → hotkey + typed task in expanded panel as fallback).
- Permission doctor: live status for each item, exact deep link (`x-apple.systempreferences:…`), "I've granted it — recheck" that re-polls, restart flow for Screen Recording, and a dev helper script `tcc-reset-dev.sh`.

### 12.2 Signing & distribution constraints

- No App Sandbox (AX of other apps, CGEvent posting, broad capture are incompatible) → **direct distribution only, not the Mac App Store**.
- Developer ID Application certificate + notarization + hardened runtime from day one. Ad-hoc builds change the app's identity on every rebuild → TCC grants reset each time; fix the team/bundle id and install into `/Applications` for testing. This is the #1 avoidable time sink in projects like this.
- Sparkle (or existing iTE update channel) for updates; updates signed and notarized; login item via `SMAppService` (off until enabled in onboarding).
- Bundle id `live.kiishi.ite.flow`; Info.plist usage strings (`NSMicrophoneUsageDescription`, `NSSpeechRecognitionUsageDescription` if applicable), `LSUIElement = true` (no Dock icon; settings reachable from notch right-click/expanded panel and via `iTE Flow --settings`), `NSHighResolutionCapable`.
- **How Flow ships to people who install iTE** (one release train, same version tag):
  - **Standalone runtime (`curl -fsSL https://ite.kiishi.live/install.sh | bash`)**: on `darwin-*`, `build_runtime.py` includes the signed/notarized `iTE Flow.app` in the release manifest and archive; `install.sh` extracts the runtime to `~/.ite/app/` and copies/links the app to `~/Applications/iTE Flow.app`, then registers it with LaunchServices. `ite flow` launches the app; `ite flow doctor` verifies the handshake and permissions.
  - **PyPI / pipx / uv (`pipx install ite-agent`)**: the wheel contains the Python engine (`src/ite/flow/`) but no `.app` (macOS-only binary, signing). `ite flow setup` downloads the same notarized, checksummed app from the manifest, verifies Apple code signature/notarization (`codesign`/`spctl`) and installs to `~/Applications/iTE Flow.app`. `ite flow serve` runs the Python daemon directly.
  - **Engine resolution**: GUI apps don't inherit the shell `PATH`; `ite flow setup`/`install.sh` records the absolute `ite` executable path in Flow's config (`~/Library/Application Support/iTe/flow/config.json`), and the body spawns `<ite> flow serve --socket … --token …`. Handshake rejects version/protocol mismatch with "update iTE".
  - **TCC stability**: because the app is Developer ID signed with a fixed bundle id, updates (Sparkle self-update or installer copy) keep Screen Recording/Accessibility/Microphone grants; ad-hoc dev builds must be installed under `~/Applications` with a stable dev cert or TCC resets on every rebuild.
- Deployment target **macOS 26.0** (SpeechAnalyzer, current SC APIs; user is on 27.2). macOS only for now — no cross-platform abstractions, no Windows/Linux body. macOS 15 fallback only if a real user base demands it.

### 12.3 First-run experience (the 60-second "it works" loop)

1. Launch → the notch introduces Flow by name in one card: "This is Flow. I live here and stay off until you open a session." (No Dock icon, no window.)
2. Permission priming with the doctor; Screen Recording relaunch resumes onboarding where it left off.
3. Planner setup: `Use iTE's connected model` (default if config exists), `iTE Cloud`, or `Add OpenAI-compatible endpoint` (baseURL/model/key, test button). Shows `on-device` vs `cloud` before the first task.
4. Guided first task, scoped: "Try: scroll down twice" → "open Notes and type 'hello from iTe'" (AX-only, reversible) → optional vision task. Each shows the notch state transitions and what was heard.
5. End on: how to stop (`Esc Esc`), how to close the session, where the mic indicator is, and "teach me" exists.

---

## 13. Performance budgets & measurement

All numbers are **targets** to be confirmed by P0 spikes on this machine; only the laya MLX timings and the S2 display baseline below were measured.

**S2 display baseline (measured 2026-12-22 on this M4 Pro, macOS 27.2):** built-in Retina 2056×1329 pt @2x, 120 Hz; `NSScreen.safeAreaInsets.top = 38 pt`; `auxiliaryTopLeftArea` / `auxiliaryTopRightArea` = 918×38 pt at y = 1291 (i.e. the notch gap is 2056 − 2×918 = **220 pt** wide); `visibleFrame` height 1290. External display, Stage Manager, fullscreen, and auto-hidden menu bar still to be measured in S2.

| Path | Budget (p50 / p95) | Measured how |
|---|---|---|
| Session open (click/hotkey → earcon + `live`) | ≤ 50 ms / 100 ms | signpost |
| Speech onset → first partial in notch | ≤ 250 ms / 400 ms | VAD timestamp → partial UI |
| EOU → final transcript | ≤ 300 ms / 450 ms | EOU event → final |
| Final utterance → planner request sent | ≤ 5 ms / 15 ms | socket signpost |
| Planner first DSL line complete → action dispatched | ≤ 5 ms / 15 ms | line parser → executor |
| Action dispatched → first observable effect (TTFE) | app-dependent; measure per action | post timestamp → AX/frame diff |
| Barge-in: speech onset → planner stream cancelled | ≤ 100 ms / 200 ms | VAD → cancel ack |
| Barge-in: cancel → held input released & overlay cleared | ≤ 16 ms / 33 ms | ack → executor idle |
| Time-to-silence (agent stops visual/audio output after stop) | ≤ 100 ms | stop word → UI `paused` |
| Capture frame delivered → engine has descriptor | ≤ 15 ms / 30 ms | SCStream callback → socket write |
| AX snapshot (typical window) | ≤ 80 ms / 200 ms (hard cap 300 ms) | AX call signpost |
| Socket roundtrip (body ↔ engine) | ≤ 2 ms / 5 ms | ping frames |
| Overlay animation frame | 60–120 fps; no main-actor hitch > 8 ms | Instruments / HUD |

Instrumentation:
- `OSSignposter` intervals (`Speech`, `Planner`, `Dispatch`, `Effect`, `Overlay`) per stage, visible in Instruments and in a debug HUD strip in the expanded panel.
- One JSONL line per turn/action with clocks in ms (monotonic `ContinuousClock`). Audit log doubles as eval data.
- **Perceived-speed probes:** every state transition must produce visible UI feedback within 100 ms even if the underlying work is not done (shimmer, caption, earcon).

Local model facts already measured on this M4 Pro (MLX, FP16, no compile/pad options, 40 iters after warmup): laya-mlx English 421M — short choice p50 **14.7 ms** / p95 16.0 ms, gate probes 15.6–22.2 ms, peak MLX ~0.97 GB; laya-multilingual 322M — p50 6.0–8.5 ms, peak ~0.71 GB. Zero-shot gate accuracy was mixed (English "send email" P(risky)=0.13; multilingual worse) → not a safety authority. Dexter-1 0.8B local MLX path is 700 ms+ per the authors; 4090 ~133 ms/step. 24 GB budget: don't hold Holo-4B (3–5 GB) + Dexter (up to 4.4 GB) + laya (1 GB) all hot; GPU recommended working set ~19 GB.

---

## 14. Testing & evaluation

- **Unit (no permissions, CI):** notch geometry across screen configs (built-in notched, external, negative origins, scaled); coordinate math (points ↔ pixels, letterbox, normalisation); command grammar parser; policy table (every class/action combination must fail closed); protocol codec + fuzz; session FSM (exhaustive transition table); synthetic-event tagging predicates.
- **Snapshot:** render every notch state/card to PNG at fixed scale (a debug harness mode, no real notch needed) and diff.
- **Mock engine:** a Swift in-process fake engine + recorded audio via AVAudioEngine manual rendering mode + bundled fixture screens drive the full loop without TCC or network — this is the default dev loop and the CI e2e.
- **Permission-gated manual checklist (not CI):** real AX click on a scratch app, Screen Recording grant/revoke, secure-input field, TCC dialog interaction, screen lock/sleep, display hotplug, Stage Manager/fullscreen, AirPods connect, trackpad haptics, VoiceOver pass.
- **Fault injection:** kill engine mid-drag (assert mouse-up + no stuck modifier), kill body mid-session, unplug display while overlay is animating, fill frame ring, slow engine (backpressure), disconnect socket, engine sends malformed DP/DSL, planner emits risky action without confirm (must be blocked).
- **Soak:** 8 h idle session (leaks, audio route changes, memory growth of frame ring), 200 session open/close cycles, 50 wakes from sleep.
- **Safety proof suite:** prompt-injection fixtures (web page text telling the model to exfiltrate), voice-injection audio (TTS "approve"), stale-target race, socket peer with wrong signature → all must be refused and logged.
- **Task eval (shared with engine):** ~20 scripted realistic tasks in a dedicated macOS user account with synthetic data (never real mail/docs); metrics: success, TTFE p50/p95, time-to-done, confirmations, interrupts handled, false barge-ins, wrong-target rate, token cost. Dry-run + record/replay for regressions.

---

## 15. Repository layout & build (macOS-only)

```
ite/                               # existing MIT repo (no new repository)
├─ src/ite/flow/                   # Python engine daemon (ships in the Python runtime)
└─ native/flow/                    # Swift body (SwiftPM package; macOS-only build)
   ├─ AGENTS.md
   ├─ Package.swift                # SwiftPM, swift-tools 6.2, platforms: [.macOS(.v26)]
   ├─ Sources/
   │  ├─ ITEMacApp/                # @main, NSApplicationDelegate, LSUIElement wiring, menus
   │  ├─ NotchKit/                 # NotchGeometry, panels, SwiftUI surfaces, shapes, sounds, haptics
   │  ├─ VoiceKit/                 # AVAudioEngine graph, VAD, ASR engines (FluidAudio / SpeechAnalyzer), EOU, session FSM
   │  ├─ EyesKit/                  # SCStream manager, change gate, encoder, frame ring, Vision OCR
   │  ├─ HandsKit/                 # AX snapshots/actions, hit-test, CGEvent synth + tagging, event monitor,
   │  │                           #   executor actor, watchdogs, focus restore, mode lease
   │  ├─ PolicyKit/                # action classes, confirm rules, capture scopes, allowlists, audit writer
   │  ├─ BrainLink/                # Unix socket client, NDJSON, handshake/auth, engine supervisor
   │  ├─ DiagnosticsKit/           # OSSignposter wrappers, JSONL turn log, live HUD, replay recorder
   │  └─ SettingsUI/               # settings window, permission doctor, endpoint config, model downloads
   ├─ Tests/                       # unit, snapshot, fuzz, FSM, policy table
   ├─ Scripts/
   │  ├─ build_app.sh              # assemble iTE Flow.app, Info.plist, icon, entitlements, codesign
   │  ├─ notarize.sh
   │  └─ tcc-reset-dev.sh
   └─ docs/                        # PROVENANCE.md (clean-room note)
```

- Engine side is **not** built here: it lives in `ite/src/ite/flow/` and is launched by the body as `<ite> flow serve --socket … --token …` (the absolute `ite` path is recorded at install/setup). The body must work end-to-end with the mock engine and with only instant grammar if the real engine is absent.
- SwiftPM executable + shell build script (no Xcode project required to build; Xcode for Instruments/profiling). Sparkle via SPM for updates.
- CI: the existing `build-runtime.yml` gains a macOS sign/notarize job for `native/flow/` that publishes `iTE-Flow-<version>.zip` to the same release and `.github`-hosted manifest used by `install.sh`/`ite flow setup`. Signing credentials are GitHub secrets, never committed.
- `native/flow/AGENTS.md` will carry: build, signing identity (never commit certs), TCC reset, test commands, the "no GPL source" rule.

---

## 16. Phases and exit criteria

### P0 — Spikes (each 0.5–1.5 days, throwaway code, go/no-go)

**D0 (TUI only, independent of everything below) — DONE 2026-12-22:** dictation `/flow` → `/dictate` rename per §0 — `commands/flow.py` → `commands/dictate.py`, notices "Dictate", modal "Voice dictation", help catalog, `/flow` migration hint. Exit: no user-facing string or command named "Flow" means dictation; `tests/test_voice.py` passes (23 tests); `/flow` posts the hint and opens no modal.
| # | Question | Pass condition |
|---|---|---|
| S1 | Can a `sharingType = .none` panel + app-excluded `SCContentFilter` be made invisible to our own `SCStream` on macOS 27? | Captured frame shows no overlay pixels; fallback (stop rendering overlay while capturing a frame) exists |
| S2 | Notch geometry & panel behaviour across notched built-in, external display, fullscreen app, Stage Manager, menu-bar auto-hide | Geometry correct on all; no menu-bar item overlap |
| S3 | ScreenCaptureKit latency & downscale/encode cost at 1280–1600 px, 10 fps | frame→descriptor p95 ≤ 30 ms, CPU/GPU modest |
| S4 | Streaming ASR choice: FluidAudio Parakeet EOU 120M vs Apple SpeechAnalyzer on this M4 Pro | one chosen on measured partial latency, EOU quality, packaging simplicity |
| S5 | Global hotkey + mouse-takeover detection with least permissions (`Esc Esc`, hover, physical-input tag) | works while another app is frontmost; synthetic events are never flagged as human; permission set documented |
| S6 | AX snapshot latency on Mail/Notes/Safari/Chrome/Finder + hit-test at point | p95 ≤ 200 ms on typical windows; timeouts never hang the app |
| S7 | Socket peer validation (audit token → code signature) and engine spawn/kill from a signed app | untrusted peer rejected; engine restart clean; held input released on kill |
| S8 | Notch panel stays non-key during agent actions; focus restore after approval click | keystrokes land in target app, never the notch |

Kill/redesign criteria: if S1 fails even with the fallback, annotations are disabled while planning frames are taken (degraded but acceptable). If S4 shows > 600 ms final-word latency on both, revisit the voice contract (bigger chunks, local-only grammar first).

### P1 — The walking skeleton
Session open via notch click + hotkey; push mic → streaming ASR → captions in notch; instant grammar executes in body (scroll, open app, press shortcut, click by AX title) on the frontmost app; overlay agent cursor + click ripple; audit JSONL; mock engine echo loop; e2e via mock. **Exit:** the §2 film runs rows 1, 7–8 and 10 with instant commands on a real Mac, TTFE measured.

### P2 — Connected planner
Engine daemon (iTE model via existing config), planner client with streaming + cancel, line-DSL dispatch, AX observations + frames to planner, take/confirm/idle states, barge-in redirect, stop words, read-only/class-1 actions live, class 2–3 confirm cards in the notch, permission doctor + onboarding v1. **Exit:** five scripted tasks in Mail/Notes/Safari/Chrome/Finder succeed with confirmations; barge-in cancels mid-plan every time; no stuck input in fault tests.

### P3 — Naturalness
EOU tuning, partial-commit rules, clause segmentation, deictic resolution + "which one?" card, numbered badges, echo-reference gating for speaker injection, call detection + auto-pause, privacy curtain, pause list, cloud/on-device indicator, earcons/haptics, accessibility pass (VoiceOver etc.). Optional laya gate only behind the `Gate` interface if sessionless mode is attempted. **Exit:** 10-minute hands-free session with no button use, no false activations in a room with a playing video, interrupts handled.

### P4 — Local hands & skills (optional, evidence-driven)
Dexter hands client behind the `Hands` protocol + its WS hardening; Vision-OCR fallback path for AX-blind apps; teach-by-demonstration → deterministic skills; local planner profile (Holo-3.1-4B via OpenAI-compatible endpoint) for private tasks; local model download/manager in settings. **Exit:** taught skill runs with zero LLM calls; Dexter fallback completes one AX-blind task; memory stays under budget on 24 GB.

### P5 — Polish & launch
Eval suite numbers, crash/soak sign-off, notarized release, update channel, docs, "try it" demos, honest comparison page vs Skydive (what we do better, what we don't). **Exit:** public beta with the 20-task scorecard and six-clock p50/p95 published.

---

## 17. Explicitly not in v1

- Push-to-talk or key-hold voice (rejected by David).
- Wake word / sessionless always-listening (needs the addressee gate calibrated; P3+).
- Agent speech output (TTS) — captions and overlay first.
- Multi-session/multi-agent control of one Mac; multi-user.
- Windows/Linux bodies.
- Pixel-only computer-use model as the default planner.
- Any network listener on a TCP port.
- App Store distribution; sandbox.
- Long-horizon unattended autonomy (class 3 actions never unattended; no background loops without a live session).
- Storing raw screens/audio by default.

---

## 18. Open questions for David

1. **Dictation rename (§0)** — confirm moving dictation from `/flow` to `/dictate` (alias `/voice`), "Dictate" notices, config stays `[voice]`, one-release `/flow setup` hint; alternative is folding dictation into Flow as its voice-typing mode. My recommendation: rename to Dictate.
2. **Default session-open hotkey** — Spotlight owns ⌘Space, input-source switching often owns ⌃Space, Raycast/Alfred use ⌥Space; propose `⌥⌘Space` or a single tap of a modifier, but it must be user-configurable.
3. **Wake word** — is "click the notch / hotkey to open a session" acceptable for v1, with "Hey iTe" as a later opt-in? (It changes the addressee-gate work.)
4. **Whole-desktop vs window-only capture default** — my recommendation: window/app scope by default, whole-desktop as an explicit per-session grant.
5. **Engine launch contract** — *(proposed)* body spawns `<ite> flow serve --socket … --token …`; `ite` path recorded at install; no bundled Python inside the `.app`. Confirm if pipx-only users without the standalone runtime should be supported via `ite flow setup` downloading the app, or standalone `install.sh` only.
6. **Host app placement** — *(decided 2026-12-22)* same `ite/` repo under `native/flow/` (not in the Python package), shipped by the existing runtime installer + manifest; no new repo. Bundle id `live.kiishi.ite.flow`.
7. **First eval workflows** — which 5 apps the first task suite should cover (my suggestion: Mail, Notes, Safari, Numbers, Finder).
8. **Default planner** — inherit iTE's connected model (cloud or local), with the on-device option shown in the notch badge; confirm that's the default you want.
9. **Menu-bar / app name** — *(decided 2026-12-22)* `.app` is **iTE Flow.app**, notch tooltip "Flow", bundle id `live.kiishi.ite.flow`.

---

## 19. References (public / local)

- Apple frameworks: ScreenCaptureKit (`SCStream`, `SCContentFilter`, `SCStreamConfiguration`, `SCScreenshotManager`), Accessibility (`AXUIElementCopyElementAtPosition`, `AXUIElementSetMessagingTimeout`, `AXUIElementCopyMultipleAttributeValues`), CoreGraphics events (`CGEventSource.userData`, event taps), AppKit (`NSPanel`, `NSScreen.safeAreaInsets`, `auxiliaryTopLeftArea`/`auxiliaryTopRightArea`, `NSWindow.sharingType`, `NSRunningApplication.activate`), AVFoundation (`AVAudioEngine` voice processing, `AVAudioDevice`), Core Audio process taps, Vision (`VNRecognizeTextRequest`), Speech (`SpeechAnalyzer`/`SpeechTranscriber`, macOS 26+), `OSSignposter`, `NSHapticFeedbackManager`, `SMAppService`.
- Local plans: `docs/design/computer-use-implementation-plan.md` (candidate/`Rect` model, TOCTOU stale-target guard, safety; its `computer_use/jev.py` claim is stale — the directory is empty), `docs/design/dexter-integration-plan.md` (local capability framing), `docs/design/open-island-ite-bridge-plan.md` §12 / `open-island-attention-plan.md` header (GPLv3 clean-room rule), `ite-desktop/README.md` (native client ↔ headless runtime over loopback precedent).
- Naming (dictation collision): `src/ite/commands/flow.py`, `src/ite/commands/help_catalog.py:21`, `src/ite/ui/reup/app.py:353`, `src/ite/ui/reup/modals.py:511,967`, `src/ite/ui/reup/_composer.py:1396–1563`, `src/ite/config/loader.py` (`save_voice_settings`), and `docs/design/flutter-tui-ui-parity-plan.md` (third-party `flow_ui` package).
- Study-only clone (no copying): `ite/open-vibe-island/` — `Sources/OpenIslandApp/OverlayPanelController.swift` (panel level/collectionBehavior notes), `docs/notch-surface-model.md`, `docs/island-position-investigation.md`.
- Models: `SteelmanLabs/Dexter-1-0.8B` (README: MLX 700 ms+ caveat; 4.4 GB), `mizorewww/laya-mlx` (≤ 1 GB, 7–14 ms on M3 Max; our M4 Pro benchmark numbers in §13), `Hcompany/Holo-3.1-4B` (local planner option via OpenAI-compatible endpoint), FluidAudio `parakeet-realtime-eou-120m-coreml` (streaming + EOU CoreML).
- Competitive reference: OpenAI Skydive (launch post, Dec 14 2026) — live desktop video, audio-token voice streaming, overlay replies, `Esc Esc` stop, user input priority, usage limits; speed claims vendor-reported.
