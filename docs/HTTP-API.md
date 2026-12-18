# HTTP API v1

The implemented lifecycle, read, and SSE routes use the shared authorization service
and match controller. `/health` retains its existing public payload. The public
`GET /v1/capabilities` describes the verified configuration, implemented routes,
runtime availability, production units, and limits. `GET /v1/readiness` reports
server and match readiness to the operator. Gameplay submission and checkpoint
operations use the shared queue and services. Debug operations require `--enable-debug-api` and the operator credential. MCP
gameplay remains unavailable.

Capabilities report the supported game-contract, match-observation, and nested
game-state schema versions. Clients should check these before using match routes;
each response must still validate its own contract and schema versions.
The response's `actions` array is the exhaustive gameplay-action allowlist, and
`unsupported_features` names unavailable gameplay and configuration categories.
An action absent from the allowlist is unsupported; a rejected advertised action
can instead be illegal for the current game state. Configuration must use
advertised profiles/options and valid combinations; unsupported selections are
rejected before match allocation.

Start the normal server with your local ROM and the operator file described in
[AUTHORIZATION.md](AUTHORIZATION.md). With no operator file configured, match
routes return `503 runtime_unavailable`. Use the default loopback address
`http://127.0.0.1:43127`. Browser cross-origin access is disabled by default.

JSON payloads carry `contract_version: 1` (omission defaults to 1). Request models
and the error envelope are published in `/openapi.json` and `/docs`. Ordinary
JSON bodies are limited to 65,536 bytes; JSON mutation routes require
`Content-Type: application/json`. Archive import instead requires `application/zip`
with a 4-MiB-plus-64-KiB upload limit. Secrets belong in bearer headers or the
invitation request fields, and never in URLs.

| Route | Permission | Success |
| --- | --- | --- |
| `GET /v1/capabilities` | Public | 200, capabilities |
| `GET /v1/readiness` | Operator | 200, independent server/runtime/match readiness |
| `POST /v1/matches` | Operator | 201, summary and `Location` |
| `GET /v1/matches` | Operator | 200, match list |
| `GET /v1/matches/{match}/identity` | Operator or that match's player | 200, authenticated role and player slot |
| `GET /v1/matches/{match}` | Operator or that match's player | 200, summary |
| `POST /v1/matches/{match}/slots/{slot}/invitations` | Operator | 201, invitation reference |
| `POST /v1/matches/{match}/slots/{slot}/join` | New player bearer plus invitation | 200, join response |
| `POST /v1/matches/{match}/slots/{slot}/revoke` | Operator | 200, slot authorization |
| `POST /v1/matches/{match}/start` | Operator | 202, command receipt |
| `POST /v1/matches/{match}/close` | Operator | 202, command receipt |
| `GET /v1/matches/{match}/state` | Operator or that match's player | 200, coherent state |
| `GET /v1/matches/{match}/observation` | Operator or that match's player | 200, `{contract_version, observation}` |
| `GET /v1/matches/{match}/screenshot` | Operator or that match's player | 200, PNG |
| `GET /v1/matches/{match}/commands/{command}` | Operator or that match's player | 200, command result |
| `GET /v1/matches/{match}/events` | Operator or that match's player | 200, SSE stream |
| `POST /v1/matches/{match}/commands` | That slot's player | 202, command receipt |
| `POST /v1/matches/{match}/checkpoints` | Operator or that match's player | 202, command receipt |
| `GET /v1/matches/{match}/checkpoints` | Operator or that match's player | 200, checkpoint references |
| `GET /v1/matches/{match}/checkpoints/{checkpoint}` | Operator or that match's player | 200, reference and safe compatibility metadata |
| `GET /v1/matches/{match}/checkpoints/{checkpoint}/archive` | Operator | 200, ZIP attachment |
| `POST /v1/matches/{match}/checkpoints/import` | Operator | 201, checkpoint reference |
| `POST /v1/matches/{match}/checkpoints/{checkpoint}/restore` | Operator | 202, command receipt |

Both player slots can inspect their own match during either turn. Closing keeps
their retained read access; revocation invalidates it immediately, including
cached screenshots and command results. Operator credentials cannot play a slot.

