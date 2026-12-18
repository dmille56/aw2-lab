# Milestone 3 public match contract, version 1

This document and [`aw2_lab.match_contract`](../src/aw2_lab/match_contract.py)
define the playable configuration and the shared Python/HTTP/SDK model
surface. Controller, persistence, and shared authorization services exist; HTTP
match routes remain unfinished. The queued runtime is wired to existing executors
and checkpoint recovery; see [runtime verification](PLAYABLE-RUNTIME.md). The Pydantic
models are the schema source for the eventual HTTP OpenAPI document and generated
non-Python client types.

## Match configuration

Contract version 1 supports exactly one active local Versus match:

| Setting | Supported value |
| --- | --- |
| Map | Selectable two-through-four-player built-in Versus map; Bean Island (`bean_island`) by default |
| Slot 1 | Red, selected CO and team (Andy/A by default) |
| Slot 2 | Blue, selected CO and team (Max/B by default) |
| Slot 3 | Green, selected CO and team when the map has at least three players (Sami/C by default) |
| Slot 4 | Yellow, selected CO and team on four-player maps (Flak/D by default) |
| Control | All armies controlled by the server for their external players |
| Rules | Selectable income (1,000–5,000), day limit (Off or 5–99), capture limit (Off or 12–27), CO Powers, and Clear/Rain/Snow/Random weather |
| Fog | Selectable Off/On |

Map selection uses 133 built-in Versus profiles. Each profile fixes its player
count and colors (Red/Blue/Green/Yellow in slot order). Each slot selects any
of 19 COs. Three/four-player matches select teams A–C/D with at least two teams;
two-player matches use A/B. All controls are external. Supported rules are
configurable, including fog. Match creation validates a complete
configuration before allocation; unsupported rules or player assignments fail
with `unsupported_feature`. AW2 remains
authoritative for legal actions, combat, randomness, upkeep, and outcomes.

## Supported operations and actions

Capabilities must be fetched before match creation. Version 1 advertises match
create/join/inspect/close, structured observation, screenshots, command status,
checkpoints, and these gameplay actions:

- `move_wait`: move a unit along an explicit path, then choose Wait.
- `move_attack`: move along an explicit path, then attack a target coordinate.
- `attack`: attack a target from the current tile, including with indirect units.
- `move_capture`: move along an explicit path, then capture.
- `purchase`: buy a unit at an owned production property.
- `load` and `unload`: move a compatible unit into a carrier or move a carrier
  and drop its named cargo units onto legal, unoccupied map tiles.
- `end_turn` and `surrender`.

Coordinates are zero-based `(x, y)` pairs. Every movement action carries a path;
an empty path means the unit stays on its current tile. A unit ID is an opaque
decimal string assigned by the server for one unit lifetime, not an AW2 RAM slot.
Map-bound checks and game legality are decided during command execution; invalid
requests may be rejected earlier when their shape or known state is invalid.

Capabilities declare `observation_visibility: "omniscient_trusted_clients"`.
Fog changes AW2 gameplay visibility, but every authorized client in a match can
inspect the same complete decoded board state, including units hidden by the
game's fog. The server does not provide competitive player-specific visibility
isolation; clients must be trusted with omniscient match data.

`Capabilities.supported_actions` is an exhaustive allowlist. An action absent
from it is unsupported; AW2 rejecting an advertised action for the current game
state is instead an illegal action. Unknown or unresolved unit-menu rows do not
create supported actions. `Capabilities.unsupported_features` explicitly lists
the remaining unsupported feature categories, including actions outside that
allowlist, unverified configuration values/combinations and player assignments,
custom maps, campaign/non-Versus modes, built-in CPU control, automatic
save-dependent map unlocking, competitive visibility isolation, and
multi-match/public-hosting/strategy features. The HTTP capabilities response
publishes the same identifiers. Selecting a save-dependent map does not perform
an unlock; fresh/partial-save unlock support remains deferred.

## Typed documents and versioning

