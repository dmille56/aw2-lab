# MCP v1 lifecycle, gameplay, observation, and debug tools

The authenticated `/mcp` endpoint exposes typed tools through the existing
Python SDK and HTTP v1 services. Use the pinned Python MCP SDK 1.29.0 and local
bearer setup in [MCP-AUTHORIZATION.md](MCP-AUTHORIZATION.md). Discover schemas
through `tools/list`; each schema includes `contract_version: 1` and rejects
unknown arguments. Mutations require an explicit UUID `request_id`.

| Group | Tools | Access |
| --- | --- | --- |
| System | `get_capabilities`, `get_readiness` | Authenticated capabilities; operator readiness |
| Matches | `create_match`, `list_matches`, `inspect_match`, `revoke_slot`, `start_match`, `close_match` | Operator administration; joined player may inspect own match |
| Observations | `get_state`, `get_observation`, `get_screenshot`; state and command resources | Operator or joined player in own match |
| Turn planning | `get_turn_brief`, optionally with a ready unit ID for movement, capture, and combat planning | Joined player in own match |
| Commands | `get_command`, `wait_for_command`, `wait_for_turn` | Operator or joined player in own match |
| Gameplay | `play_action`, individual action tools such as `move_wait`, `purchase`, and `end_turn` | Player credential, own active slot |
| Checkpoints | `create_checkpoint`, `list_checkpoints`, `inspect_checkpoint` | Operator or joined player in own match |
| Transfers/recovery | `export_checkpoint`, `import_checkpoint`, `restore_checkpoint` | Operator only |
| Debug | `debug_press_buttons`, `debug_advance_frames`, `debug_read_memory`, `debug_write_memory`, `debug_reset` | Operator only; requires server startup opt-in |

Invitation issuance and joining remain trusted host provisioning through SDK
`invite` and `join`. They do not appear in model-visible tool schemas, and their
secrets must stay outside prompts. Players cannot elevate privileges with a slot,
match ID, or supplied principal. The SDK's shared HTTP service rechecks authorization
and queued execution retains current ownership, turn, and revision checks.

## Inputs and command flow

`create_match` accepts the verified fixed Bean Island configuration, or omission
to resolve the existing default. Explicit `configuration: null` is rejected,
matching HTTP. Unsupported combinations use the existing API's stable error codes.
All tools reject unsupported application versions before SDK work; MCP protocol
negotiation remains independent.

Gameplay coordinates are zero-based. Paths explicitly list successive destination
tiles, excluding the starting tile. `unit_id` is an opaque tracked lifetime ID.
`attack` attacks from the current tile and supports indirect units. `move_attack`
can move then attack for direct units; indirect units cannot move then attack.
Consult capabilities for available actions, unit types, and
runtime limitations. Schema validity does not imply a legal game action.

Start, Close, individual gameplay tools, checkpoint creation, and restore return
`CommandReceipt`.
Acceptance is not success. Call `get_command` or `wait_for_command` with the
receipt's `command_id`, inspect the terminal status/error, and use the resulting
revision for the next action. Metadata create/revoke and archive import return
their shared results synchronously. These operations retain the HTTP queue,
checkpoint store, command journal, and authorization ledger; the adapter creates
no additional state or emulator.

`play_action` accepts one gameplay payload under `action`, with `action.kind`
selecting the action, and requires `expected_revision`. A player can omit
`match_id` to use the match assigned to their credential. The same default
applies to `get_turn_brief`, `get_state`, `get_observation`, `get_screenshot`,
`get_command`, and `wait_for_command`. Supplied match IDs still undergo the
usual authorization checks. The local run-directory field of match state stays
local to the HTTP surface; MCP tool and state-resource reads always report it
as null. `play_action` also accepts an explicit `request_id`.
When omitted, it derives a stable ID from the player authorization, match,
expected revision, and action.
It submits through the same command queue, waits using the same
`timeout_seconds` budget as `wait_for_command`, and returns
`{contract_version, timed_out, command, turn_brief}`. A successful action
returns a brief when the caller is still active at the resulting revision
and can act or recover the cursor. Otherwise the brief is null. If the
command is still running, continue waiting by command ID. If the submission
outcome is unknown, repeat the same revision and gameplay payload and use
the same explicit request ID or omit it again, as in the original call.

