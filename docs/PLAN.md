# AW2 emulator-backed multiplayer platform

## Goal and initial scope

Build a server-authoritative Advance Wars 2 platform that humans and AI agents can play through the same Python API. One mGBA process runs the authoritative game; AW2 remains responsible for rules, combat resolution, randomness, and victory conditions.

The first playable release targets local Linux development with one active match, two trusted external players, one built-in Versus map, fixed COs, and fog disabled. Both armies are externally controlled. Human players use Python scripts or an interactive Python session until a frontend is developed.

This document defines future implementation work. Creating this plan does not include implementing the milestones below.

## Technology and system architecture

- **Nix flakes:** pin development/build dependencies, mGBA source, and reproducible commands.
- **Python:** emulator lifecycle, match coordination, AW2 state decoding, action automation, HTTP server, client SDK, and MCP adapter. The HTTP API and Streamable HTTP MCP endpoint run together in one server process.
- **mGBA:** execute the original game in headless or windowed mode.
- **Lua:** expose a small set of emulator primitives through a local bridge. Keep game-specific logic in Python.
- **API libraries:** FastAPI and Pydantic for HTTP and shared models, HTTPX for the client SDK, and the official Python MCP SDK for agent access. Pin compatible versions during implementation.

```mermaid
flowchart TD
    Human[Human Python client] --> SDK[Python client SDK]
    Agent[AI agent] --> MCP[Python MCP adapter]
    MCP --> SDK
    SDK --> API[Python HTTP API]

    Startup[Server startup: headless or windowed] --> Launcher

    subgraph Server[Python server]
        Launcher[Emulator process launcher]
        API --> Controller[Match controller and command queue]
        Controller --> Decoder[AW2 state decoder]
        Controller --> Executor[Controller-input action executor]
        Controller --> Storage[Checkpoints and command journal]
        Decoder --> Transport[Emulator bridge client]
        Executor --> Transport
    end

    subgraph Emulator[Authoritative emulator process]
        Lua[Minimal Lua bridge] <--> MGBA[mGBA running AW2]
        MGBA --> Display[Game window in windowed mode]
    end

    Launcher --> MGBA
    Transport <-->|Loopback TCP| Lua
```

Observation reads emulator RAM. Gameplay uses controller inputs. Every mutation, including debugging operations, passes through the match controller's command queue. Clients never connect directly to Lua or mGBA.

### Emulator startup modes

The Python server accepts `--emulator-mode headless|windowed`, defaulting to `headless`. The selection applies when the server launches its emulator and remains fixed for that server run.

- **Headless:** runs without a display server or visible window.
- **Windowed:** displays the authoritative match for observation and debugging. Disable competing local keyboard/controller gameplay input so server commands retain input authority.
- Both modes support the same bridge, API, frame control, screenshots, checkpoints, and gameplay behavior.
- Load the bridge automatically in both modes. Fail with a clear diagnostic if the requested mode cannot start or lacks required capabilities; never silently switch modes.
- Use a pinned mGBA source revision to build the headless and windowed frontends. Verify capabilities rather than assuming the default Nix package supplies them.

The mGBA window is emulator presentation, not the deferred frontend client.

### Emulator bridge

Expose input masks, bounded frame advancement, batched memory reads, screenshots, reset, save-state operations, and diagnostic memory writes. Normal gameplay must not depend on memory writes or internal game-routine calls.

Use a versioned request/response protocol over loopback TCP, with request IDs, explicit framing, bounded message sizes, structured errors, and base64 encoding for binary payloads initially. Handle partial reads/writes and disconnects. Restrict the bridge to the server process's local connection.

The server controls when emulation advances. Idle emulation must remain responsive without advancing the game, and batched observations must capture memory at one frame boundary. The Milestone 1 decision is to use the narrowly scoped `mgba-frame-gate.patch` with both pinned mGBA frontends. The selected unpatched executables exposed the Lua bridge listener but did not invoke its polling callback, so Lua alone could not provide responsive bridge requests or exact frame control in those builds. With the patch, headless and windowed integration checks verified idle responsiveness, non-advancing observations, and exact bounded frame budgets.

The patch polls the bridge while the frontend is idle and runs queued frame budgets only after the Lua callback returns, avoiding recursive core execution. In headless mode it replaces the normal run loop with periodic bridge polling. In Qt it polls through a timer, disables synchronization waits, and blocks UI unpause/step and local gameplay input while the gate is enabled. The change is opt-in through `AW2_MGBA_FRAME_GATE=1`; game-specific logic remains in Python.