See [match events over SSE](HTTP-EVENTS.md) for event envelopes, reconnect/replay,
resynchronization, buffer limits, revocation, and a streaming client example.
See [gameplay and checkpoints](HTTP-CHECKPOINTS.md) for command bodies, archive
transfer, retry semantics, and recovery.

Creation accepts an omitted configuration or the complete verified profile from
capabilities. Select a complete entry from `configuration_profiles` using
`default_profile_id`; its `configuration` can be submitted unchanged. The
`configuration_options` descriptors summarize those verified choices, with
`combination_constraint: verified_options`: select advertised values for each
independently configurable field. Profile selection does not depend on emulator
availability; Start reports whether the runtime is available.

The default profile uses Bean Island. The built-in Versus catalog contains 133
maps across Classic, Vs. Maps, Pre-Deployed, 3P Maps, 4P Maps, and War Room.
Each `<map_id>_v1` profile contains the correct two, three, or four players.
All slots use external control and fixed colors in order: Red, Blue, Green,
Yellow. Each slot can select any advertised CO. Three/four-player matches can
assign teams A through C/D respectively, with at least two distinct teams;
two-player matches retain teams A/B. Fog, income, day/capture limits, CO powers,
starting weather, and an optional shared starting-funds grant are configurable. Capabilities declare
`observation_visibility: "omniscient_trusted_clients"`: fog affects the game,
but authorized clients receive the full decoded board state. Do not use this
mode for adversarial competitive play; player-specific visibility isolation is
unsupported.

Creation validates the map player count, ordered slots, fixed colors, controls,
and team assignments before allocation. Unsupported assignments return
`422 unsupported_feature`; unknown map/CO identifiers and malformed values
return `422 invalid_request`. Failed validation allocates no match and does
not reserve the request ID. Invitations, credentials, subscriptions, and
revocation apply independently to every configured slot. Start requires all
configured slots to join.

The rule field `weather` accepts `clear`, `rain`, `snow`, and `random`.
Clear/Rain/Snow select weather for the entire match; Random allows weather to
change during play. All four values are advertised and executable. Unknown values
return `422 invalid_request`. The former public spelling `starting_weather` is rejected,
including when supplied alongside `weather`. Existing controller checkpoints and
authorization ledgers retain their stored `starting_weather` field; the adapter
exposes it as `weather` in capabilities and match responses without rewriting
stored documents.

The rule field `fog` accepts `false` or `true` and both values are advertised.
Fog On is selected and checked at the Rules screen and at the first playable
boundary. It changes the game's visibility rules, while the trusted service
continues to send the same complete decoded board observation to every
authorized client. `observation_visibility` in capabilities identifies this
policy as `omniscient_trusted_clients`.

The rule field `day_limit` is required and accepts Off as JSON `null`, or an
integer from 5 through 99 inclusive. All these limits are advertised and
executable.
Integers 1–4, out-of-range numbers, booleans, floats, and strings return
`422 invalid_request`. Existing controller/checkpoint and authorization-ledger
schemas retain their original field spelling; selected values are carried in
the durable match configuration.
Legacy limits of 1–4 cannot be converted to the public schema and are rejected
without silently changing them. Off is stored as `null` and selected directly;
it is not converted to a numeric sentinel or replaced with the default limit.

`income_per_property` accepts the advertised values 1,000 through 9,500 in
500 increments. `co_powers` accepts `true` or `false`. Capabilities enumerate
these values alongside day and capture limits. First-turn funds are verified
against the selected income and each map's observed owned properties.

The rule field `initial_funds` is optional and describes one shared starting-funds
grant as `{"amount": X, "slots": [...]}`. `amount` is an integer from 0 through
9,999,990 inclusive in multiples of 10. `slots` is a non-empty set of unique
configured player slots, including all players. When present, the server adds
`amount` on top of the observed starting balances of the granted slots after the
playable-boundary income verification, so day-one income already paid survives
the grant; the `income_per_property` rule keeps accumulating normally at turn
starts. Players outside `slots` keep their income-derived balances. The grant
uses a scoped, verified setup-time memory
write; `arbitrary_memory_writes_as_gameplay` remains unsupported. Slots that are
not configured players, duplicate slots, an empty slot list, and out-of-range or
non-multiple-of-10 amounts return `422 invalid_request`. Capabilities advertise
the accepted amount range and slots under
`configuration_options.rule_options.initial_funds`. Omitting the field retains
the default income-derived starting behavior, and older durable records without
the field parse as no grant.