`get_turn_brief` and `play_action` accept an optional `format: "compact"`.
Compact briefs use `[x, y]` tiles, `[unit_id, unit_type, tile, hp]` unit rows,
and `[destination, path, can_capture]` movement rows. Production groups list
the tiles sharing a facility type and an identical menu of `[unit_type, cost]`
rows. Absent values are omitted. An absent `reachable_tiles` means movement
data is unavailable. An empty array means there are no destinations. Action
replies keep the command ID, status, resulting revision if known, and any
error. The `aw2-lab play` and tournament AI seats use the compact profile by
default: their launcher exposes only the gameplay-facing tools
(`get_turn_brief`, `play_action`, `wait_for_command`, `get_command`,
`get_state`, `get_observation`, `get_capabilities`, `get_screenshot`) and
passes `format: "compact"`. `--ai-mcp-profile standard` keeps the full tool
list and standard replies for comparisons. Actions still use their usual typed arguments, including `{x, y}` path
steps.

When a ready Infantry or Mech is already capturing a property,
`capture_in_progress` lists its unit ID, tile, and points earned toward
the 20-point capture. `finishes_this_turn` predicts an in-place
`move_capture` with an empty path. The flag is omitted when the result
is uncertain under the observed rules. Moving away loses that unit's
capture progress.

`property_ownership` maps the board whenever the battle is observed. The
standard brief lists it as structured rows; compact rows are
`[tile, owner_slot, terrain_class]`, with `owner_slot` 0 for neutral and
`terrain_class` the decoded terrain name. A fourth element appends the
capture points the brief's own unit has earned on that property when
known; it is omitted otherwise, including in standard rows. The map
accompanies `capture_opportunities`, whose rows keep each capture
candidate's own owner and progress data.

When CO Powers are enabled and readiness can be calculated, `co_power` includes
the current meter, active state (0 inactive, 1 normal, 2 Super), and a
`normal` and `super` option with readiness, required charge, and a short
effect description. Sturm has only a Super option. Use `activate_normal_power`
or `activate_super_power` through `play_action` for a ready option and read the
updated brief before planning further actions.

With a ready unit selected and rules and visibility available, `attack_options`
lists targets and firing tiles, including stationary attacks. Compact rows are
`[target_unit_id, target_tile, firing_tile, counterfire_possible]`. The flag
checks whether the defender has a compatible adjacent counterattack if able
to fire. Copy the path for the firing tile from `reachable_tiles` for
`move_attack`, or use `attack` from the unit's current tile.

`enemy_replies` lists threatened destinations, including the unit's current
tile when threatened. Compact rows are `[destination, enemy_unit_ids]`.
The estimate places the selected unit at that destination and checks visible
direct move-and-attack routes and stationary indirect fire. It uses current
weather, fuel and ammo, with enemy powers inactive. It holds all other
units in place and does not simulate kills, the enemy's multi-unit sequences,
turn-start upkeep or replenishment, or new powers. Native AW2 resolves
the submitted action. An empty list means the estimate found no threats.

A unit-specific brief also lists `repair_tiles` for damaged units, including
eligible owned tiles where the unit can move or stay. Repairs happen at the
start of the owner's next turn, use funds, and also replenish fuel and ammo.
The brief lists eligible tiles without estimating the bill.

`load_options` lists paths for Infantry or Mechs to board a compatible APC
owned by their slot. Compact rows are `[transport_id, path]`. For a loaded
APC, `unload_options` lists compact rows of
`[cargo_unit_id, carrier_tile, drop_tiles]`. Use the APC's path from
`reachable_tiles`, or an empty path to unload in place. Choose one listed
drop tile for `unload`. Refresh the brief after loading so the APC's options
reflect its cargo and readiness. These planning fields require known movement
rules and fog disabled.

`unload_threats` lists threatened carrier and drop tile pairs. Compact rows
are `[carrier_tile, drop_tile, enemy_unit_ids]`. The forecast moves the APC
to the carrier tile and places the passenger on the drop tile before checking
which visible enemies can attack the passenger. The APC can block enemy
movement. `enemy_replies` remains the movement-only forecast for the APC.
An empty `unload_threats` list means the estimate found no threats to any
listed drop. The field is omitted when the forecast is unavailable or no
loaded APC is selected. The same limits as `enemy_replies` apply.

`wait_for_command` defaults to 30 seconds and permits 0 < timeout_seconds <= 60.
It uses authorized match events, reserving the last 10% of its
budget for an authorized final status read. Return shape is
`{contract_version, timed_out, command}`. A final read that completes the command
returns `timed_out: false`; a still-running command returns `true`. If the entire
budget expires or the final read fails, return a structured error instead of an
invented command result. Cancellation or timeout never cancels accepted gameplay.

## Errors and retries

Successful structured content serializes the shared result model. Application
failures set MCP `isError: true` and return `MCPFailure` structured content:

