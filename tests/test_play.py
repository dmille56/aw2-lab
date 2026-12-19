"""Match launcher orchestration and failure paths need no ROM or model service."""

import asyncio
import json
import os
import sys
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from test_api_contract import summary

from aw2_lab import play
from aw2_lab.ai_host import COMPACT_AI_TOOLS, prepare_pi
from aw2_lab.ai_turn_log import color_ai_log_prefix, follow_ai_log, render_pi_event, time_ai_turn
from aw2_lab.api_contract import StateResponse, summary_from_controller
from aw2_lab.match_contract import CO_ID_VALUES, CommandStatus, MatchLifecycle, PlayerSlot
from aw2_lab.match_events import EventMessage, MatchUpdatedEvent

# Value-equal stand-in for BattleState so the launcher can tell a committed
# change from a rolled-back or absent one.
_Battle = namedtuple("_Battle", "day active_player_slot units properties", defaults=((),))


@pytest.mark.parametrize(
    "mode,human,expected",
    [
        ("pvp", 1, ()),
        ("ai-vs-player", 1, (PlayerSlot.SLOT_2,)),
        ("ai-vs-player", 2, (PlayerSlot.SLOT_1,)),
        ("ai-vs-ai", 1, (PlayerSlot.SLOT_1, PlayerSlot.SLOT_2)),
    ],
)
def test_mode_assignments(mode, human, expected):
    assert play.ai_slots(mode, human) == expected


@pytest.mark.parametrize(
    ("mode", "computer", "expected"),
    [
        ("ai-vs-ai", (PlayerSlot.SLOT_2,), (PlayerSlot.SLOT_1,)),
        ("ai-vs-player", (PlayerSlot.SLOT_2,), ()),
        ("pvp", (PlayerSlot.SLOT_2,), ()),
    ],
)
def test_computer_seats_are_never_model_hosts(mode, computer, expected):
    assert play.ai_slots(mode, 1, 2, computer) == expected


def test_computer_slots_select_native_opponents():
    config = play.configuration(play.parser().parse_args(["pvp", "--computer-slots", "slot_2"]))
    assert [player.control for player in config.players] == ["external", "computer"]


def test_ai_vs_ai_can_computer_the_default_first_seat():
    # ai-vs-ai has no human seat, so any valid seat can be the computer opponent.
    args = play.parser().parse_args(["ai-vs-ai", "--computer-slots", "slot_1"])
    config = play.configuration(args)
    assert [player.control for player in config.players] == ["computer", "external"]
    computer = tuple(player.slot for player in config.players if player.control == "computer")
    assert play.ai_slots("ai-vs-ai", args.human_slot, len(config.players), computer) == (
        PlayerSlot.SLOT_2,
    )


def test_computer_slots_work_on_four_player_maps():
    args = play.parser().parse_args(
        ["pvp", "--map", "pipe_maze", "--computer-slots", "slot_2,slot_4"]
    )
    config = play.configuration(args)
    assert [player.control for player in config.players] == [
        "external",
        "computer",
        "external",
        "computer",
    ]
    computer = tuple(player.slot for player in config.players if player.control == "computer")
    assert play.ai_slots("ai-vs-ai", 1, len(config.players), computer) == (
        PlayerSlot.SLOT_1,
        PlayerSlot.SLOT_3,
    )


def test_computer_slot_selection_rejects_conflicting_combinations():
    for flags in (["pvp", "--computer-slots", ""], ["pvp", "--computer-slots", "slot_1,slot_1"]):
        with pytest.raises(SystemExit):
            play.parser().parse_args(flags)
    with pytest.raises(play.PlayError, match="exceeds the 2-slot map"):
        play.configuration(play.parser().parse_args(["pvp", "--computer-slots", "slot_3"]))
    with pytest.raises(play.PlayError, match="at least one"):
        play.configuration(play.parser().parse_args(["pvp", "--computer-slots", "slot_1,slot_2"]))
    # pvp and ai-vs-player keep a human seat; ai-vs-ai has none.
    for flags in (
        ["pvp", "--computer-slots", "slot_1"],
        ["ai-vs-player", "--computer-slots", "slot_1"],
    ):
        with pytest.raises(play.PlayError, match="human seat"):
            play.configuration(play.parser().parse_args(flags))


def test_ai_log_is_opt_in():
    parser = play.parser()
    assert parser.parse_args(["ai-vs-ai"]).ai_log is None
    assert parser.parse_args(["ai-vs-ai", "--ai-log"]).ai_log == "summary"
    assert parser.parse_args(["ai-vs-ai", "--ai-log", "details"]).ai_log == "details"


def test_ai_log_colors_only_terminal_prefixes(monkeypatch):
    first = "[AI 1 · Day 1 · Turn 1 · Attempt 1/3]"
    second = "[AI 2 · Day 1 · Turn 2 · Attempt 1/3]"
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert f"{color_ai_log_prefix(first, 1)} Calling end turn" == (
        f"\x1b[91m{first}\x1b[0m Calling end turn"
    )
    assert color_ai_log_prefix(second, 2) == f"\x1b[94m{second}\x1b[0m"

    monkeypatch.setenv("NO_COLOR", "")
    assert color_ai_log_prefix(first, 1) == first
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("TERM", "dumb")
    assert color_ai_log_prefix(first, 1) == first
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert color_ai_log_prefix(first, 1) == first


def test_ai_log_summary_reports_mcp_status_and_details_are_opt_in():
    call = b'{"type":"tool_execution_start","toolName":"mcp__aw2__move_wait","args":{"path":[]}}'
    result = json.dumps(
        {
            "type": "tool_execution_end",
            "toolName": "mcp__aw2__move_wait",
            "result": {"structuredContent": {"structuredContent": {"status": "rolled_back"}}},
        }
    ).encode()
    thought = json.dumps(
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [{"type": "thinking", "thinking": "\x1b[31mRoute\nplayer-secret"}],
            },
        }
    ).encode()
    assert list(render_pi_event(call, "summary")) == ["Calling move wait"]
    assert list(render_pi_event(result, "summary")) == ["Move wait returned (rolled back)"]
    combined_result = json.dumps(
        {
            "type": "tool_execution_end",
            "toolName": "mcp__aw2__play_action",
            "result": {"structuredContent": {"command": {"status": "completed"}}},
        }
    ).encode()
    assert list(render_pi_event(combined_result, "summary")) == ["Play action returned (completed)"]
    assert list(render_pi_event(thought, "summary")) == []
    assert list(render_pi_event(call, "details"))[-1] == '  Arguments: {"path": []}'
    assert list(render_pi_event(thought, "details", token="player-secret")) == [
        "Thinking: [31mRoute [redacted]"
    ]
    assert list(render_pi_event(b"Pi stderr\n", "details")) == []


