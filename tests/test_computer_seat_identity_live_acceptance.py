"""Opt-in mGBA acceptance of unit identity across automatic computer turns.

Computer seats resolve several AI actions inside one uncommitted resolution
window. This check verifies that intermediate identity sampling observes unit
destruction during those windows, so a same-type unit rebuilt into a freed
slot receives a fresh lifetime instead of inheriting the destroyed unit's
identity. The scenario is confirmed only when live play actually destroys a
unit and rebuilds the same type in its slot between two absorbed samples;
otherwise the run records that no triggering event occurred.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import SecretStr

from aw2_lab.action_navigation import ActionNavigator
from aw2_lab.cold_boot import boot_fixed_versus_match
from aw2_lab.emulator import EmulatorLauncher, EmulatorMode, EmulatorSettings
from aw2_lab.end_turn_executor import EndTurnActionExecutor
from aw2_lab.match_contract import (
    CommandRequest,
    EndTurnAction,
    InitialFundsGrant,
    MatchLifecycle,
    MatchRules,
    PlayerSlot,
)
from aw2_lab.match_observation import MatchObservationTracker
from aw2_lab.rom_profile import select_rom_profile
from aw2_lab.state_decoder import capture_game_state, capture_game_state_with_snapshot
from aw2_lab.state_model import GameState

pytestmark = pytest.mark.skipif(
    os.environ.get("AW2_RUN_MULTIPLAYER_TESTS") != "1",
    reason="set AW2_RUN_MULTIPLAYER_TESTS=1 and AW2_ROM_PATH for live identity sampling",
)

# Three computer seats fight across two teams while the single human seat stays
# passive, so every end turn resolves a long window of CPU combat and purchases.
_COMPUTER_SLOTS = (2, 3, 4)
_TEAM_IDS = (0, 0, 1, 1)
_CO_IDS = ("andy", "max", "sami", "flak")
_END_TURNS = 6


def test_live_identity_sampling_across_computer_turns(tmp_path: Path) -> None:
    rom = Path(os.environ.get("AW2_ROM_PATH", "")).expanduser()
    assert rom.is_file(), "AW2_ROM_PATH must name the supported ROM"
    profile_env = os.environ.get("AW2_SAVE_PROFILE_PATH")
    save_profile = Path(profile_env).expanduser() if profile_env else None
    source_save = save_profile if save_profile is not None else rom.with_suffix(".sav")

    async def check() -> None:
        launcher = EmulatorLauncher(
            EmulatorSettings(
                rom_path=rom,
                mode=EmulatorMode.HEADLESS,
                suppress_emulator_output=True,
                save_profile_path=save_profile,
            ),
            isolate_saves=True,
        )
        try:
            await launcher.start()
            bridge = launcher.bridge
            assert bridge is not None
            result = await boot_fixed_versus_match(
                bridge,
                rom_path=rom,
                co_ids=_CO_IDS,
                team_ids=_TEAM_IDS,
                map_id="four_corners",
                save_mode="existing",
                computer_slots=_COMPUTER_SLOTS,
                match_rules=MatchRules(
                    initial_funds=InitialFundsGrant(
                        amount=20_000,
                        slots=tuple(PlayerSlot(f"slot_{slot}") for slot in range(1, 5)),
                    )
                ),
            )
            battle = result.game_state.battle.value
            assert battle is not None
            assert {player.slot: player.control_type for player in battle.players} == {
                1: 1,
                2: 2,
                3: 2,
                4: 2,
            }

            async def observe() -> GameState:
                return await capture_game_state(bridge, rom_path=rom)

            async def observe_snapshot():
                return await capture_game_state_with_snapshot(bridge, rom_path=rom)

            tracker = MatchObservationTracker(uuid4())
            observation = tracker.commit_boundary(result.game_state)
            executor = EndTurnActionExecutor(
                ActionNavigator(bridge, observe, snapshot_observer=observe_snapshot), tracker
            )

            absorbed_samples = 0
            probe_absorbed = 0
            # reference -> (unit_type, frame) from the most recent absorbed sample
            last_seen: dict[int, tuple[int, int]] = {}
            destroyed: dict[int, tuple[int, int]] = {}
            rebuild_events: list[dict[str, object]] = []
            destroy_events: list[dict[str, object]] = []
            committed_rotations: list[dict[str, object]] = []
            checked_events = 0
            offered: list[dict[str, object]] = []
            probes: list[dict[str, object]] = []
            inner_observe = tracker.observe_intermediate
            inner_observations = tracker.observe_observations

            def record(frame: int, present: dict[int, int]) -> None:
                for reference in sorted(last_seen.keys() - present.keys()):
                    unit_type, _ = last_seen.pop(reference)
                    destroyed[reference] = (unit_type, frame)
                    destroy_events.append(
                        {"reference": reference, "unit_type": unit_type, "frame": frame}
                    )
                for reference, unit_type in sorted(present.items()):
                    fallen = destroyed.pop(reference, None)
                    if fallen is not None and fallen[0] == unit_type:
                        rebuild_events.append(
                            {
                                "reference": reference,
                                "unit_type": unit_type,
                                "destroyed_frame": fallen[1],
                                "rebuilt_frame": frame,
                            }
                        )
                    last_seen[reference] = (unit_type, frame)

            def instrumented_observe(state: GameState) -> bool:
                # The executor's sampler folds the tracker's observers directly, so
                # wrap the instance attributes to record what each window offers.
                nonlocal absorbed_samples
                offered.append(
                    {
                        "frame": state.frame,
                        "phase": state.lifecycle.phase.value,
                        "battle": state.battle.status.value,
                    }
                )
                absorbed = inner_observe(state)
                if not absorbed:
                    return False
                absorbed_samples += 1
                live = state.battle.value
                assert live is not None
                record(state.frame, {unit.reference: unit.unit_type for unit in live.units})
                return True

            def instrumented_observations(frame: int, observations) -> bool:
                nonlocal probe_absorbed
                probes.append({"frame": frame, "count": len(tuple(observations))})
                absorbed = inner_observations(frame, observations)
                if absorbed:
                    probe_absorbed += 1
                    record(frame, {item.reference: item.unit_type for item in observations})
                return absorbed

            tracker.observe_intermediate = instrumented_observe
            tracker.observe_observations = instrumented_observations

            turn_frames: list[int] = []
            for turn_index in range(_END_TURNS):
                turn_frames.append(observation.game_state.frame)
                pre_window = {
                    item.reference: item.identity_id for item in observation.unit_identities
                }
                request = CommandRequest(
                    match_id=observation.match_id,
                    player_slot=PlayerSlot.SLOT_1,
                    credential=SecretStr("x" * 43),
                    request_id=uuid4(),
                    expected_revision=observation.revision,
                    action=EndTurnAction(),
                )
                outcome = await executor.execute(request, observation)
                assert outcome.lifecycle is MatchLifecycle.PLAYABLE
                observation = outcome.observation
                following = observation.game_state.battle.value
                assert following is not None
                assert following.active_player_slot == 1
                assert following.day == battle.day + 1 + turn_index
                # Every committed boundary keeps one distinct lifetime per unit.
                identities = [item.identity_id for item in observation.unit_identities]
                assert len(set(identities)) == len(identities)
                # Judge each rebuild event against the boundary that follows it.
                for event in rebuild_events[checked_events:]:
                    checked_events = len(rebuild_events)
                    reference = event["reference"]
                    if reference not in pre_window:
                        continue
                    current = next(
                        (
                            item.identity_id
                            for item in observation.unit_identities
                            if item.reference == reference
                        ),
                        None,
                    )
                    if current is None:
                        # A replacement destroyed again before this boundary has
                        # no committed identity left to rotate.
                        committed_rotations.append({**event, "rotated": None})
                        continue
                    rotated = current != pre_window[reference]
                    committed_rotations.append({**event, "rotated": rotated})

            evidence = {
                "map_id": "four_corners",
                "computer_slots": list(_COMPUTER_SLOTS),
                "end_turns": _END_TURNS,
                "absorbed_samples": absorbed_samples,
                "probe_absorbed": probe_absorbed,
                "probes": probes,
                "offered_samples": offered,
                "turn_frames": turn_frames,
                "rebuild_events": rebuild_events,
                "destroy_events": destroy_events,
                "committed_rotations": committed_rotations,
                "final_revision": observation.revision,
                "rom_sha256": select_rom_profile(rom).sha256,
                "save_sha256": (
                    hashlib.sha256(source_save.read_bytes()).hexdigest()
                    if source_save.is_file()
                    else None
                ),
                "build": launcher.build_identity,
                "frame": observation.game_state.frame,
            }
            (tmp_path / "identity-sampling-evidence.json").write_text(
                json.dumps(evidence, indent=2) + "\n"
            )
            # The sampler must have folded live snapshots or raw probes during the
            # CPU windows.
            assert absorbed_samples > 0 or probe_absorbed > 0
            # Any observed destroy-and-same-type-rebuild must rotate the lifetime,
            # unless the replacement was destroyed again before the boundary.
            for rotation in committed_rotations:
                assert rotation["rotated"] in (None, True)
        finally:
            await launcher.stop()

    asyncio.run(check())
