"""Opt-in live acceptance of the shared starting-funds grant at match start."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path

import pytest

from aw2_lab.cold_boot import boot_fixed_versus_match
from aw2_lab.emulator import EmulatorLauncher, EmulatorMode, EmulatorSettings
from aw2_lab.match_contract import InitialFundsGrant, MatchRules, PlayerSlot
from aw2_lab.rom_profile import select_rom_profile

pytestmark = pytest.mark.skipif(
    os.environ.get("AW2_RUN_INITIAL_FUNDS_TESTS") != "1",
    reason="set AW2_RUN_INITIAL_FUNDS_TESTS=1 and AW2_ROM_PATH for live initial-funds acceptance",
)


@pytest.mark.parametrize("mode", ("headless", "windowed"))
def test_live_initial_funds_grant_adds_to_selected_balances(mode: str, tmp_path: Path) -> None:
    rom = Path(os.environ.get("AW2_ROM_PATH", "")).expanduser()
    assert rom.is_file(), "AW2_ROM_PATH must name the supported ROM"
    if mode == "windowed" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        pytest.skip("windowed acceptance requires a display")
    source_save = rom.with_suffix(".sav")
    source_hash = hashlib.sha256(source_save.read_bytes()).hexdigest()
    # Player 1 receives the shared grant on top of its day-one income; player 2
    # keeps its income-derived balance until its own turn starts.
    grant = InitialFundsGrant(amount=5000, slots=(PlayerSlot.SLOT_1,))
    selected_rules = MatchRules(initial_funds=grant)

    async def check() -> None:
        launcher = EmulatorLauncher(
            EmulatorSettings(rom_path=rom, mode=EmulatorMode(mode), suppress_emulator_output=True),
            isolate_saves=True,
        )
        try:
            await launcher.start()
            bridge = launcher.bridge
            assert bridge is not None
            result = await boot_fixed_versus_match(
                bridge,
                rom_path=rom,
                save_mode="existing",
                match_rules=selected_rules,
            )
            battle = result.game_state.battle.value
            assert battle is not None
            funds = {player.slot: player.funds for player in battle.players}
            # Red has already been paid one income at the playable boundary; the
            # grant adds on top of it instead of replacing it.
            day_one_income = selected_rules.starting_funds * sum(
                prop.owner_slot == 1 and prop.terrain_class in (6, 8, 10, 11, 14)
                for prop in battle.properties
            )
            assert funds[1] == 5000 + day_one_income
            # Blue has not had its turn start yet, so it keeps the zero day-1
            # balance even though the income rule still applies to it.
            assert funds[2] == 0
            screenshot = await bridge.screenshot()
            (tmp_path / "initial-funds.png").write_bytes(screenshot)
            (tmp_path / "evidence.json").write_text(
                json.dumps(
                    {
                        "initial_funds": grant.model_dump(mode="json"),
                        "observed_funds": funds,
                        "rom_sha256": select_rom_profile(rom).sha256,
                        "build": launcher.build_identity,
                        "mode": mode,
                        "frame": result.game_state.frame,
                        "screenshot_sha256": hashlib.sha256(screenshot).hexdigest(),
                        "source_save_sha256": source_hash,
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            )
        finally:
            await launcher.stop()

    asyncio.run(check())
    assert hashlib.sha256(source_save.read_bytes()).hexdigest() == source_hash