def test_ai_log_shows_only_completed_assistant_text_in_details():
    message = {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "Holding\nplayer-secret"},
            {"type": "text", "text": " "},
            {"type": "text", "text": "x" * 1201},
        ],
    }

    def event(kind, role="assistant"):
        return json.dumps({"type": kind, "message": {**message, "role": role}}).encode()

    assert list(render_pi_event(event("message_end"), "details", token="player-secret")) == [
        "Assistant: Holding [redacted]",
        "Assistant: " + "x" * 1200 + "…",
    ]
    assert list(render_pi_event(event("message_end"), "summary")) == []
    assert list(render_pi_event(event("message_update"), "details")) == []
    assert list(render_pi_event(event("message_end", "toolResult"), "details")) == []
    assert list(render_pi_event(event("message_end", "user"), "details")) == []


@pytest.mark.anyio
async def test_ai_log_follows_the_current_attempt_and_drains_final_partial_record(
    tmp_path, monkeypatch
):
    path = tmp_path / "turn-1.jsonl"
    previous = b'{"type":"tool_execution_start","toolName":"end_turn"}\n'
    call = b'{"type":"tool_execution_start","toolName":"get_state"}\n'
    result = b'{"type":"tool_execution_end","toolName":"get_state","isError":true}'
    path.write_bytes(previous)
    lines = []
    shown = asyncio.Event()

    def capture(line, *, flush):
        lines.append(line)
        shown.set()

    monkeypatch.setattr("aw2_lab.ai_turn_log.print", capture, raising=False)
    monkeypatch.setattr("aw2_lab.ai_turn_log.monotonic", iter([10.0, 11.5]).__next__)
    async with follow_ai_log(
        path, offset=len(previous), mode="summary", prefix="[Attempt 2/3]", token=""
    ):
        with path.open("ab") as stream:
            stream.write(call)
        await asyncio.wait_for(shown.wait(), 3)
        assert lines == ["[Attempt 2/3] Calling get state"]
        with path.open("ab") as stream:
            stream.write(result)
    assert lines[-1] == "[Attempt 2/3] Get state failed [1.50s]"
    assert path.read_bytes() == previous + call + result


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["summary", "details"])
async def test_ai_log_times_thinking_and_same_name_tools_across_attempts(
    tmp_path, monkeypatch, mode
):
    path = tmp_path / "turn-1.jsonl"
    start = {"type": "message_start", "message": {"role": "assistant"}}
    end = {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "Check the board"},
                {"type": "text", "text": "Checking the board."},
            ],
        },
    }
    call = {"type": "tool_execution_start", "toolName": "get_state"}
    result = {"type": "tool_execution_end", "toolName": "get_state"}
    end_with_tool = {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "content": [*end["message"]["content"], {"type": "toolCall"}],
        },
    }
    monkeypatch.setattr(
        "aw2_lab.ai_turn_log.monotonic",
        iter(
            [0, 1, 2, 3, 4, 5, 7, 8, 10, 11, 12, 14, 16, 17, 18, 19, 20, 22, 24, 26, 29, 31]
        ).__next__,
    )
    lines = []
    observed_call = asyncio.Event()

    def capture(line, *, flush):
        lines.append(line)
        if line == "[Attempt 2] Calling get state" or (
            line == "[Attempt 1] Calling get state" and lines.count(line) == 3
        ):
            observed_call.set()

    monkeypatch.setattr("aw2_lab.ai_turn_log.print", capture, raising=False)

    def append(records):
        with path.open("ab") as stream:
            for event in records:
                stream.write(json.dumps(event).encode() + b"\n")

    with time_ai_turn(mode, "[Turn]") as timing:
        append(
            [
                start,
                end_with_tool,
                {**call, "toolCallId": "first"},
                {**call, "toolCallId": "second"},
                {**result, "toolCallId": "second"},
                {**result, "toolCallId": "first"},
                call,
            ]
        )
        async with follow_ai_log(
            path, offset=0, mode="details", prefix="[Attempt 1]", token="", timing=timing
        ) as attempt:
            assert attempt is not None
            with attempt.measure_process():
                await asyncio.wait_for(observed_call.wait(), 3)
        assert timing is not None
        with timing.measure_state_check():
            pass
        observed_call.clear()
        offset = path.stat().st_size
        append([result, start, end, call])
        async with follow_ai_log(
            path, offset=offset, mode="summary", prefix="[Attempt 2]", token="", timing=timing
        ) as attempt:
            assert attempt is not None
            with attempt.measure_process():
                await asyncio.wait_for(observed_call.wait(), 3)
            append([result])
        with timing.measure_state_check():
            pass

    assert lines == [
        "[Attempt 1] Thinking: Check the board [1.00s]",
        "[Attempt 1] Assistant: Checking the board. [1.00s]",
        "[Attempt 1] Calling get state",
        "[Attempt 1] Calling get state",
        "[Attempt 1] Get state returned [2.00s]",
        "[Attempt 1] Get state returned [4.00s]",
        "[Attempt 1] Calling get state",
        "[Attempt 2] Get state returned",
        "[Attempt 2] Calling get state",
        "[Attempt 2] Get state returned [4.00s]",
        (
            "[Turn] Timing: total 31.00s, launcher 10.00s, Pi startup 2.00s, model 2.00s, "
            "tools 6.00s, Pi other 6.00s, state check 5.00s"
        ),
    ]