Public Pydantic models live in `aw2_lab.match_contract`. Every contract document
contains `contract_version: 1`; unknown fields are rejected. A breaking change
requires a new contract version and explicit compatibility policy. Additive
fields require a documented compatibility decision and generated-client schema
checks. The optional `rules.initial_funds` grant follows that policy: it is an
additive `null`-defaulted field, older durable documents parse as no grant, and
the create-match retry fingerprint drops the field while it is absent so
retries persisted before the grant existed keep their original fingerprint. Game-state decoder schema versions and unit-identity metadata versions
remain separate from this API contract version.

The saved replay thinking endpoints keep contract version 1. The generated
replay schema accepts older responses without the new assistant text and
truncation fields. The server still emits the original `truncated` flag for
older viewers. New viewers use `log_truncated` for the log read limit and
`thinking_truncated` and `assistant_truncated` for the individual excerpts.

The Pydantic model family covers:

- `Capabilities`, `FixedMatchConfiguration`, `MatchSummary`, and slot status.
- `CommandRequest`, the discriminated gameplay action union, `CommandReceipt`,
  and `CommandResult`.
- Stable `ErrorCode`, `ErrorBody`, and `ErrorResponse` envelopes.
- `CheckpointManifest`, `CheckpointReference`, and `CheckpointCommitPointer`.

Match IDs, command IDs, checkpoint IDs, and request IDs are UUIDs. Revisions are
nonnegative integers no greater than `2^53 - 1`, so browser clients can represent
them exactly. The versioned `GameState` remains a pure decoder payload. The
versioned `MatchObservation` wraps it with `match_id`, `revision`, identity
status, per-unit lifetime IDs keyed by decoder reference, and action readiness.
The wrapper is implemented by `aw2_lab.match_observation`; it does not alter the
existing GameState schema. IDs are decimal strings so they remain exact in
JavaScript clients.

Lifecycle values are `setup`, `playable`, `executing`, `finished`,
`recovery_required`, and `closed`. `playable` means the match is at a coherent
command boundary; it does not imply a particular submitted action is legal.
`executing` is not a settled state. `current_state()` atomically returns the
summary and last committed observation; while a command runs, that snapshot
reports `executing`, keeps the prior revision, and sets `settled` to false.
`current_observation()` rejects reads during execution so a prior observation
cannot be mistaken for the current playable boundary. When execution completes,
the controller publishes the new observation and summary together at the next
command boundary. A finished match remains inspectable but accepts no gameplay
commands. Recovery-required blocks mutations until an explicit successful
restore. Closed matches cannot be reopened.

`ActionReadiness` describes whether the observed phase and UI boundary are
recognized for beginning a command. `ready` is not a move validator and does
not promise that a specific unit, route, target, purchase, or turn action is
legal. Unknown RAM and UI fields remain unavailable/unknown in `GameState`.

## Commands, revisions, retries, and credentials

Each mutation includes `match_id`, `player_slot`, that slot's credential,
`expected_revision`, a unique `request_id`, and a typed action. The controller
checks lifecycle, slot ownership, credential, active turn, revision, and action
readiness when execution starts. A stale revision fails with `stale_revision`;
the client must fetch current state and make a deliberate new request.

Accepted work returns a `command_id` and `queued` status. Clients poll command
status until `completed`, `rejected`, `rolled_back`, or `recovery_required`.
`running` may be reported while polling. A client polling deadline does not
cancel the command. On transport retry, the client must resend the same request
ID and identical payload. The server returns the original receipt/result for an
identical retry and returns `request_id_conflict` if that ID was used with a
different payload. Credentials are excluded from logs, diagnostics, and
idempotency payload comparison.

Every terminal command result reports the resulting revision when the match
boundary is known. Rejected commands retain the current revision. Rollback
restores the prior game boundary but issues a fresh monotonic revision so stale
clients cannot act on pre-rollback assumptions. Failed rollback transitions
the match to `recovery_required` and reports the last committed revision with
the failure code and diagnostic details; clients must restore successfully
before submitting another mutation.

