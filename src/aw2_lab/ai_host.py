"""Isolated Pi configuration shared by the example host and match launcher."""

from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import UUID

from aw2_lab.match_contract import PlayerSlot
from aw2_lab.pi_sandbox import (
    SANDBOX_URL,
    SANDBOX_WORK,
    local_token_limits,
    local_vision_models,
    sandbox_model,
    sandbox_model_config,
)
from aw2_lab.turn_brief import BriefFormat

COMPACT_AI_TOOLS = (
    "get_turn_brief",
    "play_action",
    "wait_for_command",
    "get_command",
    "get_state",
    "get_observation",
    "get_capabilities",
    "get_screenshot",
)
COMPACT_AI_INSTRUCTIONS = """
Pass `format: "compact"` to get_turn_brief and play_action. Compact briefs use
unit rows [unit_id, unit_type, tile, hp], purchase rows [unit_type, cost], and
movement rows [destination, path, can_capture]. Each purchase menu applies to
every tile in its facility group. A missing reachable_tiles means no verified
movement data; an empty list means no destinations. A missing turn_brief means
the action reply has no new brief.

capture_in_progress lists ready units already capturing a property.
If finishes_this_turn is true, an in-place move_capture with an empty path
can finish it. If that flag is absent, the outcome is unknown. Moving away
forfeits points_captured.

property_ownership rows are [tile, owner_slot, terrain_class], with owner 0
for neutral. A fourth element holds the capture points your own unit has
earned on that property when known. Use it to see who holds which properties
and how far your captures stand from finishing.

capture_opportunities rows are [unit_id, tile, path, owner_slot,
points_captured, finishes_this_turn, enemy_unit_ids]. Owner 0 is neutral.
An empty enemy_unit_ids list means no reply was found on the current board.
enemy_capture_threats rows are [enemy_unit_id, tile, owner_slot,
points_captured, interrupting_attacks]. Attack rows are [unit_id, firing_tile,
dealt, outcome]. An empty attack list means no interruption was identified.
reinforcement_options rows are [unit_id, destination, path, reason, objective,
enemy_unit_ids]. The objective is a property to approach, a friendly unit's
tile to support, or the production tile the move clears.
attack_damage rows are [target_unit_id, firing_tile, dealt, counterfire].
attack_comparisons rows are [target_unit_id, firing_tile, favored, alternative].
Each attacker is [unit_id, dealt, counterfire]. Use the unit brief for its path
and next-turn threats.
Damage ranges are [minimum, maximum] on the 100-internal-HP scale, and null
counterfire means it could not be estimated.

Tiles in compact replies are [x, y]. For action arguments, use the tool schema's
{"x": x, "y": y} objects. Copy every step in the path, excluding the starting
tile. Use the same action payload, revision, and request ID choice when retrying.
"""

# Pi preflights sibling calls in order before executing any of them. Admitting
# only the first call lets the next model response use its result.
_PI_TOOL_PACING = """\
export default function (pi) {
  let toolStarted = false;

  pi.on("turn_start", () => {
    toolStarted = false;
  });

  pi.on("tool_call", (event) => {
    if (!event.toolName.startsWith("mcp__aw2__")) return;
    if (toolStarted) {
      return {
        block: true,
        reason: "Use one AW2 tool per response. Read the first tool result before choosing another call.",
      };
    }
    toolStarted = true;
  });
}
"""


def prepare_pi(
    directory: Path,
    *,
    url: str,
    token: str,
    match_id: UUID,
    slot: PlayerSlot,
    executable: str,
    model: str | None,
    prompt: str,
    thinking: str | None = None,
    mcp_profile: BriefFormat = "compact",
    sandboxed: bool = False,
) -> tuple[list[str], dict[str, str]]:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    agent = directory / "agent"
    agent.mkdir(exist_ok=True, mode=0o700)
    pacing = agent / "aw2-tool-pacing.js"
    pacing.write_text(_PI_TOOL_PACING)
    server = {
        "url": url,
        "headers": {"Authorization": "Bearer ${AW2_PLAYER_TOKEN}"},
        "exposure": "direct",
        "description": "Play your assigned AW2 match",
    }
    command_directory = directory
    command_pacing = pacing.resolve()
    if sandboxed:
        provider_id, model_name = sandbox_model(model)
        server["url"] = SANDBOX_URL + "/mcp/"
        del server["headers"]
        local_vision = model_name in local_vision_models()
        context_window, max_tokens = (
            local_token_limits() if provider_id == "local" else (None, None)
        )
        (agent / "models.json").write_text(
            json.dumps(
                {
                    "providers": {
                        provider_id: sandbox_model_config(
                            provider_id,
                            model_name,
                            local_vision=local_vision,
                            context_window=context_window,
                            max_tokens=max_tokens,
                        )
                    }
                }
            )
            + "\n"
        )
        settings_content: dict[str, object] = {"transport": "sse"}
        if context_window is not None:
            # Pi's default compaction reserve (16384) and recent-history target
            # (20000) are sized for its assumed 128k window. Against a smaller
            # declared local window the reserve would push the compaction
            # threshold negative and the retained recent history could exceed the
            # whole window, so scale both to the window the server honors. The
            # retained target also stays 4096 tokens below the threshold so the
            # summary, system prompt, and tool definitions still fit the window.
            reserve_tokens = min(16384, context_window // 4)
            settings_content["compaction"] = {
                "reserveTokens": reserve_tokens,
                "keepRecentTokens": max(0, min(20000, context_window - reserve_tokens - 4096)),
            }
        (agent / "settings.json").write_text(json.dumps(settings_content) + "\n")
        (directory / "sessions").mkdir(exist_ok=True, mode=0o700)
        environment: dict[str, str] = {}
        command_directory = SANDBOX_WORK
        command_pacing = command_directory / "agent" / pacing.name
    else:
        provider = Path(os.environ.get("PI_CODING_AGENT_DIR", Path.home() / ".pi/agent"))
        for name in ("auth.json", "models.json"):
            source, target = provider / name, agent / name
            if source.exists() and not target.exists() and not target.is_symlink():
                target.symlink_to(source.resolve())
        environment = dict(os.environ, PI_CODING_AGENT_DIR=str(agent), AW2_PLAYER_TOKEN=token)
    (agent / "mcp.json").write_text(json.dumps({"mcpServers": {"aw2": server}}) + "\n")
    tools = "mcp__aw2__*"
    if mcp_profile == "compact":
        tools = ",".join(f"mcp__aw2__{name}" for name in COMPACT_AI_TOOLS)
        prompt += COMPACT_AI_INSTRUCTIONS
    command = [
        executable,
        "--no-extensions",
        "--extension",
        "builtin:mcp",
        "--extension",
        str(command_pacing),
        "--no-skills",
        "--no-prompt-templates",
        "--no-context-files",
        "--no-themes",
        "--no-builtin-tools",
        "--tools",
        tools,
        "--session-dir",
        str(command_directory / "sessions"),
        "--system-prompt",
        prompt + f"\nYour match ID is {match_id}. Your player slot is {slot.value}.\n",
    ]
    if model:
        command += ["--model", model]
    if thinking:
        command += ["--thinking", thinking]
    return command, environment