@pytest.mark.anyio
async def test_ai_log_assigns_unobserved_process_time_and_rounds_to_total(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "turn-1.jsonl"
    path.touch()
    monkeypatch.setattr(
        "aw2_lab.ai_turn_log.monotonic", iter([0, 0.002, 0.006, 0.006, 0.009, 0.012]).__next__
    )
    with time_ai_turn("summary", "[Turn]") as timing:
        async with follow_ai_log(
            path, offset=0, mode="summary", prefix="[Attempt]", token="", timing=timing
        ) as attempt:
            assert attempt is not None
            with attempt.measure_process():
                pass
        assert timing is not None
        with timing.measure_state_check():
            pass
    assert timing.pi_other == pytest.approx(0.004)
    assert capsys.readouterr().out.strip() == (
        "[Turn] Timing: total 0.01s, launcher 0.01s, Pi startup 0.00s, model 0.00s, "
        "tools 0.00s, Pi other 0.00s, state check 0.00s"
    )


def test_configuration_and_invalid_combinations():
    args = play.parser().parse_args(
        ["pvp", "--map", "rainy_haven", "--co-1", "lash", "--income", "5000", "--day-limit", "none"]
    )
    config = play.configuration(args)
    assert config.map_id == "rainy_haven" and config.players[0].co_id == "lash"
    assert config.rules.income_per_property == 5000 and config.rules.day_limit is None
    assert all(player.control == "external" for player in config.players)
    with pytest.raises(ValueError):
        play.configuration(play.parser().parse_args(["pvp", "--day-limit", "2"]))
    for flags in (
        ["invalid"],
        ["pvp", "--map", "not_a_catalog_map"],
        ["pvp", "--port", "99999"],
        ["pvp", "--ai-turn-timeout", "nan"],
        ["pvp", "--initial-funds", "5"],
        ["pvp", "--initial-funds", "9999999990"],
        ["pvp", "--initial-funds-slots", "slot_5"],
        ["pvp", "--initial-funds-slots", "slot_1,slot_1"],
    ):
        with pytest.raises(SystemExit):
            play.parser().parse_args(flags)


def test_initial_funds_flags_reach_the_rule_configuration():
    args = play.parser().parse_args(
        [
            "pvp",
            "--map",
            "pipe_maze",
            "--initial-funds",
            "5000",
            "--initial-funds-slots",
            "slot_1,slot_3",
        ]
    )
    config = play.configuration(args)
    assert config.rules.initial_funds is not None
    assert config.rules.initial_funds.amount == 5000
    assert config.rules.initial_funds.slots == (PlayerSlot.SLOT_1, PlayerSlot.SLOT_3)


def test_initial_funds_default_and_zero_grant():
    config = play.configuration(play.parser().parse_args(["pvp", "--initial-funds", "0"]))
    assert config.rules.initial_funds is not None
    assert config.rules.initial_funds.amount == 0
    assert config.rules.initial_funds.slots == tuple(play.slots_for(2))
    plain = play.configuration(play.parser().parse_args(["pvp"]))
    assert plain.rules.initial_funds is None


def test_initial_funds_rejects_missing_funds_and_unknown_player_slots():
    slots_without_amount = play.parser().parse_args(["pvp", "--initial-funds-slots", "slot_1"])
    with pytest.raises(play.PlayError, match="requires --initial-funds"):
        play.configuration(slots_without_amount)
    too_many_slots = play.parser().parse_args(
        ["pvp", "--map", "bean_island", "--initial-funds", "100", "--initial-funds-slots", "slot_3"]
    )
    with pytest.raises(ValueError):
        play.configuration(too_many_slots)


@pytest.mark.parametrize("map_id,count", [("bean_island", 2), ("pipe_maze", 4)])
def test_multislot_maps_use_every_advertised_slot(map_id, count):
    config = play.configuration(play.parser().parse_args(["pvp", "--map", map_id]))
    assert len(config.players) == count
    assert tuple(player.slot for player in config.players) == play.slots_for(count)
    assert play.selected_slots(map_id) == tuple(player.slot for player in config.players)
    assert {player.co_id for player in config.players} <= set(CO_ID_VALUES)


def test_four_player_ai_mode_drives_the_other_three_slots():
    args = play.parser().parse_args(["ai-vs-player", "--map", "pipe_maze", "--human-slot", "3"])
    config = play.configuration(args)
    assert play.ai_slots(args.mode, args.human_slot, len(config.players)) == (
        PlayerSlot.SLOT_1,
        PlayerSlot.SLOT_2,
        PlayerSlot.SLOT_4,
    )
    bad = play.parser().parse_args(["ai-vs-player", "--map", "bean_island", "--human-slot", "3"])
    with pytest.raises(play.PlayError):
        play.configuration(bad)


def test_private_files_and_default_model(tmp_path, monkeypatch):
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path))
    assert play.default_model() is None
    (tmp_path / "settings.json").write_text(
        json.dumps({"defaultProvider": "test", "defaultModel": "model"})
    )
    assert play.default_model() == "test/model"
    path = tmp_path / "token"
    play.private_file(path, "secret")
    assert path.stat().st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        play.private_file(path, "replacement")
    assert path.read_text() == "secret"


def test_pi_hosts_keep_credentials_and_histories_separate(tmp_path, monkeypatch):
    provider = tmp_path / "provider"
    provider.mkdir()
    (provider / "auth.json").write_text("{}")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(provider))
    commands = []
    for slot in (PlayerSlot.SLOT_1, PlayerSlot.SLOT_2):
        token = slot.value * 8
        directory = tmp_path / slot.value
        command, env = prepare_pi(
            directory,
            url="http://127.0.0.1:1234/mcp/",
            token=token,
            match_id=uuid4(),
            slot=slot,
            executable="pi",
            model="test/model",
            prompt="Play AW2",
        )
        commands.append(command)
        assert env["AW2_PLAYER_TOKEN"] == token
        assert token not in " ".join(command)
        config = (directory / "agent/mcp.json").read_text()
        assert token not in config and "${AW2_PLAYER_TOKEN}" in config
        assert (directory / "agent/auth.json").is_symlink()
        assert "--no-builtin-tools" in command and "--no-context-files" in command
        pacing = directory / "agent/aw2-tool-pacing.js"
        assert pacing.is_file() and str(pacing) in command
    assert commands[0] != commands[1]


