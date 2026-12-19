"""Opt-in mGBA acceptance of native computer opponents in `aw2-lab play`.

The human/computer and model/computer games prove that a computer-controlled
seat resolves its turns inside mGBA without a client credential, a client view,
or a model host, while the opponent seats keep playing normally.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import SecretStr

from aw2_lab import play
from aw2_lab.match_contract import CommandStatus, EndTurnAction, MatchLifecycle, PlayerSlot
from aw2_lab.sdk import AsyncAW2Client, WaitTimeout

pytestmark = pytest.mark.skipif(
    os.environ.get("AW2_RUN_MULTIPLAYER_TESTS") != "1",
    reason="set AW2_RUN_MULTIPLAYER_TESTS=1 and AW2_ROM_PATH for live play computer opponents",
)

_STUB_INDEX = '<meta name="aw2-local-launch" content="1">'
_TURN_TIMEOUT = 300.0


def _play_arguments(tmp_path: Path, mode: str, extra: list[str]) -> list[str]:
    rom = Path(os.environ.get("AW2_ROM_PATH", "")).expanduser()
    assert rom.is_file(), "AW2_ROM_PATH must name the supported ROM"
    assets = tmp_path / "client"
    assets.mkdir()
    # validate_client_assets only reads index.html metadata; the stub keeps the
    # acceptance independent of a built client while the server still serves it.
    (assets / "index.html").write_text(_STUB_INDEX)
    arguments = [
        mode,
        "--map",
        "bean_island",
        "--rom",
        str(rom),
        "--client-dist",
        str(assets),
        "--run-dir",
        str(tmp_path / "run"),
        "--no-browser",
        "--emulator-mode",
        "headless",
        "--startup-timeout",
        "300",
        *extra,
    ]
    profile = os.environ.get("AW2_SAVE_PROFILE_PATH")
    if profile:
        arguments += ["--save-profile", profile]
    return arguments


async def _wait_for_views(root: Path) -> dict[str, str]:
    path = root / "views.json"
    deadline = asyncio.get_running_loop().time() + 30
    while True:
        if path.is_file():
            return json.loads(path.read_text())
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError(f"{path} was never written")
        await asyncio.sleep(0.5)


def _control_types(state) -> dict[int, int]:
    battle = state.observation.game_state.battle.value
    assert battle is not None
    return {player.slot: player.control_type for player in battle.players}


def test_live_play_human_versus_computer(tmp_path: Path) -> None:
    """One human seat ends its turns while the computer seat plays inside mGBA."""
    args = play.parser().parse_args(
        _play_arguments(tmp_path, "pvp", ["--computer-slots", "slot_2"])
    )
    root = tmp_path / "run"
    stop = asyncio.Event()
    ready = asyncio.Event()
    match_ids: list[UUID] = []

    def on_ready(match_id: UUID) -> None:
        match_ids.append(match_id)
        ready.set()

    async def drive() -> None:
        await asyncio.wait_for(ready.wait(), 360)
        match_id = match_ids[0]
        base_url = json.loads((root / "match.json").read_text())["base_url"]
        credential = (root / "slot_1.token").read_text()
        async with AsyncAW2Client(base_url, credential=SecretStr(credential)) as client:
            state = await client.state(match_id)
            assert state.summary.lifecycle is MatchLifecycle.PLAYABLE
            assert [player.control for player in state.summary.configuration.players] == [
                "external",
                "computer",
            ]
            assert _control_types(state) == {1: 1, 2: 2}
            # End two opening turns from the human seat. Each wait_for_turn only
            # wakes after the computer seat resolved its own turn in mGBA.
            for _ in range(2):
                battle = state.observation.game_state.battle.value
                assert battle is not None and battle.active_player_slot == 1
                receipt = await client.submit(match_id, state.summary.revision, EndTurnAction())
                result = await client.wait_for_command(match_id, receipt.command_id, timeout=120)
                assert result.status is CommandStatus.COMPLETED
                state = await client.wait_for_turn(
                    match_id, PlayerSlot.SLOT_1, timeout=_TURN_TIMEOUT
                )
                assert state.summary.lifecycle is MatchLifecycle.PLAYABLE
            assert state.observation.game_state.battle.value.day == 3
            assert _control_types(state) == {1: 1, 2: 2}
        # The computer seat never receives a client view or join credential.
        views = await _wait_for_views(root)
        assert list(views) == ["Player 1"]
        assert views["Player 1"].startswith(base_url)
        assert "#launch=" in views["Player 1"]
        assert not (root / "slot_2.token").exists()

    async def check() -> None:
        task = asyncio.create_task(play.run(args, stop=stop, on_ready=on_ready))
        try:
            await asyncio.wait_for(drive(), 900)
        finally:
            stop.set()
            await asyncio.wait_for(task, 120)

    asyncio.run(check())


def test_live_play_model_versus_computer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A scripted model host plays one seat while the computer seat plays alone."""
    args = play.parser().parse_args(
        _play_arguments(
            tmp_path, "ai-vs-ai", ["--computer-slots", "slot_2", "--model", "provider/test-model"]
        )
    )
    root = tmp_path / "run"
    stop = asyncio.Event()
    ready = asyncio.Event()
    match_ids: list[UUID] = []
    hosts: list[PlayerSlot] = []
    final_states = []

    async def scripted_host(
        *, slot: PlayerSlot, token: str, match_id: UUID, base_url: str, stop: asyncio.Event, **_
    ) -> None:
        hosts.append(slot)
        async with AsyncAW2Client(base_url, credential=SecretStr(token)) as client:
            played = 0
            while played < 2 and not stop.is_set():
                try:
                    state = await client.wait_for_turn(match_id, slot, timeout=_TURN_TIMEOUT)
                except WaitTimeout:
                    continue
                if state.summary.lifecycle is not MatchLifecycle.PLAYABLE:
                    return
                battle = state.observation.game_state.battle.value if state.observation else None
                if battle is None or battle.active_player_slot != int(slot.value[-1]):
                    return
                receipt = await client.submit(match_id, state.summary.revision, EndTurnAction())
                result = await client.wait_for_command(match_id, receipt.command_id, timeout=120)
                assert result.status is CommandStatus.COMPLETED
                played += 1
            if played == 2:
                state = await client.state(match_id)
                final_states.append(state)
                stop.set()

    monkeypatch.setattr(play, "ai_player", scripted_host)
    monkeypatch.setattr(play.shutil, "which", lambda executable: "/nix/store/pi")

    def on_ready(match_id: UUID) -> None:
        match_ids.append(match_id)
        ready.set()

    async def check() -> None:
        task = asyncio.create_task(play.run(args, stop=stop, on_ready=on_ready))
        try:
            await asyncio.wait_for(ready.wait(), 360)
            await asyncio.wait_for(task, 900)
        finally:
            stop.set()
            await asyncio.wait_for(task, 120)

    asyncio.run(check())
    # Only the model seat got a host; the computer seat was never hosted.
    assert hosts == [PlayerSlot.SLOT_1]
    assert len(final_states) == 1
    state = final_states[0]
    assert state.summary.lifecycle is MatchLifecycle.PLAYABLE
    assert [player.control for player in state.summary.configuration.players] == [
        "external",
        "computer",
    ]
    assert _control_types(state) == {1: 1, 2: 2}
    battle = state.observation.game_state.battle.value
    assert battle is not None and battle.day == 3 and battle.active_player_slot == 1
    # The computer seat has neither a model host nor a client view, and the
    # model seat is hosted rather than viewed; only the read-only watch view
    # of the AI match stays available.
    views = json.loads((root / "views.json").read_text())
    assert set(views) == {"Watch (read only)"}
    assert not (root / "slot_2.token").exists()