The rule field `capture_limit` is required in an explicit configuration and
represents the Capture Properties victory rule. Use JSON `null` for Off, or an
integer from 12 through 27 inclusive for the number of properties needed to win.
Off and limits from 12 through 27 are advertised and executable. Out-of-range
values, booleans, floats, strings, and missing fields return `422 invalid_request`.
Omitting the entire configuration
still selects the default profile, including capture limit Off. Legacy
controller/checkpoint and authorization-ledger records without a capture-limit
field translate to Off. New records preserve the selected numeric limit.

Preserve `request_id` and the exact request when retrying a lost
response. Creating, issuing invitations, joining, revoking, and closing use the
shared durable retry semantics. Start requires all configured slots to be claimed and
`{request_id, expected_revision}`; close uses `{request_id}`. A `202` receipt means
accepted work: read its command-status route to learn completion or rejection.

For example, this trusted operator client creates and claims both setup slots
without printing credentials:

```python
from pathlib import Path
from secrets import token_urlsafe
from uuid import uuid4

import httpx

operator_token = Path("~/.config/aw2-lab/operator-token").expanduser().read_text().strip()
with httpx.Client(
    base_url="http://127.0.0.1:43127",
    headers={"Authorization": f"Bearer {operator_token}"},
) as operator:
    response = operator.get("/v1/capabilities")
    response.raise_for_status()
    capabilities = response.json()
    profile = next(
        entry
        for entry in capabilities["configuration_profiles"]
        if entry["profile_id"] == capabilities["default_profile_id"]
    )
    response = operator.post(
        "/v1/matches",
        json={
            "request_id": str(uuid4()),
            "configuration": profile["configuration"],
        },
    )
    response.raise_for_status()
    match = response.json()["match_id"]
    player_tokens = {}
    for slot in ("slot_1", "slot_2"):
        invitation, credential = token_urlsafe(32), token_urlsafe(32)
        slot_url = f"/v1/matches/{match}/slots/{slot}"
        operator.post(
            slot_url + "/invitations",
            json={
                "request_id": str(uuid4()),
                "invitation_token": invitation,
            },
        ).raise_for_status()
        operator.post(
            slot_url + "/join",
            headers={
                "Authorization": f"Bearer {credential}",
            },
            json={
                "request_id": str(uuid4()),
                "display_name": slot,
                "invitation_token": invitation,
            },
        ).raise_for_status()
        player_tokens[slot] = credential
    response = operator.post(
        f"/v1/matches/{match}/start",
        json={
            "request_id": str(uuid4()),
            "expected_revision": 0,
        },
    )
    response.raise_for_status()
    command_id = response.json()["command_id"]
    result = operator.get(f"/v1/matches/{match}/commands/{command_id}")
    result.raise_for_status()  # Inspect status; the command may still be queued/running.
```

In separate player applications, distribute each invitation privately and let
each player generate its own credential before joining. The combined example is
for a trusted operator process; clients that only play do not receive its token.

State reads return the last committed observation even while a command is
executing; `settled` is then false. Before Start, observation is null.
State responses also carry an optional `run_directory` string. It is set only
when the server was launched locally via `aw2-lab play` and names that run's
private directory; every other launch leaves it null. The path is exposed for
local display only; directory contents and credentials stay private. The same
field appears in the `snapshot` and `match.updated` event payloads, so SSE
consumers replace local state with the same value state reads return; MCP tool
and resource reads omit it.
The observation's `game_state.versus_result` lists configured slots in order at a
managed Versus result boundary. Each entry has a `slot` such as `slot_1` and
an `outcome` of `win`, `loss`, `draw`, or `unknown`. Both read endpoints
return the same outcomes to each authorized player. Live observations return
null and older snapshots may omit the field. Startup recovery reads the
result again from the saved terminal frame.