def test_ai_mcp_profile_defaults_to_compact_and_stays_selectable():
    assert play.parser().parse_args(["ai-vs-ai"]).ai_mcp_profile == "compact"
    standard = play.parser().parse_args(["ai-vs-ai", "--ai-mcp-profile", "standard"])
    assert standard.ai_mcp_profile == "standard"
    # Resuming starts unset so resume_settings can restore the recorded profile.
    assert play.resume_parser().parse_args(["saved-run"]).ai_mcp_profile is None


def test_prepare_pi_defaults_to_the_compact_profile(tmp_path):
    command, _ = prepare_pi(
        tmp_path / "default",
        url="http://127.0.0.1:1234/mcp/",
        token="player-token",
        match_id=uuid4(),
        slot=PlayerSlot.SLOT_1,
        executable="pi",
        model="test/model",
        prompt="Play AW2",
    )
    tools = command[command.index("--tools") + 1].split(",")
    assert tools == [f"mcp__aw2__{name}" for name in COMPACT_AI_TOOLS]
    prompt = command[command.index("--system-prompt") + 1]
    assert 'format: "compact"' in prompt


def test_compact_ai_profile_limits_tools_and_explains_rows(tmp_path):
    command, _ = prepare_pi(
        tmp_path / "compact",
        url="http://127.0.0.1:1234/mcp/",
        token="player-token",
        match_id=uuid4(),
        slot=PlayerSlot.SLOT_1,
        executable="pi",
        model="test/model",
        prompt="Play AW2",
        mcp_profile="compact",
    )
    tools = command[command.index("--tools") + 1].split(",")
    assert tools == [f"mcp__aw2__{name}" for name in COMPACT_AI_TOOLS]
    assert "mcp__aw2__debug_reset" not in tools
    prompt = command[command.index("--system-prompt") + 1]
    assert 'format: "compact"' in prompt
    assert "Copy every step in the path" in prompt


@pytest.mark.anyio
@pytest.mark.parametrize("status", [CommandStatus.COMPLETED, CommandStatus.REJECTED])
async def test_provision_uses_distinct_join_credentials_and_follows_start_receipt(
    monkeypatch, status
):
    mid = uuid4()
    summary = SimpleNamespace(match_id=mid, revision=0)
    operator = SimpleNamespace(
        create_match=AsyncMock(return_value=summary),
        invite=AsyncMock(),
        start=AsyncMock(return_value=SimpleNamespace(command_id=uuid4())),
        wait_for_command=AsyncMock(return_value=SimpleNamespace(status=status)),
    )
    joined = []

    class Player:
        def __init__(self, base_url, credential):
            self.token = credential

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def join(self, match_id, slot, invitation, name):
            joined.append((slot, self.token, invitation.get_secret_value()))
            summary.revision += 1
            return SimpleNamespace(match=summary)

    monkeypatch.setattr(play, "AsyncAW2Client", Player)
    recorded = Mock()

    def start(*args):
        recorded.assert_called_once()
        return SimpleNamespace(command_id=uuid4())

    operator.start.side_effect = start
    if status is CommandStatus.COMPLETED:
        actual, credentials = await play.provision(
            operator, play.VERIFIED_CONFIGURATION, "http://test", before_start=recorded
        )
        assert actual == mid and len(set(credentials.values())) == 2
    else:
        with pytest.raises(play.PlayError, match="startup rejected"):
            await play.provision(
                operator, play.VERIFIED_CONFIGURATION, "http://test", before_start=recorded
            )
    assert len({token for _, token, _ in joined}) == 2
    assert all(token != invitation for _, token, invitation in joined)
    operator.start.assert_awaited_once_with(mid, 2)
    operator.wait_for_command.assert_awaited_once()


@pytest.mark.anyio
async def test_provision_joins_only_external_seats(monkeypatch):
    config = play.configuration(play.parser().parse_args(["pvp", "--computer-slots", "slot_2"]))
    mid = uuid4()
    summary = SimpleNamespace(match_id=mid, revision=0)
    joined = []

    class Player:
        def __init__(self, base_url, credential):
            self.token = credential

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def join(self, match_id, slot, invitation, name):
            joined.append(slot)
            summary.revision += 1
            return SimpleNamespace(match=summary)

    monkeypatch.setattr(play, "AsyncAW2Client", Player)
    operator = SimpleNamespace(
        create_match=AsyncMock(return_value=summary),
        invite=AsyncMock(),
        start=AsyncMock(return_value=SimpleNamespace(command_id=uuid4())),
        wait_for_command=AsyncMock(return_value=SimpleNamespace(status=CommandStatus.COMPLETED)),
    )
    match_id, credentials = await play.provision(operator, config, "http://test")
    assert match_id == mid
    # The native computer seat is never invited or joined; its turn resolves in mGBA.
    assert joined == [PlayerSlot.SLOT_1]
    assert list(credentials) == [PlayerSlot.SLOT_1]
    operator.invite.assert_awaited_once()


@pytest.mark.anyio
async def test_run_keeps_native_computer_seats_out_of_model_hosts(tmp_path, monkeypatch):
    rom, assets = tmp_path / "rom.gba", tmp_path / "assets"
    rom.touch()
    assets.mkdir()
    (assets / "index.html").write_text('<meta name="aw2-local-launch" content="1">')
    monkeypatch.setattr(play.shutil, "which", lambda executable: "/nix/store/pi")
    serve = AsyncMock()
    monkeypatch.setattr(play, "_serve_run", serve)
    args = play.parser().parse_args(
        [
            "ai-vs-ai",
            "--map",
            "pipe_maze",
            "--computer-slots",
            "slot_2,slot_4",
            "--model",
            "provider/test",
            "--rom",
            str(rom),
            "--client-dist",
            str(assets),
            "--run-dir",
            str(tmp_path / "run"),
        ]
    )
    await play.run(args, stop=asyncio.Event())
    _options, _root, config, _resumed, models, executable, _ = serve.await_args.args
    assert [player.control for player in config.players] == [
        "external",
        "computer",
        "external",
        "computer",
    ]
    assert models == {PlayerSlot.SLOT_1: "provider/test", PlayerSlot.SLOT_3: "provider/test"}
    assert executable == "/nix/store/pi"