## Interfaces and game behavior

Keep transport, ROM profiles, decoding, action execution, coordination, HTTP, SDK, and MCP in separate Python modules. Share typed request/response models across server interfaces.

### Public operations

| Area | Operations |
| --- | --- |
| Connection | Connect and inspect supported capabilities |
| Match lifecycle | Create, join a player slot, inspect, and close |
| Observation | Get structured state, screenshot, and command status |
| Initial gameplay | Move/wait, move/attack, move/capture, purchase, end turn, surrender |
| Debugging | Press buttons for a frame count, advance frames, read/write memory, reset |
| Checkpoints | Create, export/import, and restore |

Include `match_id` in interfaces even though the first implementation supports only one active match. Bind the HTTP server to loopback by default. Player-slot credentials coordinate ownership and turn-taking within the trusted-client model; this is not competitive isolation.

### Structured state

Define a versioned `GameState` with:

- Match identity, monotonic revision, emulator frame, lifecycle status, day, active player, weather, and outcome.
- Map dimensions, terrain, properties, ownership, and capture progress.
- Players, army/team, CO, funds, power meter, and active power.
- Units: identity, type, owner, position, raw/displayed health, fuel, ammo, action status, cargo relationships, and special status.
- UI phase, cursor, selected unit, and menu state required for automation.

Use zero-based map coordinates. Unit identities must survive movement and distinguish replacements when internal slots are reused. Associate identity bookkeeping with checkpoints.

Introduce fields only after validating their decoding. Represent unknown/unavailable values explicitly rather than guessing. Detect title screens, menus, and transitions before interpreting RAM as a battle. Publish coherent observations at command boundaries; reads do not advance the emulator.

### Commands and action execution

Combine movement and its final action into a single high-level transaction. Require an explicit movement path, including an empty path for a stationary action. This preserves route choice without introducing strategy or legal-move enumeration.

An action request identifies the match, player, unit or property, action parameters, expected state revision, and unique request ID. The server returns a command ID; the SDK offers convenience methods that wait for completion.

- Serialize commands and check ownership, turn, and revision when execution begins.
- Deduplicate request IDs so network retries cannot execute an action twice.
- Validate request shape and obvious state constraints; let AW2 resolve action legality and results.
- Navigate menus with a state machine: verify preconditions, supply input, wait for recognized transitions, and verify postconditions.
- Use frame budgets and state predicates instead of wall-clock sleeps. Also enforce a wall-clock watchdog for a hung emulator.
- Return completed, rejected, rolled-back, or recovery-required results, including the resulting revision and useful diagnostics.

Save a recovery checkpoint before each high-level action. Restore it after unexpected UI state, failed postconditions, or timeout. If recovery fails, stop accepting mutations until explicitly restored. Low-level mutations increment revisions, invalidate cached UI assumptions, and require a recognized state before high-level execution resumes.

### Persistence and MCP

A checkpoint includes emulator state, save RAM, ROM checksum, emulator build identity, decoder version, and Python identity metadata. Verify that save-state flags include the required save RAM. Restoration creates a fresh monotonic revision so stale requests cannot become valid again.

Persist checkpoints and a command journal locally. On restart, restore the last committed checkpoint and reconcile unfinished commands without silently replaying them. Treat emulator snapshots as build-specific artifacts, not portable save formats.

Provide an MCP adapter that calls the Python SDK and is hosted at `/mcp` alongside the HTTP API. Expose typed gameplay, observation, lifecycle, and checkpoint tools, with raw operations clearly named as debug tools. The adapter must not duplicate game logic or own another emulator. Support state and screenshot observation; defer strategy, legal-move helpers, and speculative rollouts.

## Implementation roadmap

### 1. Reproducible emulator-control spike

**Dependencies:** none; this is the integration feasibility gate.

**Deliverables:** Nix flake and lock, Python package/dependency lock, pinned mGBA builds, mode-selecting launcher, minimal Lua bridge, and development/check commands.

**Acceptance criteria:**