```json
{
  "contract_version": 1,
  "error": {
    "contract_version": 1,
    "code": "stale_revision",
    "message": "...",
    "retryable": false,
    "details": {}
  },
  "http_status": 409
}
```

HTTP API error codes/messages and safe details are retained. Argument/version
errors return sanitized `invalid_request` without echoing inputs. A command-status
lookup is successful even when its terminal `CommandResult` is rejected, rolled
back, or recovery-required: that error belongs to the command result. Unknown
tool names return a JSON-RPC invalid-parameters error; malformed MCP envelopes
remain protocol errors. Tool output schemas describe both shared successes and
`MCPFailure` errors.

Adapter failures have separate `outcome_unknown`, `protocol_error`, and
`capacity_exceeded` codes; an expired wait uses shared `timeout`. Transport errors
include the original request ID when available. Never assume a failed HTTP response
means the mutation did not run. Retry using the same credential, request ID, and
exact payload. Changed data under an existing request ID conflicts. The adapter
never creates a replacement ID or cancels accepted controller work.

## Bounds and archives

At most four tool calls per principal and 64 across an application execute
concurrently; excess calls fail immediately with `capacity_exceeded`. Ordinary tool
arguments are bounded to 64 KiB and movement paths to 4,096 coordinates. Limits are
applied in the common boundary and shared typed models before SDK work.

Archive tools accept/return bytes as strict base64 and checkpoint UUIDs, never
server paths. Raw ZIP bytes are limited to `MAX_ARCHIVE_BYTES` (4 MiB + 64 KiB);
base64 is limited to `4 * ceil(MAX_ARCHIVE_BYTES / 3)`. The mounted transport permits
that encoded archive plus 64 KiB for its envelope. The SDK streams export reads
and stops at the raw bound (HTTP error bodies are capped at 64 KiB), closing the
response on failure. Import retains the store's member, decompression, digest,
compatibility, current-match, and durable deduplication checks.

Export returns `{contract_version, match_id, checkpoint_id, mime_type,
byte_length, sha256, archive_base64}`. Import returns `CheckpointReference` and
never restores the running match; explicit restore is queued. Exported archives
contain private authorization verifiers/save RAM and are operator-only, while
safe compatibility metadata remains readable by authorized players.

The pinned Python MCP client's maximum-size request/response path is checked
against the mounted Streamable HTTP endpoint using HTTPX ASGI transport. That
synthetic test uses a maximum-size export fixture and a deliberately corrupt
maximum-size upload to verify envelope handling. Other agent hosts may impose
smaller message limits; use a compatible trusted operator host for transfers.
No compatibility with another host is advertised by these checks.

## Operator debug tools

Start the API with `--enable-debug-api` and authenticate as the operator to expose
debug operations. Player credentials remain denied, and schemas or tool arguments
cannot enable debug access. The five tools wrap the existing serialized debug API:
named button presses and frame advances accept 1–600 frames; memory reads are
limited to 1–4,096 bytes; memory writes accept 1–256 bytes of canonical base64.
Memory addresses and ranges must remain inside GBA EWRAM or IWRAM.

Memory reads are revision checked and do not mutate the emulator. Button presses,
frame advances, writes, and reset return command receipts; wait for the terminal
result. A successful debug mutation deliberately invalidates tracked game identity
and leaves the match recovery required. Restore a compatible checkpoint explicitly
before resuming gameplay. Debug tools do not expose arbitrary bridge operations or
server paths.

## Verification and remaining scope

`tests/test_mcp_tools.py` covers actual MCP initialization/tool calls, SDK/HTTP
routing, shared synthetic-runtime queue execution, all six gameplay mappings,
queued Start, durable retries and request-ID conflicts, lost-response retry,
checkpoint create/list/inspect/export/import/restore, revocation, validation,
capacity, waits, and Python MCP client transfer envelopes. SDK tests verify that
oversized archive streams stop reading and close. Gameplay executors are controlled
fixtures in these checks; this is not live emulator play evidence.

State, screenshot, and debug operations have synthetic test coverage. The full
pre-commit gate, including pytest, passed with worker-thread filesystem access.
Authorized [resource notifications](MCP-NOTIFICATIONS.md) are implemented;
[Bounded `wait_for_turn`](MCP-TURN-WAIT.md) is implemented. The broader
authorization acceptance checks now cover every delivered surface, including
subscriptions; evidence is tracked in [Milestone 4](MILESTONE-4.org). Live debug
behavior against mGBA is not verified here.
Human/agent live play in both emulator modes remains later Milestone 4 verification.
