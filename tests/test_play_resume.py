"""Local play resume metadata, seat credentials, and launcher selection without a ROM."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from test_authorization import claim, create, invite, token
from test_checkpoint_store import make_checkpoint
from test_state_validation import memory as memory  # noqa: PLC0414

from aw2_lab import play
from aw2_lab.authorization import AuthorizationService
from aw2_lab.checkpoint_store import CheckpointStore
from aw2_lab.match_contract import MatchLifecycle, PlayerSlot
from aw2_lab.play_resume import (
    HostSettings,
    ResumeError,
    RunMetadata,
    load_play_run,
    lock_play_run,
    replace_private_file,
)


@pytest.fixture
def saved_match(memory, tmp_path):
    auth = AuthorizationService(tmp_path / "storage" / "authorization.json", token("o"))
    match = create(auth)
    replace_private_file(tmp_path / "operator", token("o").get_secret_value())
    for slot, invitation, secret in (
        (PlayerSlot.SLOT_1, token("i"), token("p")),
        (PlayerSlot.SLOT_2, token("j"), token("q")),
    ):
        invite(auth, match.match_id, slot, secret=invitation)
        claim(auth, match.match_id, slot, invitation=invitation, credential=secret)
        replace_private_file(tmp_path / f"{slot.value}.token", secret.get_secret_value())
    manifest, state = make_checkpoint(memory, match_id=match.match_id)
    store = CheckpointStore(tmp_path / "storage" / "checkpoints")
    store.save(manifest, state)
    store.commit(manifest.checkpoint_id)
    auth.record_boundary(manifest.match)
    metadata = RunMetadata(
        match_id=match.match_id,
        base_url="http://127.0.0.1:42002",
        previous_ports=(42001,),
        mode="ai-vs-player",
        bridge_port=42003,
        bridge_instance="test",
        host_settings=HostSettings(
            human_slot=2,
            models={PlayerSlot.SLOT_1: "provider/original"},
            thinking="low",
            ai_mcp_profile="compact",
            ai_turn_timeout=70.0,
            ai_turn_attempts=2,
        ),
    )
    replace_private_file(tmp_path / "match.json", metadata.model_dump_json())
    return metadata, store, manifest, state


@pytest.mark.anyio
async def test_resume_reuses_the_original_match_and_ai_seat(saved_match, tmp_path, monkeypatch):
    metadata, _, manifest, _ = saved_match
    old_logs = tmp_path / "slot_1"
    old_logs.mkdir()
    (old_logs / "turn-9.jsonl").write_text("previous turn")
    (old_logs / "turn-11.jsonl").write_text("interrupted turn")
    args = play.resume_parser().parse_args([str(tmp_path), "--no-browser"])
    monkeypatch.setattr(play, "validate_runtime", lambda args: None)
    monkeypatch.setattr(play.shutil, "which", lambda executable: "/bin/pi")
    serve = AsyncMock()
    monkeypatch.setattr(play, "_serve_run", serve)

    await play.run(args, stop=asyncio.Event())

    options, path, config, resumed, models, executable, _ = serve.await_args.args
    assert path == tmp_path
    assert resumed.metadata == metadata
    assert resumed.manifest == manifest
    assert resumed.ports == (42001, 42002)
    assert resumed.last_log_number == 11
    assert resumed.credentials == {
        PlayerSlot.SLOT_1: token("p").get_secret_value(),
        PlayerSlot.SLOT_2: token("q").get_secret_value(),
    }
    assert config.players[0].co_id == manifest.match.configuration.player_1_co
    assert (options.mode, options.human_slot, options.thinking, options.ai_turn_attempts) == (
        "ai-vs-player",
        2,
        "low",
        2,
    )
    assert options.ai_mcp_profile == "compact"
    assert options.ai_turn_timeout == 70
    assert models == {PlayerSlot.SLOT_1: "provider/original"}
    assert executable == "/bin/pi"
    assert (old_logs / "turn-11.jsonl").read_text() == "interrupted turn"


def test_resume_keeps_a_recorded_standard_profile(saved_match, tmp_path):
    metadata, *_ = saved_match
    settings = metadata.host_settings.model_copy(update={"ai_mcp_profile": "standard"})
    replace_private_file(
        tmp_path / "match.json",
        metadata.model_copy(update={"host_settings": settings}).model_dump_json(),
    )
    run = load_play_run(tmp_path)
    args = play.resume_parser().parse_args([str(tmp_path)])
    # The launcher now defaults new runs to compact, but this saved run
    # recorded standard and must keep playing with standard.
    assert play.resume_settings(args, run).ai_mcp_profile == "standard"


@pytest.mark.anyio
async def test_resume_keeps_native_computer_seats_without_credentials(
    saved_match, tmp_path, monkeypatch
):
    metadata, store, manifest, state = saved_match
    configuration = manifest.match.configuration.model_copy(
        update={"computer_slots": (PlayerSlot.SLOT_2,)}
    )
    computer_manifest = manifest.model_copy(
        update={
            "checkpoint_id": uuid4(),
            "match": manifest.match.model_copy(update={"configuration": configuration}),
        }
    )
    store.save(computer_manifest, state)
    store.commit(computer_manifest.checkpoint_id)
    # A native computer seat never joins, so it has no private credential file.
    (tmp_path / "slot_2.token").unlink()
    replace_private_file(
        tmp_path / "match.json",
        metadata.model_copy(
            update={
                "mode": "pvp",
                "host_settings": HostSettings(
                    human_slot=1,
                    models={},
                    thinking="medium",
                    ai_mcp_profile="compact",
                    ai_turn_timeout=600.0,
                    ai_turn_attempts=3,
                ),
            }
        ).model_dump_json(),
    )
    run = load_play_run(tmp_path)
    assert run.credentials == {PlayerSlot.SLOT_1: token("p").get_secret_value()}

    monkeypatch.setattr(play, "validate_runtime", lambda args: None)
    serve = AsyncMock()
    monkeypatch.setattr(play, "_serve_run", serve)
    args = play.resume_parser().parse_args([str(tmp_path), "--no-browser"])
    await play.run(args, stop=asyncio.Event())
    _options, _path, config, resumed, models, executable, _ = serve.await_args.args
    assert [player.control for player in config.players] == ["external", "computer"]
    assert resumed.credentials == {PlayerSlot.SLOT_1: token("p").get_secret_value()}
    # The computer seat needs no model host or client credential on resume.
    assert models == {} and executable is None


@pytest.mark.anyio
async def test_resume_uses_launcher_default_when_legacy_settings_have_no_thinking(
    saved_match, tmp_path, monkeypatch
):
    metadata, *_ = saved_match
    replace_private_file(
        tmp_path / "match.json",
        metadata.model_dump_json(exclude={"host_settings": {"thinking"}}),
    )
    run = load_play_run(tmp_path)
    assert run.metadata.host_settings.thinking is None
    args = play.resume_parser().parse_args([str(tmp_path)])
    # resume_settings keeps the legacy gap unset; the launcher resolves the
    # effective level per seat before serving the run.
    assert play.resume_settings(args, run).thinking is None
    monkeypatch.setattr(play, "validate_runtime", lambda args: None)
    monkeypatch.setattr(play.shutil, "which", lambda executable: "/bin/pi")
    serve = AsyncMock()
    monkeypatch.setattr(play, "_serve_run", serve)
    await play.run(args, stop=asyncio.Event())
    seat_thinking = serve.await_args.kwargs["seat_thinking"]
    assert seat_thinking and set(seat_thinking.values()) == {"medium"}


async def _resume_run(tmp_path, monkeypatch, argv):
    """Resume the saved match with argv and return the served seat levels."""
    monkeypatch.setattr(play, "validate_runtime", lambda args: None)
    monkeypatch.setattr(play.shutil, "which", lambda executable: "/bin/pi")
    serve = AsyncMock()
    monkeypatch.setattr(play, "_serve_run", serve)
    args = play.resume_parser().parse_args([str(tmp_path), "--no-browser", *argv])
    await play.run(args, stop=asyncio.Event())
    return serve.await_args.kwargs["seat_thinking"]


@pytest.mark.anyio
async def test_resume_keeps_saved_per_seat_levels_for_unchanged_seats(
    saved_match, tmp_path, monkeypatch
):
    metadata, *_ = saved_match
    settings = metadata.host_settings.model_copy(
        update={"thinking": None, "seat_thinking": {PlayerSlot.SLOT_1: "high"}}
    )
    replace_private_file(
        tmp_path / "match.json",
        metadata.model_copy(update={"host_settings": settings}).model_dump_json(),
    )
    # The saved per-seat level survives the resume instead of being
    # re-derived from today's launcher default.
    assert await _resume_run(tmp_path, monkeypatch, []) == {PlayerSlot.SLOT_1: "high"}


@pytest.mark.anyio
async def test_resume_explicit_thinking_overrides_saved_seats(saved_match, tmp_path, monkeypatch):
    metadata, *_ = saved_match
    settings = metadata.host_settings.model_copy(
        update={"thinking": None, "seat_thinking": {PlayerSlot.SLOT_1: "high"}}
    )
    replace_private_file(
        tmp_path / "match.json",
        metadata.model_copy(update={"host_settings": settings}).model_dump_json(),
    )
    # An explicit --thinking keeps precedence over the saved per-seat levels.
    assert await _resume_run(tmp_path, monkeypatch, ["--thinking", "low"]) == {
        PlayerSlot.SLOT_1: "low"
    }


@pytest.mark.anyio
async def test_resume_reresolves_seats_whose_model_changed(saved_match, tmp_path, monkeypatch):
    metadata, *_ = saved_match
    settings = metadata.host_settings.model_copy(
        update={"thinking": None, "seat_thinking": {PlayerSlot.SLOT_1: "off"}}
    )
    replace_private_file(
        tmp_path / "match.json",
        metadata.model_copy(update={"host_settings": settings}).model_dump_json(),
    )
    # Replacing the seat model drops the saved level; the seat resolves from
    # the launcher default again instead of keeping a level meant for another
    # model.
    assert await _resume_run(tmp_path, monkeypatch, ["--model", "provider/other"]) == {
        PlayerSlot.SLOT_1: "medium"
    }


@pytest.mark.anyio
async def test_resume_sandboxing_a_local_seat_records_the_policy_level(
    saved_match, tmp_path, monkeypatch
):
    metadata, *_ = saved_match
    settings = metadata.host_settings.model_copy(
        update={
            "thinking": None,
            "models": {PlayerSlot.SLOT_1: "local/model"},
            "seat_thinking": {PlayerSlot.SLOT_1: "medium"},
        }
    )
    replace_private_file(
        tmp_path / "match.json",
        metadata.model_copy(update={"host_settings": settings}).model_dump_json(),
    )

    class Sandbox:
        executable = Path("/nix/store/sandboxed-pi")

        async def check_provider_auth(self):
            return None

    monkeypatch.setattr(play, "PiSandbox", SimpleNamespace(load=Mock(return_value=Sandbox())))
    # The seat saved medium before the run opted into the sandbox on resume.
    # Pi clamps local models to off, so the saved level must not win over the
    # policy level resolved for the now-sandboxed seat.
    assert await _resume_run(tmp_path, monkeypatch, ["--sandbox-pi"]) == {PlayerSlot.SLOT_1: "off"}


@pytest.mark.anyio
async def test_resume_inherited_level_does_not_reject_a_sandboxed_local_seat(
    saved_match, tmp_path, monkeypatch
):
    metadata, *_ = saved_match
    settings = metadata.host_settings.model_copy(
        update={
            "thinking": "high",
            "models": {PlayerSlot.SLOT_1: "hosted/model"},
            "seat_thinking": {PlayerSlot.SLOT_1: "high"},
        }
    )
    replace_private_file(
        tmp_path / "match.json",
        metadata.model_copy(update={"host_settings": settings}).model_dump_json(),
    )

    class Sandbox:
        executable = Path("/nix/store/sandboxed-pi")

        async def check_provider_auth(self):
            return None

    monkeypatch.setattr(play, "PiSandbox", SimpleNamespace(load=Mock(return_value=Sandbox())))
    # The saved run requested high for a hosted seat. Replacing the model
    # with a local one on a sandboxed resume must not reject the inherited
    # level: the seat records the policy off instead.
    assert await _resume_run(tmp_path, monkeypatch, ["--sandbox-pi", "--model", "local/model"]) == {
        PlayerSlot.SLOT_1: "off"
    }


@pytest.mark.anyio
async def test_resume_replaced_hosted_model_keeps_the_inherited_level(
    saved_match, tmp_path, monkeypatch
):
    metadata, *_ = saved_match
    settings = metadata.host_settings.model_copy(
        update={
            "thinking": "high",
            "models": {PlayerSlot.SLOT_1: "hosted/model-a"},
            "seat_thinking": {PlayerSlot.SLOT_1: "high"},
        }
    )
    replace_private_file(
        tmp_path / "match.json",
        metadata.model_copy(update={"host_settings": settings}).model_dump_json(),
    )

    class Sandbox:
        executable = Path("/nix/store/sandboxed-pi")

        async def check_provider_auth(self):
            return None

    monkeypatch.setattr(play, "PiSandbox", SimpleNamespace(load=Mock(return_value=Sandbox())))
    # Replacing a hosted model mid-run must not discard the run's explicit
    # level: the inherited setting resolves the replacement seat.
    assert await _resume_run(
        tmp_path, monkeypatch, ["--sandbox-pi", "--model", "hosted/model-b"]
    ) == {PlayerSlot.SLOT_1: "high"}


def test_resume_legacy_mixed_run_requires_the_original_seat(saved_match, tmp_path):
    metadata, *_ = saved_match
    replace_private_file(
        tmp_path / "match.json",
        metadata.model_copy(update={"host_settings": None}).model_dump_json(),
    )
    run = load_play_run(tmp_path)
    with pytest.raises(ResumeError, match="original --human-slot"):
        play.resume_settings(play.resume_parser().parse_args([str(tmp_path)]), run)
    options = play.resume_parser().parse_args(
        [str(tmp_path), "--human-slot", "2", "--model", "provider/legacy"]
    )
    assert play.resume_settings(options, run).model == "provider/legacy"


def test_resume_rejects_completed_match_and_swapped_credentials(saved_match, tmp_path):
    _, store, manifest, state = saved_match
    replace_private_file(tmp_path / "slot_1.token", token("q").get_secret_value())
    with pytest.raises(ResumeError, match="does not belong to slot_1"):
        load_play_run(tmp_path)

    finished = manifest.model_copy(
        update={
            "checkpoint_id": uuid4(),
            "match": manifest.match.model_copy(update={"lifecycle": MatchLifecycle.FINISHED}),
        }
    )
    store.save(finished, state)
    store.commit(finished.checkpoint_id)
    with pytest.raises(ResumeError, match="aw2-lab replay"):
        load_play_run(tmp_path)


def test_run_lock_and_previously_used_ports_are_exclusive(tmp_path):
    with (
        lock_play_run(tmp_path),
        pytest.raises(ResumeError, match="already using"),
        lock_play_run(tmp_path),
    ):
        pytest.fail("Acquired an active run's lock")
    with lock_play_run(tmp_path):
        pass
    with pytest.raises(ResumeError, match="fresh HTTP port"):
        play.bind_resume_port(42001, (42001, 42002))