- Both startup modes load the ROM and bridge without manual interaction.
- Headless startup works without a display; windowed startup presents the game and prevents competing local input.
- Python can hold/release buttons, advance exact frame counts, read a coherent memory batch, capture screenshots, and save/restore state.
- Commands remain responsive while emulation is idle; observation does not advance frames.
- Bridge disconnects, emulator failures, invalid modes, and missing display/capabilities produce clear errors.
- Checkpoint restoration reproduces the observed state, and the emulator shuts down cleanly.

The required frontend frame-gate patch and its rationale are recorded in the Emulator bridge section above.

### 2. Targeted AW2 reverse engineering

**Dependencies:** reliable emulator primitives from milestone 1.

**Deliverables:** one checksum-verified US retail ROM profile, memory-dump/diff/watch tools, documented memory layouts, and a Python state decoder.

Use existing decompilation/disassembly projects as leads; verify adopted addresses against the unmodified supported ROM. Reject unsupported ROM images. Record field sizes, signedness, pointer handling, evidence, and confidence. Start with battle lifecycle, map, players, units, turn, and UI state rather than attempting a full decompilation.

**Acceptance criteria:** structured snapshots match manually inspected states before and after movement, combat damage, purchasing, capture, and turn changes. Title screens and transitional states are recognized safely. Observations agree between emulator modes for the same checkpoint.

**Status:** accepted for the documented checksum-verified US revision-0 Versus subset. The [Milestone 2 acceptance audit](MILESTONE-2.org) links each deliverable and criterion to implementation, tests, and recorded emulator evidence, and preserves the remaining research limits and Milestone 3 integration work.

### 3. First playable server/client release

**Dependencies:** decoded battle/UI state from milestone 2.

The implementation checklist is tracked in [MILESTONE-3.org](MILESTONE-3.org).
The fixed match configuration and initial versioned public models are defined
in [MATCH-CONTRACT.md](MATCH-CONTRACT.md).
The client technology decision, prototype evidence and compatibility limits are recorded in
[ADR 001](CLIENT-ARCHITECTURE.md).
Begin with client architecture design for web, Linux/macOS/Windows desktop,
and Android/iOS clients, including Nix development/packaging and a NixOS
compatibility prototype. Full frontend implementation remains deferred; the
first playable release uses the Python SDK and example scripts.

Nix/NixOS is the primary development and testing path and receives the most
frequent verification. Prioritize reproducible Nix environments, Linux client
packaging, and NixOS runtime checks when selecting client technologies. Web,
macOS, Windows, Android, and iOS remain client design targets; record their
verification coverage and native toolchain requirements explicitly before
claiming support.

**Deliverables:** command queue, initial actions, checkpoint recovery, HTTP API, Python SDK, persistent journal, and two-client example scripts.

Automate cold-boot menu navigation into the fixed two-player Versus configuration. Both players are controlled through the server. Implement movement/wait, attack, capture, purchase, end turn, and surrender before expanding action coverage.

**Acceptance criteria:** two Python clients can start, play, finish, save, and resume a match in either emulator mode. Illegal or stale commands fail cleanly; retries do not duplicate actions; unexpected menus and timeouts recover or explicitly stop the match. Restart restores the last committed checkpoint.

