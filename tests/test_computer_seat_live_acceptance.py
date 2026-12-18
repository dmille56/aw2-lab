"""Opt-in mGBA acceptance of native computer-controlled seats in Versus setup."""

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
    MatchLifecycle,
    PlayerSlot,
)
from aw2_lab.match_observation import MatchObservationTracker
from aw2_lab.rom_profile import select_rom_profile
from aw2_lab.state_decoder import capture_game_state, capture_game_state_with_snapshot

pytestmark = pytest.mark.skipif(
    os.environ.get("AW2_RUN_MULTIPLAYER_TESTS") != "1",
    reason="set AW2_RUN_MULTIPLAYER_TESTS=1 and AW2_ROM_PATH for live computer seats",
)


@pytest.mark.parametrize("mode", ("headless", "windowed"))
@pytest.mark.parametrize(
    ("map_id", "co_ids", "team_ids", "computer_slots", "expected_controls"),
    [
        ("bean_island", ("andy", "max"), (0, 1), (2,), {1: 1, 2: 2}),
        # Regression: a computer seat before the first external seat resolves its
        # opening turn during cold boot, before the first external dispatch.
        ("bean_island", ("andy", "max"), (0, 1), (1,), {1: 2, 2: 1}),
        # Regression: opening income is measured from the first external seat,
        # not slot 1. Kita Straight gives the two seats different property
        # counts, so a slot-1 income check would reject a valid match.
        ("kita_straight", ("andy", "max"), (0, 1), (1,), {1: 2, 2: 1}),
        (
            "four_corners",
            ("andy", "max", "sami", "flak"),
            (0, 0, 1, 1),
            (2, 3),
            {1: 1, 2: 2, 3: 2, 4: 1},
        ),
    ],
)
def test_live_computer_seat_setup_and_handoffs(
    mode: str,
    map_id: str,
    co_ids: tuple[str, ...],
    team_ids: tuple[int, ...],
    computer_slots: tuple[int, ...],
    expected_controls: dict[int, int],
    tmp_path: Path,
) -> None:
    rom = Path(os.environ.get("AW2_ROM_PATH", "")).expanduser()
    assert rom.is_file(), "AW2_ROM_PATH must name the supported ROM"
    if mode == "windowed" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        pytest.skip("windowed acceptance requires a display")
    profile_env = os.environ.get("AW2_SAVE_PROFILE_PATH")
    save_profile = Path(profile_env).expanduser() if profile_env else None
    source_save = save_profile if save_profile is not None else rom.with_suffix(".sav")

    async def check() -> None:
        launcher = EmulatorLauncher(
            EmulatorSettings(
                rom_path=rom,
                mode=EmulatorMode(mode),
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
                co_ids=co_ids,
                team_ids=team_ids,
                map_id=map_id,
                save_mode="existing",
                computer_slots=computer_slots,
            )
            battle = result.game_state.battle.value
            assert battle is not None
            # The setup screen and decoded battle state agree on the requested
            # human/computer assignments.
            assert {player.slot: player.control_type for player in battle.players} == (
                expected_controls
            )
            first_external = min(
                slot for slot in range(1, len(co_ids) + 1) if slot not in computer_slots
            )
            assert battle.active_player_slot == first_external
            assert battle.day == 1
            screenshot = await bridge.screenshot()
            (tmp_path / "computer-seat-ready.png").write_bytes(screenshot)

            tracker = MatchObservationTracker(uuid4())
            observation = tracker.commit_boundary(result.game_state)

            async def observe():
                return await capture_game_state(bridge, rom_path=rom)

            async def observe_snapshot():
                return await capture_game_state_with_snapshot(bridge, rom_path=rom)

            executor = EndTurnActionExecutor(
                ActionNavigator(bridge, observe, snapshot_observer=observe_snapshot), tracker
            )

            async def end_turn(slot: int):
                nonlocal observation
                request = CommandRequest(
                    match_id=observation.match_id,
                    player_slot=PlayerSlot(f"slot_{slot}"),
                    credential=SecretStr("x" * 43),
                    request_id=uuid4(),
                    expected_revision=observation.revision,
                    action=EndTurnAction(),
                )
                outcome = await executor.execute(request, observation)
                assert outcome.lifecycle is MatchLifecycle.PLAYABLE
                observation = outcome.observation
                return observation.game_state.battle.value

            # Ending the opening human turn resolves every computer seat
            # automatically before the next external dispatch boundary.
            if len(co_ids) == 2:
                following = await end_turn(first_external)
                assert (following.active_player_slot, following.day) == (first_external, 2)
            else:
                following = await end_turn(1)
                assert (following.active_player_slot, following.day) == (4, 1)
                following = await end_turn(4)
                assert (following.active_player_slot, following.day) == (1, 2)

            # A saved state restores the computer seat assignments.
            checkpoint = await bridge.save_state_buffer()
            await bridge.advance_frames(120)
            await bridge.load_state_buffer(checkpoint)
            restored = await observe()
            restored_battle = restored.battle.value
            assert restored_battle is not None
            assert {player.slot: player.control_type for player in restored_battle.players} == (
                expected_controls
            )
            (tmp_path / "evidence.json").write_text(
                json.dumps(
                    {
                        "map_id": map_id,
                        "computer_slots": list(computer_slots),
                        "controls": expected_controls,
                        "rom_sha256": select_rom_profile(rom).sha256,
                        "save_sha256": (
                            hashlib.sha256(source_save.read_bytes()).hexdigest()
                            if source_save.is_file()
                            else None
                        ),
                        "build": launcher.build_identity,
                        "mode": mode,
                        "frame": restored.frame,
                        "screenshot_sha256": hashlib.sha256(screenshot).hexdigest(),
                    },
                    indent=2,
                )
                + "\n"
            )
        finally:
            await launcher.stop()

    asyncio.run(check())