`game_state.versus_final_day` reports the day from the validated Versus
result frame. It is null when that day is unavailable, including during play,
and may be absent from older snapshots.

`game_state.versus_stats` lists per-slot values at a committed playable or
finished Versus boundary. Unit count covers deployed units. Unit value sums
catalog prices for surviving units, including cargo. Property count covers
income-producing properties, and income is that count multiplied by the
configured rate. Funds come from the player record. These are current values
at the observation frame, including for a finished match.

A missing table at a result boundary makes its figures null. The aggregate
field is null when fog is on or unverified and may be absent in older
observations. This applies to HTTP, the SDK, and MCP reads. The existing
trusted board observation policy still applies.

Use the slot's outcome for win, loss, or draw presentation. The native
presentation phase can be shared by different results. The decoder uses
verified terminal player records, with configured and native TURN settings
as additional evidence for a draw. Early result frames and inconsistent
records yield `unknown`.

The settled-only observation route returns `409 observation_unavailable` before
Start or during execution. Reads never advance emulator frames.

Screenshots are captured at boundary publication, checked against the observed
frame, and cached with the observation. During execution the route serves the
previous committed image. `X-AW2-Match-ID`, `X-AW2-Revision`, and `X-AW2-Frame`
identify it. Optional `?revision=N` requires that exact latest cached revision;
there is no historical-image endpoint. A capture failure clears the new image
and returns `409 observation_unavailable`, without discarding the game state.
Startup restores regenerate the cached image before queue start. Closed matches
retain their in-memory image; closed matches skipped during startup restore
have no regenerated image. All v1 responses use `Cache-Control: no-store`.

Errors use `{contract_version, request_id, error}`. Parsed request IDs survive
validation and service errors. Invalid credentials return 401 with
`WWW-Authenticate: Bearer`; permission failures return 403. Missing resources
return 404, state/revision conflicts 409, oversized bodies 413, non-JSON media
415, and schema failures 422. Capacity errors return 429 with `Retry-After: 1`;
unavailable services return 503. Unexpected failures return a generic 500.
Validation responses omit submitted values, secret fields' contents, and local
server paths.

Readiness requires the operator bearer credential. It does not advance frames
or probe the bridge while a command may be running. `emulator` reports process
availability; `bridge` reports whether a configured runtime is attached to the
running emulator; `queue` reports whether commands can be accepted. `recovery`
is `in_progress` while a command executes, `required` for a recovery-required
match, and `not_required` otherwise. `match_ready` is true only for an active
playable match with the runtime configured. A responsive server with no match
still returns 200 with `match_ready: false`.

ROM-independent HTTP checks cover setup retries, invitation claims, role and
revocation boundaries, Start dispatch, close/status reads, request bounds,
redaction, cached-image races, frame mismatch, and image recovery.

A headless live check on 2026-10-31 used an httpx ASGI client with the real
application and mGBA (no TCP listener). It created the match and both invitation
claims through HTTP, queued Start, read the completed command and committed
state, and fetched a 12,658-byte PNG at revision 1 / frame 3983. The PNG's headers
matched the observation and included `Cache-Control: no-store`. Closing through
HTTP retained the same readable PNG. ROM SHA-256:
`ef3cc89273f9df88020f07751ea6306b25c39df01893822fe431550eedf9b134`;
headless build:
`sha256:2428496c7cf6efaa59aa9536ede44790f02960df5f39afdbef3c3f4fe0a37f22`.
Credentials and game artifacts were isolated in temporary storage and removed
at shutdown. Windowed HTTP and listening-server acceptance remain future checks.

Debug routes under `/v1/matches/{match}/debug` accept POST requests for
`buttons`, `frames`, `reset`, `memory/read`, and `memory/write`. Mutations use
`request_id` and `expected_revision`, returning a queued command receipt.
Buttons use `buttons: ["a"]` and `frames: 1`; frames accepts 1–600. Memory reads
use `expected_revision`, `address`, and `length` (1–4096); writes use `request_id`,
`expected_revision`, `address`, and canonical base64 `data` (1–256 decoded bytes).
Access is limited to EWRAM [0x02000000, 0x02040000) and IWRAM
[0x03000000, 0x03008000), advertised in `debug_memory_regions`. Reads require
a playable boundary and execute on the queue without changing revisions.
Every successful debug mutation publishes a new revision with unavailable
battle data and identities, and ends as `recovery_required`. Restore a prior
checkpoint before gameplay resumes. Debug is disabled by default.