@pytest.mark.anyio
async def test_startup_failure_stops_owned_server_and_keeps_private_state(tmp_path, monkeypatch):
    rom, assets = tmp_path / "rom.gba", tmp_path / "assets"
    rom.touch()
    assets.mkdir()
    (assets / "index.html").write_text('<meta name="aw2-local-launch" content="1">')
    root = tmp_path / "run"
    args = play.parser().parse_args(
        ["pvp", "--rom", str(rom), "--client-dist", str(assets), "--run-dir", str(root)]
    )

    class Socket:
        def getsockname(self):
            return ("127.0.0.1", 12345)

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    servers = []
    app = FastAPI()
    app.state.match_controller = SimpleNamespace(stop_event_streams=Mock())

    class Server:
        def __init__(self, config):
            self.should_exit = False
            self.stopped = False
            servers.append(self)

        async def serve(self, **kwargs):
            while not self.should_exit:
                await asyncio.sleep(0)
            app.state.match_controller.stop_event_streams.assert_called_once()
            self.stopped = True

    monkeypatch.setattr(play, "bind_local", lambda _: Socket())
    monkeypatch.setattr(play, "create_app", lambda **_: app)
    monkeypatch.setattr(play, "configure_client", lambda *a, **kw: None)
    monkeypatch.setattr(play, "LocalServer", Server)
    monkeypatch.setattr(play, "wait_ready", AsyncMock(side_effect=play.PlayError("startup failed")))
    with pytest.raises(play.PlayError, match="startup failed"):
        await play.run(args)
    assert servers[0].stopped
    assert (root / "operator").stat().st_mode & 0o077 == 0
    with pytest.raises(play.PlayError, match="already exists"):
        await play.run(args)
    assert len(servers) == 1


@pytest.mark.anyio
async def test_sandboxed_local_seat_records_per_seat_thinking_off_and_rejects_explicit_levels(
    tmp_path, monkeypatch, caplog
):
    rom, assets = tmp_path / "rom.gba", tmp_path / "assets"
    rom.touch()
    assets.mkdir()
    (assets / "index.html").write_text('<meta name="aw2-local-launch" content="1">')

    class Sandbox:
        executable = Path("/nix/store/sandboxed-pi")

        async def check_provider_auth(self):
            return None

    monkeypatch.setattr(play.shutil, "which", lambda executable: "/nix/store/pi")
    monkeypatch.setattr(play, "PiSandbox", SimpleNamespace(load=Mock(return_value=Sandbox())))
    serve = AsyncMock()
    monkeypatch.setattr(play, "_serve_run", serve)

    # An unset level with a sandboxed local seat runs at off and records the
    # effective level, announced with a warning instead of a hard failure.
    args = play.parser().parse_args(
        [
            "ai-vs-player",
            "--rom",
            str(rom),
            "--client-dist",
            str(assets),
            "--sandbox-pi",
            "--model",
            "local/model",
            "--run-dir",
            str(tmp_path / "run"),
        ]
    )
    with caplog.at_level("WARNING", logger="aw2_lab.pi_sandbox"):
        await play.run(args, stop=asyncio.Event())
    options = serve.await_args.args[0]
    # The unset level stays as requested; the effective per-seat level records
    # off for the local seat and is announced with a warning.
    assert options.thinking is None
    assert serve.await_args.kwargs["seat_thinking"] == {PlayerSlot.SLOT_2: "off"}
    assert serve.await_args.kwargs["sandbox"] is not None
    assert "record thinking off" in caplog.text

    # An explicit non-off level still fails loudly before any storage happens.
    explicit = play.parser().parse_args(
        [
            "ai-vs-player",
            "--rom",
            str(rom),
            "--client-dist",
            str(assets),
            "--sandbox-pi",
            "--model",
            "local/model",
            "--thinking",
            "high",
            "--run-dir",
            str(tmp_path / "rejected"),
        ]
    )
    with pytest.raises(ValueError, match="--thinking off"):
        await play.run(explicit, stop=asyncio.Event())
    assert serve.await_count == 1
    assert not (tmp_path / "rejected").exists()


@pytest.mark.anyio
async def test_run_announces_the_private_run_directory_at_the_end(tmp_path, monkeypatch, capsys):
    rom, assets = tmp_path / "rom.gba", tmp_path / "assets"
    rom.touch()
    assets.mkdir()
    (assets / "index.html").write_text('<meta name="aw2-local-launch" content="1">')
    args = play.parser().parse_args(
        [
            "pvp",
            "--rom",
            str(rom),
            "--client-dist",
            str(assets),
            "--run-dir",
            str(tmp_path / "run"),
        ]
    )
    serve = AsyncMock()
    monkeypatch.setattr(play, "_serve_run", serve)
    # Programmatic runs such as tournaments keep the path private but still
    # announce the directory at the end.
    await play.run(args, stop=asyncio.Event())
    assert serve.await_args.kwargs["run_directory"] is None
    assert f"Private run directory: {tmp_path / 'run'}" in capsys.readouterr().out

    # The play command opts in and names the directory for the served match.
    exposed = play.parser().parse_args(
        [
            "pvp",
            "--rom",
            str(rom),
            "--client-dist",
            str(assets),
            "--run-dir",
            str(tmp_path / "exposed"),
        ]
    )
    await play.run(exposed, stop=asyncio.Event(), expose_run_directory=True)
    assert serve.await_args.kwargs["run_directory"] == str(tmp_path / "exposed")
    assert f"Private run directory: {tmp_path / 'exposed'}" in capsys.readouterr().out

    # The closing announcement also appears when the run fails after launch.
    failure_args = play.parser().parse_args(
        [
            "pvp",
            "--rom",
            str(rom),
            "--client-dist",
            str(assets),
            "--run-dir",
            str(tmp_path / "failed"),
        ]
    )
    monkeypatch.setattr(play, "_serve_run", AsyncMock(side_effect=play.PlayError("server stopped")))
    with pytest.raises(play.PlayError, match="server stopped"):
        await play.run(failure_args, stop=asyncio.Event())
    assert f"Private run directory: {tmp_path / 'failed'}" in capsys.readouterr().out