The match observer advances revisions only when the controller commits a new
boundary after a mutation. It supports explicit revision causes for debug
mutations, rollback, and restore. `read()` returns the last immutable committed
observation without calling the emulator, advancing frames, reconciling unit
identities, or changing the revision. Controller clients use `current_state()`
for a coherent lifecycle/observation pair; its lock ensures the summary and
observation revisions agree. Screenshot metadata binds an image to that
observation's match ID, revision, and frame; image capture itself does not
publish a new observation.

With an operator file configured, the operator creates an invitation and the
player generates a distinct credential before claiming its slot. The shared
service atomically binds its hash and consumes the invitation, returning no new
secret. The future HTTP adapter takes player credentials from a bearer header;
match/slot scope comes from the authenticated principal rather than body fields.
`api_contract.py` defines those transport models. Only the trusted legacy research
controller without authorization retains server-generated joins and internal
`CommandRequest.credential` fields.

The durable authorization ledger holds current verifiers, consumed invitations,
revocations, generations, and metadata retry records independently of checkpoints.
Checkpoint verifiers cannot grant access or replace it. Authentication precedes
cached response lookup and queued execution. Operators manage start/close,
invitations/revocation, and archive transfer/restore; players read their match,
submit their own active slot's actions, and create checkpoints. See
[authorization and recovery](AUTHORIZATION.md) for provisioning and test coverage.

## Controller queue behavior

`MatchController` is the single in-process owner of active match records and its
one FIFO mutation queue. Its default queue capacity is 64 pending commands and
its in-memory command/idempotency history is capped at 4,096 entries. A full
queue or history rejects new work before acceptance with `command_capacity`.
Accepted work has a command ID and remains tracked through a terminal status.
Gameplay commands, setup activation, debug/frame/input operations, and
checkpoint/restore callbacks use the same serialized lane; client-facing routes
must expose only fixed named operations, not arbitrary callbacks.

The controller validates player credentials, active slot, expected revision,
turn, lifecycle, and readiness at execution time. Only one command runs at a
time. A disconnect or client polling timeout does not cancel accepted work.
Gameplay completion requires a new observation for the same match at a newer
revision. The controller validates the full outcome before publishing its
observation and summary together; invalid outcomes leave the prior committed
boundary available and put the match into recovery-required state.

Shutdown stops acceptance and drains accepted work for up to 30 seconds. If the
deadline expires, the in-flight operation is marked `recovery_required` and
queued-but-unstarted work is explicitly rejected with `server_shutting_down`.
The worker exits after the current callback even if that callback catches
cancellation, and late outcomes cannot replace committed state or command
results. A separate cancellation grace period defaults to one second. If the
callback still has not returned, shutdown raises an explicit recovery error;
the API lifespan still runs emulator cleanup. Python callbacks must cooperate
with cancellation to terminate their own work.
An unexpected executor failure also blocks further mutations until recovery.

When configured, the controller appends accepted, running, and terminal command
events to a JSONL journal before acknowledging acceptance, starting execution,
or publishing a terminal result. Entries include request IDs and payload
fingerprints for deduplication, but exclude player credentials. The journal
backend accepts a trusted local path; API clients cannot select it. Startup
reconciles accepted/running events without replaying actions and reconstructs
terminal results and request-ID deduplication. The controller can be created
without an action executor or journal for
ROM-independent coordination checks; gameplay requests are rejected as
unsupported until a verified executor is configured. The API application owns
the controller instance at
`app.state.match_controller`; public routes are implemented in the next API task.

## Errors and checkpoints

Errors use the stable `ErrorCode` enum and carry a human-readable message, a
`retryable` flag, and bounded structured details. Clients should branch on the
code, not message text. The initial codes distinguish malformed requests,
unsupported features, missing/closed/finished matches, slot and credential
errors, wrong turn, stale revisions, request-ID conflicts, unavailable
observations, action rejection, timeout, rollback failure, recovery-required,
incompatible or corrupt checkpoints, corrupt journals, unavailable storage,
and internal errors. Persistence errors include bounded operation/cause details
without exposing server paths.

