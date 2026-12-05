"""Review existing journal and mGBA checkpoints without starting a game."""

import hashlib
import json
import struct
import zlib
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_checkpoint_store import make_checkpoint
from test_state_validation import memory as memory  # noqa: PLC0414
from test_state_validation import snapshot

from aw2_lab.api.replay import create_replay_app
from aw2_lab.checkpoint_store import CheckpointStore
from aw2_lab.command_journal import JournalEvent, new_journal_entry
from aw2_lab.match_contract import CommandStatus, ErrorBody, ErrorCode
from aw2_lab.replay import ReplayError, open_replay


def png_checkpoint(memory, *, oversized=False):
    source = snapshot(memory)
    header = struct.pack("<I", 0x0100000B) + bytes(12)
    header += source.layout.profile.title.encode() + source.layout.profile.game_code.encode()
    raw = header.ljust(0x19000, b"\0") + source.iwram + source.ewram
    if oversized:
        raw += b"\0" * 1024
    compressed = zlib.compress(raw)
    chunk = b"gbAs" + compressed
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", len(compressed))
        + chunk
        + struct.pack(">I", zlib.crc32(chunk))
        + b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )


def saved_run(memory, root, *, oversized=False):
    first, _ = make_checkpoint(memory)
    match_id = first.match.match_id
    (root / "match.json").write_text(json.dumps({"match_id": str(match_id)}))
    store = CheckpointStore(root / "storage" / "checkpoints")
    state = png_checkpoint(memory, oversized=oversized)
    first = first.model_copy(
        update={
            "state_artifact": first.state_artifact.model_copy(
                update={"sha256": hashlib.sha256(state).hexdigest(), "size_bytes": len(state)}
            )
        }
    )
    latest = first.model_copy(
        update={"checkpoint_id": uuid4(), "match": first.match.model_copy(update={"revision": 2})}
    )
    store.save(first, state)
    store.save(latest, state)
    store.commit(latest.checkpoint_id)
    payload = {"player_slot": "slot_1", "action": {"kind": "end_turn"}}
    events = [
        ("start_match", {}, 0, 1, first.checkpoint_id),
        ("gameplay", payload, 1, 2, latest.checkpoint_id),
        ("gameplay", payload, 1, None, None),
        ("gameplay", payload, 0, None, None),
    ]
    lines = []
    for name, command, target, result, checkpoint_id in events:
        lines.append(
            new_journal_entry(
                event=JournalEvent.TERMINAL,
                command_id=uuid4(),
                request_id=uuid4(),
                match_id=match_id,
                checkpoint_id=checkpoint_id,
                operation_name=name,
                payload_fingerprint="0" * 64,
                payload=command,
                accepted_revision=target,
                expected_revision=target,
                status=CommandStatus.REJECTED if result is None else CommandStatus.COMPLETED,
                resulting_revision=result,
                error=ErrorBody(code=ErrorCode.STALE_REVISION, message="Stale revision")
                if result is None
                else None,
            ).model_dump_json()
        )
    journal = root / "storage" / "commands.jsonl"
    journal.write_text("\n".join(lines) + '\n{"incomplete":')
    return journal


def test_replay_uses_targeted_revision_and_does_not_write_to_the_run(memory, tmp_path):
    journal = saved_run(memory, tmp_path)
    original = journal.read_bytes()
    replay = open_replay(tmp_path, memory[0])
    start, turn, rejection, unavailable = replay.timeline.steps
    assert start.label == "Match start"
    assert start.turn.day == 1 and start.turn.player == 1
    assert turn.turn_boundary and turn.action.kind == "end_turn"
    assert (rejection.revision, rejection.error, rejection.has_board) == (1, "Stale revision", True)
    assert (unavailable.revision, unavailable.has_board) == (0, False)
    assert replay.timeline.warnings == ("An incomplete trailing journal record was ignored",)
    assert journal.read_bytes() == original
    state = replay.state(rejection.revision)
    assert state.summary.revision == 1
    assert state.observation.game_state.battle.value.map.width == 2
    assert state.observation.action_readiness == "blocked"
    assert state.observation.unit_identities


def test_replay_rejects_oversized_mgba_ram(memory, tmp_path):
    saved_run(memory, tmp_path, oversized=True)
    replay = open_replay(tmp_path, memory[0])
    with pytest.raises(ReplayError, match="oversized RAM"):
        replay.state(1)


def test_replay_endpoints_only_serve_authorized_read_only_views(memory, tmp_path):
    saved_run(memory, tmp_path)
    (tmp_path / "index.html").touch()
    replay = open_replay(tmp_path, memory[0])
    app = create_replay_app(replay, "private-test-replay", assets=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/replay/timeline").status_code == 401
        headers = {"Authorization": "Bearer private-test-replay"}
        timeline = client.get("/replay/timeline", headers=headers)
        assert timeline.status_code == 200
        assert timeline.headers["cache-control"] == "no-store"
        assert timeline.json()["steps"][2]["error"] == "Stale revision"
        state = client.get("/replay/positions/1", headers=headers)
        assert state.status_code == 200
        assert state.json()["summary"]["revision"] == 1
        assert "slot_credential_hashes" not in state.text
        assert client.get("/replay/positions/0", headers=headers).status_code == 404
        assert client.post("/replay/positions/1", headers=headers).status_code == 405
