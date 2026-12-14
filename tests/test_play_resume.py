"""Local play resume metadata, seat credentials, and launcher selection without a ROM."""

import asyncio
from unittest.mock import AsyncMock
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
    # resume_settings keeps the legacy gap unset; the launcher applies its
    # default (or the local-seat downgrade) before serving the run.
    assert play.resume_settings(args, run).thinking is None
    monkeypatch.setattr(play, "validate_runtime", lambda args: None)
    monkeypatch.setattr(play.shutil, "which", lambda executable: "/bin/pi")
    serve = AsyncMock()
    monkeypatch.setattr(play, "_serve_run", serve)
    await play.run(args, stop=asyncio.Event())
    assert serve.await_args.args[0].thinking == "medium"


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
