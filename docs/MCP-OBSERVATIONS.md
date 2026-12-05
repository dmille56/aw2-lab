# MCP state, command, and screenshot observations

The MCP server now offers versioned state and command resources plus equivalent
state/observation tools for clients that only call tools. The resources are
`aw2://v1/matches/{match_id}/state` and
`aw2://v1/matches/{match_id}/commands/{command_id}`. Both return the existing
`StateResponse` / `CommandResult` JSON models, including settled lifecycle state,
readiness, unavailable decoder fields, terminal errors, and unknown values.

Every read resolves the bearer from the authenticated request context and goes
through the shared SDK and HTTP authorization facade. Player reads are restricted
to their own match. Reads do not enter the mutation queue, advance frames, or
change revisions. After reconnect, clients should read current state and command
status; MCP resource reads do not promise replay.

`get_screenshot(match_id, revision)` requires an explicit revision and only reads
the committed cached boundary image. The SDK verifies PNG content type/signature,
a 1 MiB bound, match ID, requested revision, and frame metadata from the same HTTP
response. MCP returns image content plus structured
`{contract_version, match_id, revision, frame, mime_type}` metadata. A missing
image or revision mismatch preserves the shared `observation_unavailable` error;
malformed or mismatched response metadata produces a sanitized protocol error.
No executing-frame screenshot is available through this tool.

`get_turn_brief` without a unit ID and the refreshed brief from `play_action`
can report up to four `capture_opportunities` on a settled, fog-off turn.
The list favors captures that can finish immediately, then tiles with no
estimated enemy attack, then enemy-owned properties. Each entry gives the
capturer, destination, legal path, owner (0 for neutral), accumulated points,
whether the capture can finish this turn, and enemy IDs that could attack
the capturer after the move. The list shows one candidate per tile. It
can show multiple alternatives for the same unit. Reread the brief after
acting because movement, occupancy, and threats can change.

`enemy_capture_threats` flags visible ongoing enemy captures that can finish
on that army's next turn at its current displayed HP with powers inactive.
Each threat includes up to four legal attacks whose forecast damage can prevent
completion. The compact rows are `[enemy_unit_id, tile, owner_slot,
points_captured, interrupting_attacks]`, with attacks given as
`[unit_id, firing_tile, dealt, outcome]`. A unit brief lists only that unit's
interrupting attacks. `guaranteed` applies to every forecast damage roll;
`possible` requires a favorable roll. The estimate uses one attack at a time
and assumes no enemy healing or newly activated powers. An empty attack list
means no interruption was identified with the available forecasts.

`purchase_targets` maps affordable unit names to potential target classes
(`air`, `ground`, and `naval`). An empty array indicates an unarmed unit.
With fog off, `enemy_air_units` and `enemy_airports` count opposing aircraft
and enemy-owned airports. These counts describe the current board.

Unit briefs attach immediate damage estimates to verified attack choices when
the necessary combat data is available. The standard format attaches `damage`
to the attack option. Compact `attack_damage` rows are
`[target_unit_id, firing_tile, dealt, counterfire]`. Each range is in internal
HP on the 100-HP scale and capped at remaining health. Counterfire uses the
defender's health after the attack. `[0, 0]` means no damage from counterfire,
while `null` means counterfire damage is unknown. Enemy replies describe
possible attacks on the next turn.

General briefs can also surface up to four `attack_comparisons` when two
ready units can attack the same target from the same empty firing tile.
The favored unit has a higher minimum damage, a lower maximum counterfire,
or both, with no tradeoff between those two bounds. Compact rows are
`[target_unit_id, firing_tile, favored, alternative]`, with each attacker
given as `[unit_id, dealt, counterfire]`. Use the unit brief to check the
path and next-turn threats before committing the tile.

General briefs can show up to four `reinforcement_options` on settled,
fog-off turns. These moves approach a neutral or enemy property, close
distance to a friendly unit near the enemy, or vacate an owned production
tile where a purchase is affordable. Compact rows are
`[unit_id, destination, path, reason, objective, enemy_unit_ids]`.
The list favors moves without a visible enemy reply and gives at most one
option per unit and destination. Reread the brief after each move.

ROM-independent checks use the mounted transport and a controlled executor. They
compare resource/tool state, read terminal command status, assert screenshots carry
the same revision/frame as the committed state, check cross-match denial, verify
an unavailable old boundary error, and confirm repeated reads leave the frame and
revision unchanged. The SDK tests reject forged response identity/revision. This
does not claim real display capture or live host image rendering; those remain in
the live Milestone 4 verification task.
