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
from aw2_lab.replay_thinking import TURN_BRIEF_MARKER, index_thinking_logs, read_ai_usage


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
        assert timeline.json()["ai_usage"] is None
        state = client.get("/replay/positions/1", headers=headers)
        assert state.status_code == 200
        assert state.json()["summary"]["revision"] == 1
        assert "slot_credential_hashes" not in state.text
        assert client.get("/replay/positions/0", headers=headers).status_code == 404
        assert client.post("/replay/positions/1", headers=headers).status_code == 405


def pi_message(role, content, *, kind="message_end"):
    return {"type": kind, "message": {"role": role, "content": content}}


def pi_brief(slot, revision):
    brief = json.dumps({"player_slot": slot, "revision": revision})
    return pi_message("user", [{"type": "text", "text": TURN_BRIEF_MARKER + brief}])


def pi_thinking(text, **kwargs):
    return pi_message(
        "assistant",
        [{"type": "thinking", "thinking": text, "thinkingSignature": "ignored signature"}],
        **kwargs,
    )


def write_pi_log(root, slot, name, *events):
    path = root / slot / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("\n".join(json.dumps(event) for event in events) + "\n")
    return path


def assistant_usage(response_id, *, model=None, cost=None, provider_total=False):
    return {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "responseId": response_id,
            "provider": "provider",
            "model": model,
            "usage": {"cost": {"total": cost, "totalFromProvider": provider_total}},
        },
    }