@pytest.mark.anyio
async def test_announce_match_finished_reports_at_the_finished_boundary(
    tmp_path, monkeypatch, capsys
):
    root = tmp_path / "run"
    match_id = uuid4()

    class Subscription:
        def close(self):
            pass

    class Controller:
        async def subscribe_events(self, _match_id):
            return Subscription()

    announced = asyncio.Event()

    async def finished(_subscription, _on_match_event, *, tolerate_recovery=False):
        assert tolerate_recovery

    monkeypatch.setattr(play, "wait_for_result", finished)
    await play.announce_match_finished(Controller(), match_id, root, announced)
    assert announced.is_set()
    assert f"Private run directory: {root}" in capsys.readouterr().out

    # An interrupted run stays silent and keeps the exit-time fallback.
    interrupted_run = asyncio.Event()

    async def interrupted(_subscription, _on_match_event, *, tolerate_recovery=False):
        raise play.PlayError("Match event stream ended without a result")

    monkeypatch.setattr(play, "wait_for_result", interrupted)
    await play.announce_match_finished(Controller(), match_id, root, interrupted_run)
    assert not interrupted_run.is_set()
    assert f"Private run directory: {root}" not in capsys.readouterr().out


@pytest.mark.anyio
async def test_wait_for_result_keeps_watching_through_recovery():
    match_id = uuid4()

    def state(lifecycle):
        base = summary_from_controller(
            summary().model_copy(update={"match_id": match_id, "lifecycle": lifecycle})
        )
        return StateResponse(summary=base, settled=True, observation=None)

    def message(lifecycle, event_id):
        return EventMessage(
            MatchUpdatedEvent(match_id=match_id, event_id=event_id, payload=state(lifecycle)),
            b"",
        )

    class ScriptedSubscription:
        def __init__(self, events):
            self._events = list(events)
            self.closed = False

        async def next(self):
            if not self._events:
                raise StopAsyncIteration
            return self._events.pop(0)

        def close(self):
            self.closed = True

    # A recovered match can still finish in this process; keep watching.
    subscription = ScriptedSubscription(
        [
            message(MatchLifecycle.RECOVERY_REQUIRED, "1"),
            message(MatchLifecycle.PLAYABLE, "2"),
            message(MatchLifecycle.FINISHED, "3"),
        ]
    )
    result = await play.wait_for_result(subscription, None, tolerate_recovery=True)
    assert result.summary.lifecycle is MatchLifecycle.FINISHED
    assert subscription.closed

    # The default wait still ends at the recovery boundary.
    subscription = ScriptedSubscription([message(MatchLifecycle.RECOVERY_REQUIRED, "1")])
    with pytest.raises(play.PlayError, match="recovery_required"):
        await play.wait_for_result(subscription, None)
    assert subscription.closed


@pytest.mark.anyio
async def test_stop_process_terminates_only_its_own_process(monkeypatch):
    calls = []

    class Process:
        returncode = None
        pid = 123456

        async def wait(self):
            self.returncode = 0

    monkeypatch.setattr(play.os, "killpg", lambda pid, sig: calls.append((pid, sig)))
    process = Process()
    await play.stop_process(process)
    assert calls == [(123456, play.signal.SIGTERM)]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "outcome",
    [
        "ended",
        "next_player_running",
        "next_day_running",
        "own_command_settles",
        "own_command_times_out",
        "unchanged",
        "failed",
        "timeout",
    ],
)
async def test_ai_turn_scheduling_follows_authoritative_state_and_cleans_up(
    tmp_path, monkeypatch, outcome
):
    from aw2_lab.match_contract import MatchLifecycle

    before = _turn_state(lifecycle=MatchLifecycle.PLAYABLE, active_slot=1)
    after = _turn_state(
        lifecycle=MatchLifecycle.PLAYABLE, active_slot=1 if outcome == "unchanged" else 2
    )
    if outcome in {"next_player_running", "next_day_running"}:
        after = _turn_state(
            lifecycle=MatchLifecycle.EXECUTING,
            active_slot=2 if outcome == "next_player_running" else 1,
            day=2 if outcome == "next_day_running" else 1,
            settled=False,
        )
    executing = _turn_state(lifecycle=MatchLifecycle.EXECUTING, active_slot=1, settled=False)
    reads = 0
    if outcome == "own_command_times_out":
        monkeypatch.setattr(play, "AI_COMMAND_SETTLE_TIMEOUT", 0.01)

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def wait_for_turn(self, *args, **kwargs):
            return before

        async def state(self, *args):
            nonlocal reads
            reads += 1
            if outcome == "own_command_times_out" or (
                outcome == "own_command_settles" and reads == 1
            ):
                return executing
            return after

    monkeypatch.setattr(play, "AsyncAW2Client", lambda *a, **kw: Client())
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "provider"))
    called = []

    class Process:
        returncode = None
        pid = 987654

        async def wait(self):
            if outcome == "timeout":
                await asyncio.Event().wait()
            self.returncode = 1 if outcome == "failed" else 0
            return self.returncode

    async def spawn(*args, **kwargs):
        called.append((args, kwargs))
        if outcome == "timeout":
            kwargs["stdout"].write(
                b'{"type":"message_end","message":{"role":"assistant","usage":{"cost":{"total":0.02}}}}\n'
                b'{"type":"message_start","message":{"role":"assistant"}}\n'
            )
            kwargs["stdout"].flush()
        return Process()

    monkeypatch.setattr(play.asyncio, "create_subprocess_exec", spawn)
    cleanup = AsyncMock()
    monkeypatch.setattr(play, "stop_process", cleanup)
    stop = asyncio.Event()
    costs = Mock()
    run = play.ai_player(
        slot=PlayerSlot.SLOT_1,
        token="p" * 40,
        match_id=uuid4(),
        base_url="http://test",
        run_dir=tmp_path,
        model="test/model",
        executable="pi",
        thinking="low",
        timeout=0.01,
        budget=play.TurnBudget(1),
        stop=stop,
        attempts=1,
        on_ai_cost=costs,
    )
    if outcome in {"ended", "next_player_running", "next_day_running", "own_command_settles"}:
        await run
        assert stop.is_set()
        assert reads == (2 if outcome == "own_command_settles" else 1)
    elif outcome == "own_command_times_out":
        with pytest.raises(play.PlayError, match="did not settle"):
            await run
    else:
        with pytest.raises(play.PlayError):
            await run
    cleanup.assert_awaited_once()
    if outcome == "timeout":
        slot, cost = costs.call_args.args
        assert slot is PlayerSlot.SLOT_1
        assert cost.display() == "$0.020000 (partial)"
    command, options = called[0]
    assert "--print" in command and "--session-id" in command
    assert "p" * 40 not in " ".join(command)
    assert options["env"]["AW2_PLAYER_TOKEN"] == "p" * 40