Use [the typed Python SDK and two-player examples](PYTHON-SDK.md) for async
HTTP methods, SSE subscriptions, retry-safe commands, and checkpoint workflows.

To select a map, submit its complete advertised profile to match creation. For
example, select `crater_isle_v1` from capabilities and use its `configuration`.
The operator example accepts `--map-id crater_isle` on `create`:

```sh
python examples/manage_match.py create --token-file /path/to/operator-token --map-id crater_isle
```

Select advertised rule values at creation with `--income-per-property`,
`--day-limit`, `--capture-limit`, `--weather`, and `--co-powers`/`--no-co-powers`.
For example:

```sh
python examples/manage_match.py create --token-file /path/to/operator-token --map-id crater_isle --income-per-property 2000 --day-limit off --capture-limit 20 --weather rain --no-co-powers
```

The selected map is persisted in match metadata and checkpoints. Start verifies
its numeric ROM ID, dimensions, two external armies, selected rules, and opening
property income before publishing a playable boundary. A wrong loaded map fails
startup. Profiles include `map_category` (`classic`, `versus`, `pre_deployed`, or
`war_room`), `requires_unlock`, and `availability`. Availability is a catalog
classification (`always_available` or `save_dependent`), not a claim about the
current cartridge save. The service does not decode per-map unlock flags from
SRAM; the game menu is authoritative during Start. A locked selection fails
with a diagnostic directing the operator to unlock it in Battle Maps. Without a
companion `.sav`, startup uses a fresh isolated save, so save-dependent maps
should be treated as unavailable until the appropriate save is configured.
The eight two-player profiles requiring local unlocks are Hourglass Isle, Big
Daddy, Pay Dirt, Long Road, Nest Egg, The Trident, Banker Hills, and Missile
Plains. Nine three/four-player profiles are also save-dependent: Grid Assault,
Crossroad, Archipelagos, Wyrm's Eye, Knotted Keys, Pipe Maze, Lock Ridge,
Heartland, and Badlands. A failed Start enters recovery-required without
publishing a playable observation; close that match before choosing another map.

The launcher explicitly loads an isolated copy of the ROM's companion `.sav`;
source saves are never changed. Unlocks are not granted or patched by the server.
Set `AW2_SAVE_PROFILE_PATH` to a verified GameShark `.sps` profile (or pass
`--save-profile`) to use it as the emulator's starting save. Startup validates
the SPS ROM identity, converts it to a temporary `.sav`, and discards that
working copy when mGBA stops; the source profile, adjacent save, and ROM remain
untouched.
To provision maps safely, use the manual isolated-save procedure in
[COLD-BOOT-RESEARCH.md](COLD-BOOT-RESEARCH.md): navigate Battle Maps in a
windowed copy, save in game, then use that prepared ROM/save pair. The recorder
can verify a requested map with `--automate-fixed-match --map-id`; it reports
the last reached step and failure reason when the game still considers the map
locked. No capability claim changes until the game loads the requested map and
the runtime verifies it.

An experimental fresh-save probe is available only in the isolated recorder:

```sh
record-cold-boot --save-mode fresh --automate-fixed-match --map-id hourglass_isle \\
  --experimental-late-versus-unlock
```

It writes the tested flag after the map
selector initializes, then selects the verified fresh-save roster indexes for
Andy vs Max. This does not change application startup or grant unlocks to normal
matches. The Hourglass Isle case is verified through an AW2 in-battle save and
headless/windowed restarts; this evidence does not cover other save-dependent
profiles or partial unlock states. Use a disposable isolated save.
3P Maps, 4P Maps, and maps with three/four armies in Pre-Deployed or War Room
remain tied to the player-count expansion. Custom maps remain deferred.