The versioned `CheckpointManifest` records a complete `MatchSummary`, ROM
SHA-256, emulator build and frontend mode, decoder/observation schema versions,
last frame, and typed unit-identity ledger metadata. It points to an opaque mGBA
state artifact by format, byte length, and SHA-256. The artifact must include
save RAM; the bridge saves and loads states with `SAVESTATE.ALL`. Manifest and
artifact are separate so large binary state data does not enter JSON. The
manifest schema has its own version in addition to the public contract version.
Before restore, the checkpoint helper checks the manifest against runtime ROM,
emulator build and mode, and schema identities, then verifies the artifact's
size and digest before calling the bridge load operation. A post-load frame
mismatch is reported as an artifact error and requires recovery handling.

On restore after restart, the observer requires the durable journal's revision
high-water mark and starts above both it and the checkpoint revision. Restoring
a checkpoint alone is not sufficient to guarantee revisions never repeat after
restart. Atomic commit order, journal linkage, durable storage, and restore
recovery follow [the protocol](PERSISTENCE.md). The local store and queued
checkpoint service implement create, export/import, and same-match playable-turn
restore; configuring default server storage and replaying the journal on restart
remain later work. Checkpoint commands return their UUID in `CommandResult`.
Clients cannot supply arbitrary filesystem paths.

The intended ordering and crash cases are specified in
[the checkpoint and journal protocol](PERSISTENCE.md).

## HTTP mapping

The concrete [HTTP API design proposal](HTTP-API-DESIGN.md) specifies routes,
transport models, coherent reads, SSE synchronization, and implementation gaps for
review before route implementation. It proposes operator-controlled creation and
slot invitations, client-generated player credentials for retry-safe joining,
bearer-header authentication, scoped permissions, and durable revocation.
Transport models exist in `api_contract.py`; configured controller/checkpoint
services enforce principals through the independent authorization ledger. The old `JoinSlotResponse` remains an internal
legacy service result; adapters must use the new response without a credential.
Operator access governs start/close, archive transfer/restore, and debug
operations. Player access governs shared match observation and its own slot's
gameplay. Revocation applies to HTTP and MCP subscriptions, and restoring an
emulator checkpoint cannot restore revoked permissions. The proposal includes
the permission table and credential lifecycle for implementation review.
The proposed event stream serves both active and inactive players, with command
status reads available for reconciliation. HTTP and MCP adapters share the same
controller events and services. MCP resource notifications inform clients of
changes; the agent host owns model invocation and action selection. An optional
bounded MCP wait-for-turn tool is described in the proposal.
Two-through-four-player matches now use ordered slot collections and per-slot
authorization. The durable `FixedMatchConfiguration` retains its legacy fields
and adds optional third/fourth COs and team assignments; adapters convert these
to the public collection-based configuration. Legacy two-player records retain
their defaults when loaded.
MCP protocol revisions and AW2 game contracts are versioned independently. The
proposed MCP application payloads share HTTP's `contract_version: 1`, resources
use `aw2://v1/...` URIs, and breaking game contracts require a separate MCP
endpoint with an explicit migration policy. Internal AW2 CPU players are future
work outside v1; v1 advertises and accepts only external control for humans and
agent hosts.

The route set is implemented in the later HTTP API task. Planned resource
operations are capabilities, match create/join/inspect/close, observation and
screenshot reads, command submission/status, and checkpoint create/export/import
and restore. All mutation routes use the same command queue and revision rules.
Health reports server/emulator availability only and never implies a playable
match. The API binds to loopback by default.

The shared error enum additionally includes `permission_denied`,
`invalid_invitation`, `checkpoint_not_found`, and `runtime_unavailable`.
Revoked slots serialize as `revoked`; trusted principals carry an authorization
generation for future acceptance/execution/subscription checks. Revision and
coordinate numbers are strict integers; movement paths are bounded to 4,096
coordinates. The shared transport error mapping includes Bearer challenges,
capacity retry headers, redacted validation envelopes, and generic internal errors.
HTTP handlers and enforcement remain future work.