def _turn_state(
    *,
    lifecycle,
    active_slot: int,
    day: int = 1,
    settled: bool = True,
    units: tuple = (),
    revision: int = 1,
):
    from aw2_lab.match_observation import IdentityStatus

    return SimpleNamespace(
        settled=settled,
        summary=SimpleNamespace(lifecycle=lifecycle, revision=revision),
        observation=SimpleNamespace(
            identity_status=IdentityStatus.UNAVAILABLE,
            game_state=SimpleNamespace(
                battle=SimpleNamespace(
                    value=_Battle(day=day, active_player_slot=active_slot, units=units)
                ),
            ),
        ),
    )


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["summary", "details", None])
async def test_pi_turn_summaries_report_cost_and_model_across_slots_and_retries(
    tmp_path, monkeypatch, capsys, mode
):
    from aw2_lab.match_contract import MatchLifecycle

    slot_1 = _turn_state(lifecycle=MatchLifecycle.PLAYABLE, active_slot=1)
    slot_2 = _turn_state(lifecycle=MatchLifecycle.PLAYABLE, active_slot=2)
    after_attempt = iter([slot_1, slot_2, slot_1, slot_2])
    before_turn = iter([slot_1, slot_2, slot_1])

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def wait_for_turn(self, *args, **kwargs):
            return next(before_turn)

        async def state(self, *args):
            return next(after_attempt)

    def message(response_id, cost):
        return {"role": "assistant", "responseId": response_id, "usage": {"cost": cost}}

    def end(assistant):
        return {"type": "message_end", "message": assistant}

    first = {
        **message("one", {"total": 0.012345, "cacheRead": 0.001}),
        "provider": "test",
        "model": "initial",
    }
    retry = {**message("two", {"total": 0.003}), "provider": "test", "model": "resolved"}
    second_slot = {
        **message("three", {"total": 0, "totalFromProvider": True}),
        "provider": "other",
        "model": "vendor/model-v2",
    }
    responses = iter(
        [
            [{"type": "message_update", "message": first}, end(first), end(first)],
            [end(retry), {"type": "turn_end", "message": first}],
            [end(second_slot)],
            [
                end(message("four", {})),
                end(message("five", {"total": 0, "totalFromProvider": False})),
                end({"role": "toolResult", "usage": {"cost": {"total": 10}}}),
            ],
        ]
    )

    class Process:
        returncode = None

        async def wait(self):
            self.returncode = 0
            return 0

    async def spawn(*args, stdout, **kwargs):
        stdout.write(b"\n".join(json.dumps(event).encode() for event in next(responses)) + b"\n")
        stdout.flush()
        return Process()

    monkeypatch.setattr(play, "AsyncAW2Client", lambda *args, **kwargs: Client())
    monkeypatch.setattr(play.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "provider"))
    budget = play.TurnBudget(1)
    match_id = uuid4()
    costs = Mock()
    timings = Mock()
    for turn, slot in enumerate((PlayerSlot.SLOT_1, PlayerSlot.SLOT_2, PlayerSlot.SLOT_1), 1):
        budget.limit = turn
        await play.ai_player(
            slot=slot,
            token="p" * 40,
            match_id=match_id,
            base_url="http://test",
            run_dir=tmp_path,
            model=f"test/configured-{slot.value}",
            executable="pi",
            thinking="low",
            timeout=5,
            budget=budget,
            stop=asyncio.Event(),
            log_mode=mode,
            on_ai_cost=costs,
            on_ai_timing=timings,
        )
        recorded_slot, cost = costs.call_args.args
        assert recorded_slot is slot
        assert cost.display() == ("$0.015345", "$0.000000", "unavailable")[turn - 1]
        timed_slot, timing = timings.call_args.args
        assert timed_slot is slot and timing.turns == 1 and timing.seconds > 0
        assert (timing.costed_responses, timing.responses) == ((2, 2), (1, 1), (0, 2))[turn - 1]

    output = capsys.readouterr().out.splitlines()
    summaries = [line for line in output if " Timing: " in line]
    expected_models = [
        ("[AI 1 · Day 1 · Turn 1]", "test/resolved"),
        ("[AI 2 · Day 1 · Turn 2]", "other/vendor/model-v2"),
        ("[AI 1 · Day 1 · Turn 3]", "test/configured-slot_1 (configured)"),
    ]
    if mode is None:
        assert summaries == []
    else:
        for summary, (prefix, model) in zip(summaries, expected_models, strict=True):
            assert summary.startswith(f"{prefix} Timing: ")
            assert summary.endswith(f" · AI model: {model}")

    lines = [line for line in output if "Cost (estimated USD)" in line]
    assert lines == (
        [
            "[AI 1 · Day 1 · Turn 1] Cost (estimated USD): turn $0.015345, match total $0.015345",
            "[AI 2 · Day 1 · Turn 2] Cost (estimated USD): turn $0.000000, match total $0.015345",
            (
                "[AI 1 · Day 1 · Turn 3] Cost (estimated USD): turn unavailable, "
                "match total $0.015345 (partial)"
            ),
        ]
        if mode
        else []
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("outcome", "expected_error", "continuation"),
    [
        ("rollback_then_end", None, play.UNCOMMITTED_TURN_INSTRUCTION),
        ("committed_action_then_end", None, play.COMMITTED_TURN_INSTRUCTION),
        ("always_open", "without ending its turn", None),
        ("recovery_after_rollback", "requires recovery", None),
    ],
)
async def test_ai_host_continues_a_turn_aw2_left_open(
    tmp_path, monkeypatch, capsys, outcome, expected_error, continuation
) -> None:
    from aw2_lab.match_contract import MatchLifecycle

    open_turn = _turn_state(lifecycle=MatchLifecycle.PLAYABLE, active_slot=1)
    if outcome == "rollback_then_end":
        turns = [open_turn, _turn_state(lifecycle=MatchLifecycle.PLAYABLE, active_slot=2)]
    elif outcome == "committed_action_then_end":
        # The action committed but the host never ended the turn, so the second
        # attempt must be told the board moved rather than rolled back.
        committed = _turn_state(
            lifecycle=MatchLifecycle.PLAYABLE, active_slot=1, units=((3, 5, 7),), revision=2
        )
        turns = [
            committed,
            _turn_state(lifecycle=MatchLifecycle.PLAYABLE, active_slot=2),
        ]
    elif outcome == "always_open":
        turns = [open_turn] * 3
    else:
        turns = [
            open_turn,
            _turn_state(lifecycle=MatchLifecycle.RECOVERY_REQUIRED, active_slot=1),
        ]
    queue = list(turns)

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def wait_for_turn(self, *args, **kwargs):
            return open_turn

        async def state(self, *args):
            return queue.pop(0) if queue else turns[-1]

    monkeypatch.setattr(play, "AsyncAW2Client", lambda *a, **kw: Client())
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "provider"))
    commands = []

    class Process:
        returncode = None
        pid = 987654

        async def wait(self):
            self.returncode = 0
            return 0

    async def spawn(*args, **kwargs):
        commands.append(args)
        if outcome == "rollback_then_end":
            line = b'{"type":"tool_execution_start","toolName":"mcp__aw2__end_turn"}\n'
            kwargs["stdout"].write(line)
            kwargs["stdout"].flush()
        return Process()

    monkeypatch.setattr(play.asyncio, "create_subprocess_exec", spawn)
    stop = asyncio.Event()
    budget = play.TurnBudget(1)
    run = play.ai_player(
        slot=PlayerSlot.SLOT_1,
        token="p" * 40,
        match_id=uuid4(),
        base_url="http://test",
        run_dir=tmp_path,
        model="test/model",
        executable="pi",
        thinking="low",
        timeout=5,
        budget=budget,
        stop=stop,
        attempts=3,
        log_mode="summary" if outcome == "rollback_then_end" else None,
    )
    if expected_error:
        with pytest.raises(play.PlayError, match=expected_error):
            await run
    else:
        await run
        assert stop.is_set()
        assert budget.completed == 1
    assert len(commands) == len(turns)
    instructions, briefs = zip(
        *(command[-1].split("\nCurrent turn brief: ", 1) for command in commands),
        strict=True,
    )
    assert instructions[0] == play.FIRST_TURN_INSTRUCTION
    assert '"player_slot":"slot_1","revision":1' in briefs[0]
    if continuation is not None:
        assert instructions[1] == continuation
        assert "rolled back" not in instructions[1]
        if outcome == "committed_action_then_end":
            assert '"revision":2' in briefs[1]
    else:
        for instruction in instructions[1:]:
            assert instruction == play.UNCOMMITTED_TURN_INSTRUCTION
    log = tmp_path / PlayerSlot.SLOT_1.value / "turn-1.jsonl"
    assert log.exists()
    output = capsys.readouterr().out.splitlines()
    assert ("AI turn limit reached (--max-ai-turns=1)." in output) is (expected_error is None)
    summaries = [line for line in output if "Timing:" in line]
    if outcome == "rollback_then_end":
        rendered = [line for line in output if "Calling" in line]
        assert rendered == [
            "[AI 1 · Day 1 · Turn 1 · Attempt 1/3] Calling end turn",
            "[AI 1 · Day 1 · Turn 1 · Attempt 2/3] Calling end turn",
        ]
        assert len(summaries) == 1
        assert summaries[0].startswith("[AI 1 · Day 1 · Turn 1] Timing: total ")
        assert len(log.read_bytes().splitlines()) == 2
    else:
        assert summaries == []