**Status:** accepted on 2026-11-03 for the fixed Bean Island profile and researched
base-production subset. The [Milestone 3 acceptance audit](MILESTONE-3.org#milestone-3-acceptance-audit)
maps each deliverable and criterion to implementation, ROM-independent checks,
and [recorded live evidence](LIVE-SDK-ACCEPTANCE.md) in both emulator modes.
Stationary attacks use `attack` or the empty-path `move_attack` form; indirect
units cannot move then attack. MCP gameplay and authorization remain Milestone 4 work;
additional production menus, gameplay/configuration coverage, and full frontend
implementation retain their documented scope limits.

### 4. MCP access

**Dependencies:** usable Python SDK from milestone 3.

The implementation checklist is tracked in [MILESTONE-4.org](MILESTONE-4.org).

**Deliverables:** Streamable HTTP MCP endpoint hosted by the API server, typed tools, connection examples, and documentation for coordinates, turn handling, failures, and debugging.

**Acceptance criteria:** human-versus-agent and agent-versus-agent clients can inspect a match and complete turns in both modes through the same server. Agents need no emulator-specific knowledge to use high-level actions.

#### Milestone 4 acceptance audit (2026-11-08)

The MCP implementation and documentation deliverables are present. The recorded
live runs establish interoperability with deterministic Python MCP SDK clients
in both emulator modes. At the time of this audit, actual model-host play was
unverified; the later same-day addendum below records that acceptance.

| Deliverable or criterion | Implementation and checks | Recorded evidence and result |
| --- | --- | --- |
| Authenticated MCP in the existing API process | [Application lifespan and mount](../src/aw2_lab/api/app.py), [adapter runtime](../src/aw2_lab/mcp_runtime.py); [runtime tests](../tests/test_mcp_runtime.py), [authorization tests](../tests/test_mcp_authorization.py) | [Lifespan](MCP-LIFESPAN.md) and [authorization](MCP-AUTHORIZATION.md): shared controller, queue, journal, credentials, and bounded cleanup; implemented |
| Typed tools and coherent observations | [Tools and resources](../src/aw2_lab/mcp_tools.py), [tool tests](../tests/test_mcp_tools.py) | [Tool contract](MCP-TOOLS.md), [observations](MCP-OBSERVATIONS.md), and [live MCP report](LIVE-MCP-ACCEPTANCE.md): receipts, screenshots, checkpoints, and shared HTTP state; implemented within advertised capabilities |
| Authorized notifications and bounded waits | [Notifications](../src/aw2_lab/mcp_notifications.py), [turn waits](../src/aw2_lab/mcp_turn_wait.py); [notification tests](../tests/test_mcp_notifications.py), [wait tests](../tests/test_mcp_turn_wait.py) | [Live MCP report](LIVE-MCP-ACCEPTANCE.md): resource invalidations, reconnect/resubscribe, in-flight command completion, and bounded turn timeout passed headless/windowed with MCP SDK 1.29.0 |
| Coordinates, turn handling, failures, debug, and connection examples | [Host integration guide](MCP-INTEGRATION.md), [debug and tool checks](../tests/test_mcp_tools.py) | Instructions cover roles, high-level actions, revision/request IDs, retries, recovery, transport timeouts, and debug opt-in; live MCP debug execution remains unverified |
| Authorization, retry, recovery, restart, and HTTP/MCP parity | [Shared-service acceptance](../tests/test_coordination_acceptance.py), [HTTP checkpoint checks](../tests/test_http_gameplay_checkpoints.py), MCP authorization/runtime/tool checks above | [Live MCP report](LIVE-MCP-ACCEPTANCE.md) and [live SDK report](LIVE-SDK-ACCEPTANCE.md): durable retries, checkpoint restoration, restart, committed-state agreement, and gameplay evidence; synthetic fault checks are distinguished from live execution |
| Versioning, client compatibility, and host responsibilities | [Compatibility checks](../tests/test_mcp_compatibility.py), [compatibility audit](MCP-COMPATIBILITY.md), [host guide](MCP-INTEGRATION.md) | MCP protocol negotiation and AW2 contract v1 are distinct; Python MCP SDK 1.29.0 is verified. Model scheduling and strategy belong to the host; other model-host compatibility remains unverified |
| Human/agent and agent/agent play in both modes | [Live scenarios](../tests/test_mcp_live_acceptance.py) exercise SDK-versus-MCP and independent MCP sessions; actual Pi sessions use [the launcher](../examples/pi_host.py) | [Live MCP report](LIVE-MCP-ACCEPTANCE.md): deterministic scenarios and actual Pi 1.5.0/OpenAI `gpt-6-luna` human/model and model/model gameplay passed headless and windowed |

#### Actual model-host acceptance addendum (2026-11-08)

Pi 1.5.0 with the configured OpenAI `gpt-6-luna` model connected to the live
loopback MCP endpoint and completed human-versus-model and two independent
model-host turns in both headless and windowed emulator modes. Purchases and
turn handoffs completed through revisions 1–5 in each mode. The report records
the ROM identity, actions, results, host/model version, sanitized evidence
fingerprint, and the observed `get_readiness` permission limitation. This
completes the model-host gameplay acceptance criterion; strategy quality,
long-term play, match victory, and model-host resource subscription behavior
remain unverified.

The current Linux human client has [recorded acceptance](MILESTONE-4.org).
By project decision, aarch64, macOS, Windows, Android, and iOS acceptance resumes
only after Milestone 5 is complete; those targets remain unverified and
unsupported in the [platform matrix](CLIENT-ARCHITECTURE.md).
The [later UI usability pass](MILESTONE-4.org) and broader gameplay coverage also
remain open. No support claim extends beyond the linked checks and live evidence.

### 5. Expand local Versus coverage

**Status (2026-11-10): complete for the accepted local Versus scope.** The
[Milestone 5 audit and checklist](MILESTONE-5.org) records implementation,
contract behavior, and live acceptance evidence for stationary attacks,
transport actions, powers, joining, resupplying, diving/surfacing, missile silo
use, all 133 built-in Versus maps and all 19 COs, two through four external
players and teams, configurable rules/weather, and Fog On with omniscient
trusted-client observations. Fresh-save rejection and fully unlocked-save
acceptance are recorded. Safe manual provisioning in a reusable isolated
ROM/save copy is now documented; automatic progression remains a player action,
and partial-save verification, persistent all-unlocked profile generation, and
isolated late-write provisioning are recorded as completed follow-ups. The
follow-up acceptance record is in
[LIVE-SDK-ACCEPTANCE.md](LIVE-SDK-ACCEPTANCE.md).

**Dependencies:** stable playable slice and MCP adapter.

Add features in this order:

1. CO power/super power, joining units, transport loading/unloading, resupplying, diving/surfacing, and missile silos.
2. Map selection.
3. Other built-in Versus map categories.
4. CO selection (implemented and verified).
5. Configurable match rules (implemented).
6. Starting weather selection (implemented and verified).
7. Two to four players and teams (implemented; see the Milestone 5 acceptance log).
8. Fog-enabled matches with explicitly omniscient observations for trusted research clients.
9. Investigate how to detect and handle Versus maps that are locked in the local cartridge save (investigation complete; future unlock support is tracked in [MILESTONE-5.org](MILESTONE-5.org)).

**Acceptance criteria:** each feature has verified decoding, action execution, error/recovery scenarios, and capability advertisement. Clients can distinguish unsupported features from illegal actions.

Defer further frontend expansion, public hosting/accounts, simultaneous matches, competitive visibility filtering, custom maps, campaign modes, link-cable emulation, built-in strategy, legal-move enumeration, and forked rollouts. Cross-platform client acceptance is scheduled after Milestone 5 as recorded above.

The local Pi game host supports opt-in Bubblewrap isolation for OpenAI Responses
models on Linux with Nix. Each player has private sessions and reaches AW2 and
OpenAI through a relay that holds both credentials outside Pi. The
[Pi sandbox policy](PI-SANDBOX.md) describes the requirements and coverage.

### Versus follow-up

- [x] Add AI model tournaments for 4, 8, or 16 Pi models. Play a single round
  robin within each group, then seeded playoffs with two games per series and
  swapped sides. Every model uses the same CO, Andy by default. Use group-stage
  seeding to resolve tied playoff series. The final decides first and second
  place, and a bronze match decides third.
  Rank every entrant by per-tournament Elo, starting at 1500 and using verified
  AW2 wins, losses, and draws. Launch and follow tournaments from the CLI, with
  live games available in the existing read-only viewer. Save completed results
  so an interrupted tournament can resume at the first unfinished game. See
  the [tournament CLI guide](../README.md#run-an-ai-model-tournament).
- [x] Track estimated USD inference costs during AI tournaments. Show running
  totals per game, per model across games, and for the whole tournament. Persist
  totals in `tournament.json` and display them in `aw2-lab tournament status`.
  Include retries and interrupted game attempts, preserve their costs on resume
  without double counting, and label totals as partial or unavailable when Pi
  lacks cost data. Treat subscription usage as unavailable when Pi supplies no
  cost.
- [x] Review saved matches in the browser. Open a completed local run in the
  existing viewer and step through turns and committed actions using the command
  journal and checkpoints. Show rejected commands alongside the board revision
  they targeted. Display recorded positions without starting mGBA. See the
  [saved match viewer](../README.md#review-a-saved-match).
- [x] Move the replay timeline and controls directly below the board so viewers
  see the board first and can step through the match from there.
- [x] Show recorded AI thinking for the selected replay turn. Read thinking
  exposed by the provider and saved in the private Pi logs, and associate it
  with the replay turn using the starting board revision and player slot.
- [x] Show the AI model used by each player and the estimated USD inference cost
  in the `aw2-lab replay` viewer when recorded. Display model names and costs
  independently as available, and label partial cost totals.
- [x] Resume an interrupted `aw2-lab play` run. Reopen an existing private run
  directory, restore the latest committed position, and reconnect the human and
  AI seats. Verify that recovery after an interruption during a command preserves
  committed moves and prevents duplicate execution. See
  [Resume a match](../README.md#resume-a-match).
- [x] Build a repeatable AI tactical benchmark suite. Extend the checkpoint
  benchmarks with missed captures, poor purchases, and attacks without support
  from recorded matches. Compare prompt and tool variants from the same positions
  with a fixed opponent reply policy. Record board outcomes, turn completion,
  rejected commands, latency, and inference cost. For broader tournament
  comparisons, use multiple maps and swap sides in group-stage games. See
  [Compare AI tactics from saved positions](../README.md#compare-ai-tactics-from-saved-positions).
- [x] Support local models in the Pi sandbox, such as models served by strata
  or Ollama. Sandboxed seats accept `local/MODEL` with the server base URL in
  `AW2_PI_LOCAL_BASE_URL`; the relay forwards validated chat-completions
  requests to the local server without a host-side credential, and the sandbox
  still cannot reach the server directly. Optional `AW2_PI_LOCAL_CONTEXT_WINDOW`
  and `AW2_PI_LOCAL_MAX_TOKENS` replace the limits Pi assumes for local
  servers. Covered by relay unit tests, the opt-in namespace probe, and a live
  strata verification; Ollama untested.
  See the [Pi sandbox policy](PI-SANDBOX.md#local-models)
  and [MILESTONE-5.org](MILESTONE-5.org).

## Validation and research uncertainties

| Area | Scenarios |
| --- | --- |
| Emulator modes | Both launch paths, automatic bridge loading, idle responsiveness, exact frame advancement, input authority, screenshot capture, shutdown |
| Bridge | Fragmented messages, partial writes, disconnects, malformed/bounded requests, timeout handling |
| State decoder | Damage, destruction and slot reuse, cargo, capture progress, funds, powers, weather, lifecycle transitions |
| Action execution | Success, rejection, stale revision, duplicate request, simultaneous submissions, unexpected menu, timeout, rollback failure |
| Persistence | Complete checkpoint round trip, save RAM restoration, build/ROM mismatch, restart with unfinished command |
| End to end | Cold boot, create/join, purchase/move/attack/capture, turn change, victory, save/restore/resume, HTTP/MCP parity |

From the same checkpoint and recorded frame inputs, compare decoded state hashes under the same pinned emulator build. Exercise both frontends rather than assuming identical integration behavior. Run ROM-independent checks by default; run AW2 integration checks when a local ROM is configured. Keep ROMs and generated save states outside source control and the Nix store.

Uncertainties to resolve during the milestones:

- Can the selected mGBA build provide responsive, exact frame gating through Lua alone in both frontends?
- Can windowed local input be disabled without interfering with scripted inputs?
- Which RAM structures and UI transitions are stable enough for reliable decoding and automation?
- Which snapshot flags and Python metadata are required for complete recovery?
- Can replayed frame inputs reproduce the same game results under the pinned build?

These are experimental questions, not claimed completed capabilities. The first milestone must prove the integration primitives before substantial game-specific automation proceeds.

## Research sources

- [mGBA scripting API](https://mgba.io/docs/scripting.html): documented memory reads, inputs, frame execution, screenshots, save states, and sockets. Validate behavior against the pinned build.
- [mGBA headless frontend source](https://github.com/mgba-emu/mgba/blob/master/src/platform/headless-main.c): upstream headless startup scripting and scripting/socket attachment.
- [mGBA build configuration](https://github.com/mgba-emu/mgba/blob/master/CMakeLists.txt): frontend and scripting build options.
- [mGBA changes](https://github.com/mgba-emu/mgba/blob/master/CHANGES): development features and release context; do not equate upstream availability with packaged support.
- [Nixpkgs mGBA package](https://github.com/NixOS/nixpkgs/blob/nixos-unstable/pkgs/by-name/mg/mgba/package.nix): packaging reference; pin the actual package/source used by this project.
- [AW2 decompilation](https://github.com/Eebit/aw2bhr): initial reverse-engineering reference, not a complete verified state API.
- [AW2 Infinite COs](https://github.com/XenesisXenon/AW2-InfiniteCOs): disassembly/modding reference; verify findings against the original supported ROM.
- [Official Python MCP SDK](https://github.com/modelcontextprotocol/python-sdk): implementation and compatibility reference for the agent adapter.