def test_replay_timeline_reports_models_and_partial_costs(memory, tmp_path):
    saved_run(memory, tmp_path)
    match_file = tmp_path / "match.json"
    metadata = json.loads(match_file.read_text())
    metadata["host_settings"] = {
        "models": {"slot_1": "provider/fallback", "slot_2": "provider/model-only"},
        "thinking": "high",
    }
    match_file.write_text(json.dumps(metadata))
    (tmp_path / "operator").write_text("private-operator")
    (tmp_path / "index.html").touch()
    session = {"type": "session", "id": metadata["match_id"]}
    first = assistant_usage("first", model="one", cost=0.001)
    write_pi_log(
        tmp_path,
        "slot_1",
        "turn-1.jsonl",
        session,
        pi_brief("slot_1", 1),
        first,
        first,
        assistant_usage("missing-price", model="private-operator/replay-token", cost=0),
    )
    # A resumed attempt at the same position contributes costs even when
    # multiple logs prevent choosing one source for the thinking excerpt.
    write_pi_log(
        tmp_path,
        "slot_1",
        "turn-2.jsonl",
        session,
        pi_brief("slot_1", 1),
        assistant_usage("retry", model="two", cost=0.002),
    )
    write_pi_log(
        tmp_path,
        "slot_1",
        "turn-3.jsonl",
        {"type": "session", "id": str(uuid4())},
        pi_brief("slot_1", 1),
        assistant_usage("foreign", model="other-match", cost=5),
    )
    app = create_replay_app(open_replay(tmp_path, memory[0]), "replay-token", assets=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.get("/replay/timeline", headers={"Authorization": "Bearer replay-token"})
    assert response.status_code == 200
    usage = response.json()["ai_usage"]
    assert usage["estimated_cost"] == "$0.003000 (partial)"
    first_player, second_player = usage["players"]
    assert first_player["slot"] == "slot_1"
    assert first_player["models"] == [
        "provider/one",
        "provider/[redacted]/[redacted]",
        "provider/two",
    ]
    assert first_player["configured_model"] is False
    assert first_player["estimated_cost"] == "$0.003000 (partial)"
    assert first_player["thinking"] == "high"
    assert second_player["slot"] == "slot_2"
    assert second_player["models"] == ["provider/model-only"]
    assert second_player["configured_model"] is True
    assert second_player["estimated_cost"] is None
    assert second_player["thinking"] == "high"


def test_replay_cost_can_be_reported_without_a_model(tmp_path):
    match = uuid4()
    write_pi_log(
        tmp_path,
        "slot_2",
        "turn-1.jsonl",
        {"type": "session", "id": str(match)},
        pi_brief("slot_2", 1),
        assistant_usage("first", cost=0, provider_total=True),
    )
    usage = read_ai_usage(tmp_path, match, {}, {1: "slot_2"}, 1)
    assert usage is not None
    assert usage.estimated_cost == "$0.000000"
    assert usage.players[0].thinking is None
    assert usage.players[0].estimated_cost == "$0.000000"
    assert usage.players[0].models == ()


def test_replay_thinking_endpoint_matches_the_turn_and_redacts_credentials(memory, tmp_path):
    saved_run(memory, tmp_path)
    match = json.loads((tmp_path / "match.json").read_text())["match_id"]
    (tmp_path / "slot_1.token").write_text("test-player-token")
    (tmp_path / "operator").write_text("test-operator-token")
    (tmp_path / "views.json").write_text(
        json.dumps({"Player 1": "http://localhost/#launch=ticket"})
    )
    (tmp_path / "index.html").touch()
    path = write_pi_log(
        tmp_path,
        "slot_1",
        "turn-61.jsonl",
        {"type": "session", "id": match},
        pi_brief("slot_1", 1),
        pi_thinking("Duplicate streamed delta", kind="message_update"),
        pi_thinking("Test route\nUse test-player-token", kind="turn_end"),
        pi_thinking("Test route\nUse test-player-token"),
        pi_message("assistant", [{"type": "text", "text": "Holding\ntest-player-token"}]),
        pi_message("assistant", [{"type": "text", "text": "Delta"}], kind="message_update"),
        pi_brief("slot_1", 2),
        pi_thinking("Retry uses test-operator-token, ticket and test-replay-token"),
        pi_message("toolResult", [{"type": "text", "text": "Unrelated tool result"}]),
    )
    with path.open("a") as log:
        log.write('{"partial":')
    replay = open_replay(tmp_path, memory[0])
    assert replay.timeline.steps[0].turn.has_thinking_log
    assert not replay.timeline.steps[1].turn.has_thinking_log
    app = create_replay_app(replay, "test-replay-token", assets=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        url = "/replay/turns/1/thinking"
        assert client.get(url).status_code == 401
        headers = {"Authorization": "Bearer test-replay-token"}
        response = client.get(url, headers=headers)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["blocks"] == [
            "Test route\nUse [redacted]",
            "Retry uses [redacted], [redacted] and [redacted]",
        ]
        assert response.json()["assistant_blocks"] == ["Holding\n[redacted]"]
        timeline = client.get("/replay/timeline", headers=headers)
        assert "Test route" not in timeline.text
        assert "Holding" not in timeline.text
        assert client.get("/replay/turns/2/thinking", headers=headers).status_code == 404
        path.unlink()
        assert client.get(url, headers=headers).json()["unavailable"] is True
        assert client.get("/replay/positions/1", headers=headers).status_code == 200


def test_thinking_index_skips_unmatched_and_ambiguous_logs(tmp_path):
    match_id = uuid4()
    write_pi_log(tmp_path, "slot_1", "turn-1.jsonl", pi_brief("slot_1", 1))
    write_pi_log(tmp_path, "slot_1", "turn-2.jsonl", pi_brief("slot_1", 1))
    write_pi_log(tmp_path, "slot_1", "turn-3.jsonl", pi_brief("slot_2", 2))
    write_pi_log(tmp_path, "slot_2", "turn-4.jsonl", pi_brief("slot_2", 3))
    write_pi_log(
        tmp_path,
        "slot_2",
        "turn-5.jsonl",
        {"type": "session", "id": str(uuid4())},
        pi_brief("slot_2", 2),
    )
    assert not index_thinking_logs(tmp_path, match_id, {1: "slot_1", 2: "slot_2"}).paths


def test_thinking_excerpt_is_bounded_and_handles_empty_logs(tmp_path):
    match_id = uuid4()
    write_pi_log(tmp_path, "slot_1", "turn-1.jsonl", pi_brief("slot_1", 1))
    write_pi_log(
        tmp_path,
        "slot_1",
        "turn-2.jsonl",
        pi_brief("slot_1", 2),
        pi_thinking("x" * 70_000),
        pi_message("assistant", [{"type": "text", "text": "y" * 70_000}]),
    )
    logs = index_thinking_logs(tmp_path, match_id, {1: "slot_1", 2: "slot_1"})
    empty = logs.read(1, replay_token="")
    assert not empty.blocks and not empty.truncated and not empty.unavailable
    assert not empty.assistant_blocks and not empty.assistant_truncated
    excerpt = logs.read(2, replay_token="")
    assert excerpt.truncated and len(excerpt.blocks[0]) == 64 * 1024
    assert excerpt.assistant_truncated and len(excerpt.assistant_blocks[0]) == 64 * 1024
    assert excerpt.thinking_truncated and not excerpt.log_truncated


def test_replay_log_read_limit_is_distinct_from_excerpt_limits(tmp_path, monkeypatch):
    match_id = uuid4()
    path = write_pi_log(tmp_path, "slot_1", "turn-1.jsonl", pi_brief("slot_1", 1))
    monkeypatch.setattr("aw2_lab.replay_thinking._LOG_BYTES", path.stat().st_size + 32)
    with path.open("a") as log:
        log.write(json.dumps(pi_message("assistant", [{"type": "text", "text": "Beyond limit"}])))
        log.write("\n")
    logs = index_thinking_logs(tmp_path, match_id, {1: "slot_1"})
    excerpt = logs.read(1, replay_token="")
    assert excerpt.log_truncated and excerpt.truncated  # Legacy v1 flag.
    assert not excerpt.thinking_truncated and not excerpt.assistant_truncated
    assert not excerpt.blocks and not excerpt.assistant_blocks


def pi_action_response(text, call_id, tool, *, assistant_text=None):
    event = pi_thinking(text)
    if assistant_text is not None:
        event["message"]["content"].append({"type": "text", "text": assistant_text})
    event["message"]["content"].append({"type": "toolCall", "name": tool, "id": call_id})
    return event


def pi_action_result(command_id, call_id, tool, *, wrapped=True):
    command = {"command_id": command_id}
    body = {"command": command} if wrapped else command
    return {
        "type": "tool_execution_end",
        "toolCallId": call_id,
        "toolName": tool,
        "result": {"structuredContent": {"structuredContent": body}},
    }


def test_action_thinking_uses_exact_tool_and_command_ids_at_a_turn_boundary(memory, tmp_path):
    journal = saved_run(memory, tmp_path)
    entries = [json.loads(line) for line in journal.read_bytes().splitlines()[:-1]]
    end_id, reject_id = (entry["command_id"] for entry in entries[1:3])
    wrong_id = str(uuid4())
    (tmp_path / "index.html").touch()
    (tmp_path / "slot_1.token").write_text("test-player-token")
    play = "mcp__aw2__play_action"
    end = "mcp__aw2__end_turn"
    lookup = "mcp__aw2__wait_for_command"
    write_pi_log(
        tmp_path,
        "slot_1",
        "turn-1.jsonl",
        pi_brief("slot_1", 1),
        pi_thinking("Unrelated turn-level planning"),
        pi_action_response("A different action", "other", play),
        pi_action_result(wrong_id, "other", play),
        pi_action_result(end_id, "no-message", play),
        pi_action_response("A status check", "status", lookup),
        pi_action_result(end_id, "status", lookup),
        pi_action_response(
            "End turn with test-player-token", "end", end, assistant_text="Ending test-player-token"
        ),
        pi_action_result(end_id, "end", end, wrapped=False),
        pi_action_response(
            "Later duplicate of the end turn", "retry", play, assistant_text="Retry"
        ),
        pi_action_result(end_id, "retry", play),
        pi_action_response("Thinking for a rejected command", "reject", play),
        pi_action_result(reject_id, "reject", play),
    )
    replay = open_replay(tmp_path, memory[0])
    assert str(replay.timeline.steps[1].action_thinking_id) == end_id
    assert replay.timeline.steps[1].revision == 2
    assert str(replay.timeline.steps[2].action_thinking_id) == reject_id
    app = create_replay_app(replay, "test-replay-token", assets=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        url = f"/replay/actions/{end_id}/thinking"
        assert client.get(url).status_code == 401
        headers = {"Authorization": "Bearer test-replay-token"}
        response = client.get(url, headers=headers)
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["blocks"] == ["End turn with [redacted]"]
        assert response.json()["assistant_blocks"] == ["Ending [redacted]"]
        rejected = client.get(f"/replay/actions/{reject_id}/thinking", headers=headers)
        assert rejected.json()["blocks"] == ["Thinking for a rejected command"]
        assert rejected.json()["assistant_blocks"] == []
        assert (
            client.get(f"/replay/actions/{wrong_id}/thinking", headers=headers).status_code == 404
        )