def test_ai_prompt_teaches_the_host_to_resume_a_rolled_back_turn() -> None:
    from importlib.resources import files
    from pathlib import Path

    prompts = (
        files("aw2_lab").joinpath("ai_prompt.md").read_text(),
        (Path(__file__).resolve().parent.parent / "examples" / "pi-host" / "system.md").read_text(),
    )
    for prompt in prompts:
        assert "rolled_back" in prompt
        assert "recovery_required" in prompt


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["pvp", "ai-vs-player", "ai-vs-ai"])
async def test_stale_client_is_rejected_before_creating_or_starting_a_match(
    tmp_path, monkeypatch, mode
):
    rom = tmp_path / "rom.gba"
    rom.touch()
    assets = tmp_path / "old-client"
    assets.mkdir()
    (assets / "index.html").write_text('<html><div id="root"></div></html>')
    root = tmp_path / "run"
    args = play.parser().parse_args(
        [mode, "--rom", str(rom), "--client-dist", str(assets), "--run-dir", str(root)]
    )

    def unexpected(*args, **kwargs):
        raise AssertionError("A stale client must fail before binding ports or starting anything")

    monkeypatch.setattr(play, "bind_local", unexpected)
    monkeypatch.setattr(play, "create_app", unexpected)
    with pytest.raises(play.PlayError, match="automatic match connection"):
        await play.run(args)
    assert not root.exists()


def test_client_handoff_version_is_required_and_parsed_as_html(tmp_path):
    index = tmp_path / "index.html"
    index.write_text("<META content='1' name='aw2-local-launch'>")
    play.validate_client_assets(tmp_path)
    index.write_text('<meta name="aw2-local-launch" content="2">')
    with pytest.raises(play.PlayError, match="incompatible"):
        play.validate_client_assets(tmp_path)
    index.unlink()
    with pytest.raises(play.PlayError, match="Client build missing"):
        play.validate_client_assets(tmp_path)


def test_run_directory_display_escapes_undecodable_bytes():
    # Undecodable path bytes decode to surrogates, which JSON cannot serialize.
    root = Path(os.fsdecode(b"/tmp/aw2-run-\xff"))
    display = play._display_run_directory(root)
    assert display == "/tmp/aw2-run-\\xff"
    assert json.dumps({"run_directory": display}) == '{"run_directory": "/tmp/aw2-run-\\\\xff"}'
