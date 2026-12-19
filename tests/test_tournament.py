"""Tournament rules, durable resume, and opt-in emulator acceptance."""

import asyncio
import json
import os
from collections import Counter
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from test_replay import saved_run
from test_state_validation import memory as memory  # noqa: PLC0414

from aw2_lab import play, tournament
from aw2_lab.ai_turn_log import InferenceCost, TurnMetrics
from aw2_lab.api.tournament_view import create_tournament_app
from aw2_lab.match_contract import (
    CommandResult,
    CommandStatus,
    EndTurnAction,
    MatchLifecycle,
    PlayerSlot,
    PowerActivation,
    SurrenderAction,
)
from aw2_lab.match_events import (
    CommandUpdatedEvent,
    MatchUpdatedEvent,
    PowerUpdatedEvent,
    SnapshotEvent,
)
from aw2_lab.sdk import AsyncAW2Client
from aw2_lab.state_model import VersusOutcome, VersusPlayerResult

MODELS = tuple(f"provider/model-{index}" for index in range(16))


def event(size=4, **settings):
    config = tournament.TournamentConfig(size=size, models=MODELS[:size], seed=42)
    return tournament.Tournament.create(config, tournament.PlaySettings(**settings))


def score(game, outcome):
    game.result = tournament.GameResult(match_id=uuid4(), outcome=outcome)


def test_play_settings_default_to_the_compact_profile():
    assert tournament.PlaySettings().ai_mcp_profile == "compact"
    assert tournament.PlaySettings(ai_mcp_profile="standard").ai_mcp_profile == "standard"


@pytest.mark.parametrize("size, expected_games", [(4, 14), (8, 20), (16, 40)])
def test_schedule_balances_groups_and_swaps_playoff_sides(size, expected_games):
    bracket = event(size)
    other_config = bracket.config.model_copy(update={"models": MODELS[:size][::-1]})
    other = tournament.Tournament.create(other_config, bracket.play_settings)
    assert bracket.groups == other.groups
    group_games = list(bracket.games)
    assert len(group_games) == size // 4 * 6
    assert Counter(player for game in group_games for player in (game.slot_1, game.slot_2)) == {
        model: 3 for model in MODELS[:size]
    }
    assert set(Counter(game.slot_1 for game in group_games).values()) == {1, 2}
    assert len({frozenset((game.slot_1, game.slot_2)) for game in group_games}) == len(group_games)
    for game in group_games:
        score(game, "draw")
    bracket.advance()
    a = bracket.groups["A"]
    first_round = bracket.series_standings()
    if size == 4:
        expected_pairs = [(a[0], a[3]), (a[1], a[2])]
    else:
        b = bracket.groups["B"]
        expected_pairs = [(a[0], b[1]), (b[0], a[1])]
        if size == 16:
            c, d = bracket.groups["C"], bracket.groups["D"]
            expected_pairs = [(a[0], b[1]), (c[0], d[1]), (b[0], a[1]), (d[0], c[1])]
    assert [row.models for row in first_round.values()] == expected_pairs
    processed = len(group_games)
    while not bracket.completed:
        for first, second in zip(
            bracket.games[processed::2],
            bracket.games[processed + 1 :: 2],
            strict=True,
        ):
            assert (first.slot_1, first.slot_2) == (second.slot_2, second.slot_1)
            score(first, "draw")
            score(second, "draw")
        processed = len(bracket.games)
        bracket.advance()
    series = bracket.series_standings()
    assert len(bracket.games) == expected_games
    assert len({game.id for game in bracket.games}) == expected_games
    assert all(row.decided_by_seed for row in series.values())
    assert tournament.podium(series) == {
        "first": a[0],
        "second": a[1] if size == 4 else b[0],
        "third": {4: a[2], 8: a[1], 16: bracket.groups.get("C", a)[0]}[size],
    }
    assert all(row.elo == 1500 for row in bracket.ratings())


def test_multi_map_schedule_mirrors_groups_and_finishes_full_series(tmp_path):
    maps = ("sabre_range", "bean_island")
    config = tournament.TournamentConfig(size=4, models=MODELS[:4], seed=42, maps=maps)
    bracket = tournament.Tournament.create(config, tournament.PlaySettings())
    group_games = tuple(bracket.games)
    assert len(group_games) == 24
    assert bracket.game_count == 40
    pairs = Counter((game.map, game.slot_1, game.slot_2) for game in group_games)
    assert len(pairs) == 24 and set(pairs.values()) == {1}
    assert all(pairs[map_id, blue, red] == 1 for map_id, red, blue in pairs)
    for game in group_games:
        score(game, "draw")
    bracket.advance()
    series = bracket.games[24:28]
    assert tuple(game.map for game in series) == (
        "sabre_range",
        "sabre_range",
        "bean_island",
        "bean_island",
    )
    for game in series[:2]:
        score(game, "draw")
    assert bracket.series_standings()[series[0].pairing].winner is None

    tournament.write_report(tmp_path, bracket)
    resumed = tournament.read_report(tmp_path)
    assert resumed.games == bracket.games and resumed.game_count == 40
    while not resumed.completed:
        for game in resumed.games:
            if game.result is None:
                score(game, "draw")
        resumed.advance()
    assert len(resumed.games) == 40
    assert all(item.decided_by_seed for item in resumed.series_standings().values())


@pytest.mark.anyio
async def test_execute_passes_the_scheduled_map_to_play(tmp_path, monkeypatch):
    config = tournament.TournamentConfig(
        size=4, models=MODELS[:4], maps=("sabre_range", "bean_island")
    )
    bracket = tournament.Tournament.create(config, tournament.PlaySettings())
    game = next(game for game in bracket.games if game.map == "bean_island")
    launch = AsyncMock()

    async def run_one(directory, tournament, play_game, stop):
        await play_game(game, directory / "trial", None, None, None, None, None)

    monkeypatch.setattr(tournament, "run_tournament", run_one)
    monkeypatch.setattr(play, "run", launch)
    monkeypatch.setattr(play, "stop_on_signals", lambda _stop: nullcontext())
    await tournament.execute(SimpleNamespace(open_browser=False), tmp_path, bracket)
    assert launch.await_args.kwargs["config"].map_id == game.map


SANDBOXED_LOCAL_MODELS = ("local/model-a", "local/model-b", "local/model-c", "local/model-d")


def test_unsandboxed_local_roster_keeps_the_medium_default():
    # The local-seat downgrade is scoped to sandboxed rosters; an unsandboxed
    # local entrant must not silence thinking for the hosted seats beside it.
    bracket = tournament.Tournament.create(
        tournament.TournamentConfig(size=4, models=SANDBOXED_LOCAL_MODELS, seed=42),
        tournament.PlaySettings(),
    )
    assert bracket.play_settings.thinking == "medium"


@pytest.mark.anyio
async def test_execute_passes_an_unset_level_through_for_per_seat_resolution(tmp_path, monkeypatch):
    # A saved sandboxed report can carry an unset level; execute passes it
    # through so each game resolves its own per-seat effective levels, and the
    # tournament report keeps the unset level instead of guessing one.
    bracket = tournament.Tournament.create(
        tournament.TournamentConfig(size=4, models=SANDBOXED_LOCAL_MODELS, seed=42),
        tournament.PlaySettings(sandbox_pi=True, thinking="off"),
    )
    bracket = bracket.model_copy(
        update={"play_settings": bracket.play_settings.model_copy(update={"thinking": None})}
    )
    game = bracket.games[0]
    launch = AsyncMock()

    async def run_one(directory, tournament, play_game, stop):
        await play_game(game, directory / "trial", None, None, None, None, None)

    monkeypatch.setattr(tournament, "run_tournament", run_one)
    monkeypatch.setattr(play, "run", launch)
    monkeypatch.setattr(play, "stop_on_signals", lambda _stop: nullcontext())
    await tournament.execute(SimpleNamespace(open_browser=False), tmp_path, bracket)
    assert launch.await_args.args[0].thinking is None
    assert bracket.play_settings.thinking is None


def test_run_announces_per_seat_thinking_for_an_unset_level(tmp_path, monkeypatch, capsys, caplog):
    config = tmp_path / "tournament.toml"
    config.write_text(
        "size = 4\n"
        'models = ["local/model-a", "local/model-b", "local/model-c", "local/model-d"]\n'
        "seed = 42\n"
    )
    run_dir = tmp_path / "run"
    monkeypatch.setattr(tournament, "preflight", lambda args: None)
    monkeypatch.delenv("AW2_PI_LOCAL_BASE_URL", raising=False)
    with (
        caplog.at_level("WARNING", logger="aw2_lab.pi_sandbox"),
        pytest.raises(SystemExit) as exit_info,
    ):
        tournament.main(["run", str(config), "--run-dir", str(run_dir), "--sandbox-pi"])
    assert exit_info.value.code == 1
    # The implicit thinking default no longer downgrades the roster to off;
    # local seats record off on their own while hosted seats keep the launcher
    # default. The run still stops at the operator local-server check.
    assert "AW2_PI_LOCAL_BASE_URL" in capsys.readouterr().err
    assert "record thinking off" in caplog.text
    assert not run_dir.exists()


def test_thinking_label_describes_the_per_seat_policy():
    # A uniform roster resolves to one level, labelled like an explicit run:
    # hosted-only keeps the launcher default, local-only records off.
    hosted = event(sandbox_pi=True, thinking=None)
    assert tournament.thinking_label(hosted) == tournament.DEFAULT_THINKING
    # The saved run-level setting stays unset; the label is display-only.
    assert hosted.play_settings.thinking is None
    local_only = tournament.Tournament.create(
        tournament.TournamentConfig(
            size=4, models=("local/a", "local/b", "local/c", "local/d"), seed=42
        ),
        tournament.PlaySettings(sandbox_pi=True),
    )
    assert tournament.thinking_label(local_only) == "off"
    mixed = tournament.Tournament.create(
        tournament.TournamentConfig(
            size=4,
            models=("local/a", "openai/b", "openai/c", "openai/d"),
            seed=42,
        ),
        tournament.PlaySettings(sandbox_pi=True),
    )
    assert tournament.thinking_label(mixed) == "per seat (hosted default, local off)"
    assert tournament.thinking_label(event(thinking="off")) == "off"
    # Legacy or manually edited reports keep claiming Unavailable rather than
    # inventing a level the saved report never recorded.
    legacy = event().model_copy(update={"play_settings": tournament.PlaySettings(thinking=None)})
    assert tournament.thinking_label(legacy) is None


def test_create_marks_sandboxed_reports_resolved_per_seat():
    # A sandboxed unset report keeps the level unset and carries the marker
    # that lets the view label the per-seat policy.
    sandboxed = event(sandbox_pi=True, thinking=None)
    assert sandboxed.play_settings.thinking is None
    assert sandboxed.play_settings.per_seat_thinking is True
    # A non-sandboxed unset report records the launcher default, unmarked.
    hosted = event()
    assert hosted.play_settings.thinking == tournament.DEFAULT_THINKING
    assert hosted.play_settings.per_seat_thinking is False
    # Explicit levels stay untouched for every roster.
    explicit = event(sandbox_pi=True, thinking="off")
    assert explicit.play_settings.thinking == "off"
    assert explicit.play_settings.per_seat_thinking is False


def test_thinking_label_stays_unavailable_for_legacy_sandboxed_reports():
    # A sandboxed report whose unset level predates per-seat resolution has an
    # unknown history; only reports the current create() marks get the label.
    legacy = event(sandbox_pi=True, thinking=None).model_copy(
        update={"play_settings": tournament.PlaySettings(sandbox_pi=True, thinking=None)}
    )
    assert legacy.play_settings.thinking is None
    assert legacy.play_settings.per_seat_thinking is False
    assert tournament.thinking_label(legacy) is None


def test_write_report_omits_the_per_seat_marker_when_unset(tmp_path):
    # Earlier releases reject unknown PlaySettings fields, so a report only
    # carries the marker when it is set; explicit-level reports stay readable
    # by those releases.
    bracket = event(thinking="high")
    tournament.write_report(tmp_path, bracket)
    saved = json.loads((tmp_path / tournament.REPORT_NAME).read_text())
    assert "per_seat_thinking" not in saved["play_settings"]

    sandboxed = event(sandbox_pi=True, thinking=None)
    tournament.write_report(tmp_path, sandboxed)
    saved = json.loads((tmp_path / tournament.REPORT_NAME).read_text())
    assert saved["play_settings"]["per_seat_thinking"] is True
    assert tournament.read_report(tmp_path).play_settings.per_seat_thinking is True


def test_run_still_rejects_explicit_thinking_for_sandboxed_local_seats(
    tmp_path, monkeypatch, capsys
):
    config = tmp_path / "tournament.toml"
    config.write_text(
        "size = 4\n"
        'models = ["local/model-a", "local/model-b", "local/model-c", "local/model-d"]\n'
        "seed = 42\n"
    )
    run_dir = tmp_path / "run"
    monkeypatch.setattr(tournament, "preflight", lambda args: None)
    with pytest.raises(SystemExit) as exit_info:
        tournament.main(
            ["run", str(config), "--run-dir", str(run_dir), "--sandbox-pi", "--thinking", "medium"]
        )
    assert exit_info.value.code == 1
    assert "thinking off" in capsys.readouterr().err
    assert not run_dir.exists()


def test_resume_adds_no_attempt_for_a_sandboxed_local_report(tmp_path, monkeypatch):
    bracket = tournament.Tournament.create(
        tournament.TournamentConfig(size=4, models=SANDBOXED_LOCAL_MODELS, seed=42),
        tournament.PlaySettings(sandbox_pi=True, thinking="medium"),
    )
    tournament.write_report(tmp_path, bracket)
    monkeypatch.setattr(tournament, "preflight", lambda args: None)
    with pytest.raises(SystemExit) as exit_info:
        tournament.main(["resume", str(tmp_path)])
    assert exit_info.value.code == 1
    resumed = tournament.read_report(tmp_path)
    assert all(not game.attempts for game in resumed.games)


def test_run_fails_before_saving_when_the_local_server_url_is_unset(tmp_path, monkeypatch, capsys):
    config = tmp_path / "tournament.toml"
    config.write_text(
        "size = 4\n"
        'models = ["local/model-a", "local/model-b", "local/model-c", "local/model-d"]\n'
        "seed = 42\n"
    )
    run_dir = tmp_path / "run"
    monkeypatch.setattr(tournament, "preflight", lambda args: None)
    monkeypatch.delenv("AW2_PI_LOCAL_BASE_URL", raising=False)
    with pytest.raises(SystemExit) as exit_info:
        tournament.main(
            ["run", str(config), "--run-dir", str(run_dir), "--sandbox-pi", "--thinking", "off"]
        )
    assert exit_info.value.code == 1
    assert "AW2_PI_LOCAL_BASE_URL" in capsys.readouterr().err
    assert not run_dir.exists()


def test_resume_adds_no_attempt_when_the_local_server_url_is_invalid(tmp_path, monkeypatch):
    bracket = tournament.Tournament.create(
        tournament.TournamentConfig(size=4, models=SANDBOXED_LOCAL_MODELS, seed=42),
        tournament.PlaySettings(sandbox_pi=True, thinking="off"),
    )
    tournament.write_report(tmp_path, bracket)
    monkeypatch.setattr(tournament, "preflight", lambda args: None)
    monkeypatch.setenv("AW2_PI_LOCAL_BASE_URL", "ftp://example.invalid")
    with pytest.raises(SystemExit) as exit_info:
        tournament.main(["resume", str(tmp_path)])
    assert exit_info.value.code == 1
    resumed = tournament.read_report(tmp_path)
    assert all(not game.attempts for game in resumed.games)


@pytest.mark.parametrize(
    "settings, models, base_url",
    [
        (
            tournament.PlaySettings(sandbox_pi=False, thinking="medium"),
            SANDBOXED_LOCAL_MODELS,
            None,
        ),
        (
            tournament.PlaySettings(sandbox_pi=True, thinking="off"),
            SANDBOXED_LOCAL_MODELS,
            "http://127.0.0.1:12082/v1",
        ),
        (
            tournament.PlaySettings(sandbox_pi=True, thinking="medium"),
            ("openai/model-0", "openai/model-1", "openai/model-2", "openai/model-3"),
            None,
        ),
    ],
)
def test_validate_sandbox_roster_allows_compatible_runs(settings, models, base_url, monkeypatch):
    if base_url is None:
        monkeypatch.delenv("AW2_PI_LOCAL_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("AW2_PI_LOCAL_BASE_URL", base_url)
    bracket = tournament.Tournament.create(
        tournament.TournamentConfig(size=4, models=models, seed=42), settings
    )
    tournament.validate_sandbox_roster(bracket)


def test_validate_sandbox_roster_scopes_to_the_given_models(monkeypatch):
    monkeypatch.delenv("AW2_PI_LOCAL_BASE_URL", raising=False)
    bracket = tournament.Tournament.create(
        tournament.TournamentConfig(size=4, models=SANDBOXED_LOCAL_MODELS, seed=42),
        tournament.PlaySettings(sandbox_pi=True, thinking="off"),
    )
    tournament.validate_sandbox_roster(bracket, ["openai/model-e"])
    with pytest.raises(ValueError, match="AW2_PI_LOCAL_BASE_URL"):
        tournament.validate_sandbox_roster(bracket, ["local/model-a"])


def test_validate_sandbox_roster_rejects_an_unsupported_provider_behind_a_local_seat(monkeypatch):
    # A mixed roster must not slip an unsupported provider past the before-storage
    # preflight just because the provider scan would stop at a local seat first;
    # every entrant is resolved, so the unsupported provider still fails the roster.
    monkeypatch.delenv("AW2_PI_LOCAL_BASE_URL", raising=False)
    bracket = tournament.Tournament.create(
        tournament.TournamentConfig(
            size=4,
            models=("local/model-a", "anthropic/model", "openai/model-c", "openai/model-d"),
            seed=42,
        ),
        tournament.PlaySettings(sandbox_pi=True, thinking=None),
    )
    with pytest.raises(ValueError, match="Sandboxed Pi requires"):
        tournament.validate_sandbox_roster(bracket)


COMPUTER_ROSTER = (tournament.COMPUTER_MODEL, *MODELS[1:4])


def computer_event(**settings):
    config = tournament.TournamentConfig(size=4, models=COMPUTER_ROSTER, seed=42)
    return tournament.Tournament.create(config, tournament.PlaySettings(**settings))


def test_computer_entrant_round_trips_through_the_report(tmp_path):
    bracket = computer_event()
    assert tournament.COMPUTER_MODEL in bracket.config.models
    tournament.write_report(tmp_path, bracket)
    resumed = tournament.read_report(tmp_path)
    assert resumed.config.models == bracket.config.models
    assert any(tournament.computer_seats(game) for game in resumed.games)


def test_game_match_configuration_marks_only_the_computer_seat():
    bracket = computer_event()
    computer_game = next(game for game in bracket.games if tournament.computer_seats(game))
    model_game = next(game for game in bracket.games if not tournament.computer_seats(game))
    (seat,) = tournament.computer_seats(computer_game)
    config = tournament.game_match_configuration(bracket, computer_game)
    assert {player.slot: player.control for player in config.players} == {
        PlayerSlot.SLOT_1.value: "computer" if seat is PlayerSlot.SLOT_1 else "external",
        PlayerSlot.SLOT_2.value: "computer" if seat is PlayerSlot.SLOT_2 else "external",
    }
    other = tournament.game_match_configuration(bracket, model_game)
    assert all(player.control == "external" for player in other.players)


def test_game_match_configuration_keeps_the_scheduled_map():
    config = tournament.TournamentConfig(
        size=4, models=COMPUTER_ROSTER, seed=42, maps=("sabre_range", "bean_island")
    )
    bracket = tournament.Tournament.create(config, tournament.PlaySettings())
    game = next(
        candidate
        for candidate in bracket.games
        if candidate.map is not None and tournament.computer_seats(candidate)
    )
    resolved = tournament.game_match_configuration(bracket, game)
    assert resolved.map_id == game.map
    assert sum(player.control == "computer" for player in resolved.players) == 1


@pytest.mark.anyio
async def test_execute_launches_the_computer_seat_without_a_model(tmp_path, monkeypatch):
    bracket = computer_event()
    game = next(candidate for candidate in bracket.games if tournament.computer_seats(candidate))
    (seat,) = tournament.computer_seats(game)
    other = 2 if seat is PlayerSlot.SLOT_1 else 1
    launch = AsyncMock()

    async def run_one(directory, tournament, play_game, stop):
        await play_game(game, directory / "trial", None, None, None, None, None)

    monkeypatch.setattr(tournament, "run_tournament", run_one)
    monkeypatch.setattr(play, "run", launch)
    monkeypatch.setattr(play, "stop_on_signals", lambda _stop: nullcontext())
    await tournament.execute(SimpleNamespace(open_browser=False), tmp_path, bracket)
    args = launch.await_args.args[0]
    config = launch.await_args.kwargs["config"]
    assert {player.slot: player.control for player in config.players}[seat.value] == "computer"
    assert getattr(args, f"model_{seat.value[-1]}") is None
    assert getattr(args, f"model_{other}") == getattr(game, f"slot_{other}")


@pytest.mark.anyio
async def test_computer_seat_records_zero_inference_cost(tmp_path):
    bracket = computer_event()
    game = next(candidate for candidate in bracket.games if tournament.computer_seats(candidate))
    (computer_slot,) = tournament.computer_seats(game)
    model_slot = PlayerSlot.SLOT_2 if computer_slot is PlayerSlot.SLOT_1 else PlayerSlot.SLOT_1
    stop = asyncio.Event()

    async def play_game(candidate, directory, ready, record, record_cost, observe, record_timing):
        match_id = uuid4()
        ready(match_id)
        if candidate is game:
            record_cost(model_slot, InferenceCost(Decimal("0.01"), reported=True))
            record(tournament.GameResult(match_id=match_id, outcome=model_slot.value))
            stop.set()
        else:
            record(tournament.GameResult(match_id=match_id, outcome="draw"))

    await tournament.run_tournament(tmp_path, bracket, play_game, stop)
    [attempt] = game.attempts
    assert attempt.costs[computer_slot] == InferenceCost(Decimal(0), reported=True)
    costs = bracket.inference_costs()
    assert costs.models[tournament.COMPUTER_MODEL].display() == "$0.000000"
    assert costs.games[game.id].display() == "$0.010000"
    report = json.loads((tmp_path / tournament.REPORT_NAME).read_text())
    assert report["costs"]["models"][tournament.COMPUTER_MODEL]["usd"] == "0"
    assert bracket.status == "paused"


def test_computer_seat_cost_stays_zero_without_recorded_attempt_costs():
    # An interrupted attempt never records costs; the native computer seat
    # still contributes its exact zero while the model seat beside it stays
    # the only missing cost data.
    bracket = computer_event()
    game = next(candidate for candidate in bracket.games if tournament.computer_seats(candidate))
    game.attempts.append(tournament.Attempt(directory="abandoned"))
    costs = bracket.inference_costs()
    assert costs.games[game.id].display() == "$0.000000 (partial)"
    assert costs.models[tournament.COMPUTER_MODEL].display() == "$0.000000"
    model = game.slot_2 if tournament.computer_seats(game)[0] is PlayerSlot.SLOT_1 else game.slot_1
    assert costs.models[model].display() == "unavailable"
    assert costs.total.display() == "$0.000000 (partial)"


def test_results_standings_and_elo_count_the_computer_entrant():
    bracket = computer_event()
    game = next(candidate for candidate in bracket.games if tournament.computer_seats(candidate))
    (computer_slot,) = tournament.computer_seats(game)
    score(game, "slot_1" if computer_slot is PlayerSlot.SLOT_1 else "slot_2")
    standings = {row.model: row for rows in bracket.group_standings().values() for row in rows}
    assert standings[tournament.COMPUTER_MODEL].wins == 1
    ratings = {row.model: row for row in bracket.ratings()}
    assert ratings[tournament.COMPUTER_MODEL].elo > tournament.INITIAL_ELO
    assert ratings[tournament.COMPUTER_MODEL].wins == 1
    assert sum(row.elo for row in ratings.values()) == pytest.approx(6000)


def test_validate_sandbox_roster_ignores_the_computer_entrant(monkeypatch):
    monkeypatch.delenv("AW2_PI_LOCAL_BASE_URL", raising=False)
    bracket = tournament.Tournament.create(
        tournament.TournamentConfig(
            size=4,
            models=(
                tournament.COMPUTER_MODEL,
                "openai/model-a",
                "openai/model-b",
                "openai/model-c",
            ),
            seed=42,
        ),
        tournament.PlaySettings(sandbox_pi=True, thinking="off"),
    )
    tournament.validate_sandbox_roster(bracket)
    tournament.validate_sandbox_roster(bracket, tournament.unscored_models(bracket))


def test_resume_does_not_require_the_local_server_for_eliminated_entrants(tmp_path, monkeypatch):
    models = (
        *SANDBOXED_LOCAL_MODELS,
        "openai/model-e",
        "openai/model-f",
        "openai/model-g",
        "openai/model-h",
    )
    # Seed 0 shuffles the roster into groups holding two local and two
    # hosted models each, so hosted group winners eliminate every local.
    bracket = tournament.Tournament.create(
        tournament.TournamentConfig(size=8, models=models, seed=0),
        tournament.PlaySettings(sandbox_pi=True, thinking="off"),
    )
    # Hosted models win every group game, eliminating all local entrants.
    for game in bracket.games:
        hosted = game.slot_1 if game.slot_1.startswith("openai/") else game.slot_2
        score(game, "slot_1" if hosted == game.slot_1 else "slot_2")
    bracket.advance()
    assert bracket.stage == "semifinal"
    assert all(model.startswith("openai/") for model in tournament.unscored_models(bracket))
    tournament.write_report(tmp_path, bracket)
    monkeypatch.setattr(tournament, "preflight", lambda args: None)
    monkeypatch.delenv("AW2_PI_LOCAL_BASE_URL", raising=False)
    executed = []

    async def fake_execute(args, directory, resumed):
        executed.append(resumed)

    monkeypatch.setattr(tournament, "execute", fake_execute)
    tournament.main(["resume", str(tmp_path)])
    assert [report.stage for report in executed] == ["semifinal"]
    saved = tournament.read_report(tmp_path)
    assert all(not game.attempts for game in saved.games)


def test_group_head_to_head_breaks_tie_before_draw_order():
    a, b, c, d = MODELS[:4]

    def win(first, second):
        game = tournament.Game(id=f"{first}-{second}", pairing="A", slot_1=first, slot_2=second)
        score(game, "slot_1")
        return game

    rows = tournament.rank_group(
        (b, a, c, d),
        [
            win(a, b),
            win(b, c),
            win(c, a),
            win(a, d),
            win(b, d),
            win(d, c),
        ],
    )
    assert [(row.model, row.points) for row in rows] == [(a, 6), (b, 6), (d, 3), (c, 3)]


def test_elo_uses_raw_game_outcomes_and_both_pre_game_ratings():
    bracket = event()
    first, second = bracket.games[0], bracket.games[2]
    score(first, "slot_1")
    score(second, "draw")
    ratings = {row.model: row for row in bracket.ratings()}
    assert ratings[first.slot_2].elo == 1484
    change = 32 * (0.5 - 1 / (1 + 10 ** (-16 / 400)))
    assert ratings[first.slot_1].elo == pytest.approx(1516 + change)
    assert ratings[second.slot_2].elo == pytest.approx(1500 - change)
    assert ratings[first.slot_1].wins == 1 and ratings[first.slot_1].draws == 1
    assert sum(row.elo for row in ratings.values()) == pytest.approx(6000)
    history = bracket.elo_history()
    assert [game_id for game_id, _ in history] == [first.id, second.id]
    assert history[0][1] == {first.slot_1: 1516, first.slot_2: 1484}
    assert history[1][1] == {model: ratings[model].elo for model in (second.slot_1, second.slot_2)}


def test_playoff_series_counts_each_model_across_the_slot_swap():
    bracket = event()
    for game in bracket.games:
        score(game, "draw")
    bracket.advance()
    first, second = bracket.games[6:8]
    score(first, "slot_2")
    score(second, "slot_1")
    series = bracket.series_standings()[first.pairing]
    assert series.score == (0, 2)
    assert series.winner == first.slot_2 and series.loser == first.slot_1
    assert not series.decided_by_seed


@pytest.mark.parametrize(
    "changes",
    [
        {"size": 6},
        {"models": MODELS[:3]},
        {"models": (MODELS[0],) * 4},
        {"models": (*MODELS[:3], "unqualified")},
        {"models": (*MODELS[:3], "Computer")},
        {"models": ("computer", "computer", MODELS[1], MODELS[2])},
        {"map": "four_corners"},
        {"maps": ("sabre_range",)},
        {"maps": ("sabre_range", "sabre_range")},
        {"maps": ("sabre_range", "four_corners")},
        {"co": "invalid"},
        {"co_1": "andy", "co_2": "max"},
        {"day_limit": 4},
        {"seed": -1},
    ],
)
def test_rejects_invalid_tournament_config(changes):
    with pytest.raises(ValidationError):
        tournament.TournamentConfig.model_validate({"size": 4, "models": MODELS[:4]} | changes)


@pytest.mark.parametrize("options, co", [({}, "andy"), ({"co": "sami"}, "sami")])
def test_every_tournament_slot_uses_the_shared_co(options, co):
    config = tournament.TournamentConfig.model_validate({"size": 4, "models": MODELS[:4]} | options)
    assert tuple(player.co_id for player in config.match_configuration().players) == (co, co)


@pytest.mark.parametrize(
    "outcomes, expected",
    [
        (("win", "loss"), "slot_1"),
        (("loss", "win"), "slot_2"),
        (("draw", "draw"), "draw"),
        (("win", "win"), None),
        (("unknown", "loss"), None),
        ((), None),
    ],
)
def test_requires_verified_two_slot_match_result(outcomes, expected):
    match_id = uuid4()
    state = SimpleNamespace(
        settled=True,
        summary=SimpleNamespace(lifecycle=MatchLifecycle.FINISHED, match_id=match_id),
        observation=SimpleNamespace(
            game_state=SimpleNamespace(
                versus_result=tuple(
                    VersusPlayerResult(PlayerSlot(f"slot_{slot}"), VersusOutcome(outcome))
                    for slot, outcome in enumerate(outcomes, 1)
                ),
                versus_final_day=5,
            )
        ),
    )
    if expected:
        result = tournament.GameResult.from_match(state)
        assert (result.match_id, result.outcome, result.final_day) == (match_id, expected, 5)
    else:
        with pytest.raises(tournament.TournamentError, match="without a verified"):
            tournament.GameResult.from_match(state)


@pytest.mark.anyio
async def test_failure_and_interrupt_resume_only_unscored_games(tmp_path, capsys):
    bracket = event(8)
    stop = asyncio.Event()
    played = []

    async def play_game(game, directory, ready, record, record_cost, observe, record_timing):
        match_id = uuid4()
        ready(match_id)
        played.append((game.id, directory.name, match_id))
        if game is bracket.games[0]:
            record_cost(PlayerSlot.SLOT_1, InferenceCost(Decimal("0.01"), reported=True))
        if len(played) == 2:
            record_cost(PlayerSlot.SLOT_1, InferenceCost(Decimal("0.02"), reported=True))
            record_timing(PlayerSlot.SLOT_1, TurnMetrics(turns=1, seconds=2, responses=1))
            raise play.PlayError("model host failed")
        if len(played) == 3:
            record_cost(PlayerSlot.SLOT_2, InferenceCost(incomplete=True))
            stop.set()
            return
        if len(played) == 4:
            record_cost(PlayerSlot.SLOT_2, InferenceCost(Decimal("0.03"), reported=True))
        record(tournament.GameResult(match_id=match_id, outcome="slot_1"))

    with pytest.raises(play.PlayError, match="model host failed"):
        await tournament.run_tournament(tmp_path, bracket, play_game, stop)
    paused = tournament.read_report(tmp_path)
    assert paused.status == "paused"
    assert paused.games[0].result.match_id == played[0][2]
    [completed] = paused.games[0].attempts
    assert completed.status == "completed" and completed.duration_seconds >= 0
    assert completed.failure_reason is None
    [failed] = paused.games[1].attempts
    assert failed.status == "failed" and failed.duration_seconds >= 0
    assert failed.failure_reason == "model host failed"
    assert failed.turn_metrics == {PlayerSlot.SLOT_1: TurnMetrics(turns=1, seconds=2, responses=1)}
    assert paused.inference_costs().total.display() == "$0.030000"
    await tournament.run_tournament(tmp_path, paused, play_game, stop)
    interrupted = paused.games[1].attempts[1]
    assert interrupted.status == "interrupted" and interrupted.duration_seconds >= 0
    assert interrupted.failure_reason == "Tournament stopped before recording an outcome"

    resumed = tournament.read_report(tmp_path)
    stop.clear()
    await tournament.run_tournament(tmp_path, resumed, play_game, stop)
    assert resumed.completed
    assert [attempt for _, attempt, _ in played[:4]] == [
        "attempt-1",
        "attempt-1",
        "attempt-2",
        "attempt-3",
    ]
    assert len({game_id for game_id, _, _ in played}) == 20
    assert sum(row.wins + row.draws + row.losses for row in resumed.ratings()) == 40
    report = json.loads((tmp_path / tournament.REPORT_NAME).read_text())
    game = resumed.games[1]
    assert game.attempts[:2] == [failed, interrupted]
    costs = resumed.inference_costs()
    assert costs.games[game.id].display() == "$0.050000 (partial)"
    assert costs.models[game.slot_2].display() == "$0.030000 (partial)"
    assert costs.total.display() == "$0.060000 (partial)"
    assert report["costs"]["total"] == {"usd": "0.06", "reported": True, "incomplete": True}
    assert set(report["podium"]) == {"first", "second", "third"}
    assert len(report["ratings"]) == 8
    assert (tmp_path / tournament.REPORT_NAME).stat().st_mode & 0o077 == 0
    assert "Tournament Elo" in capsys.readouterr().out
    number_played = len(played)
    await tournament.run_tournament(tmp_path, tournament.read_report(tmp_path), play_game, stop)
    assert len(played) == number_played


@pytest.mark.anyio
async def test_timeout_never_awards_a_game(tmp_path):
    bracket = event(game_timeout=0.01)

    async def stall(game, directory, ready, record, record_cost, observe, record_timing):
        record_cost(PlayerSlot.SLOT_1, InferenceCost(Decimal("0.03"), True, True))
        await asyncio.Event().wait()

    with pytest.raises(tournament.TournamentError, match="Game timed out"):
        await tournament.run_tournament(tmp_path, bracket, stall, asyncio.Event())
    paused = tournament.read_report(tmp_path)
    assert paused.status == "paused"
    [attempt] = paused.games[0].attempts
    assert attempt.status == "timed_out" and attempt.duration_seconds >= 0.01
    assert attempt.failure_reason == "Game timed out after 0.01 seconds"
    assert paused.inference_costs().total.display() == "$0.030000 (partial)"
    assert all(row.elo == 1500 for row in paused.ratings())


@pytest.mark.anyio
async def test_resume_marks_abandoned_attempt_without_estimating_its_duration(tmp_path):
    bracket = event()
    game = bracket.games[0]
    game.attempts.append(tournament.Attempt(directory="abandoned", started_at=datetime.now(UTC)))
    stop = asyncio.Event()

    async def stop_retry(game, directory, ready, record, record_cost, observe, record_timing):
        assert directory.name == "attempt-2"
        stop.set()

    await tournament.run_tournament(tmp_path, bracket, stop_retry, stop)
    paused = tournament.read_report(tmp_path)
    abandoned, retry = paused.games[0].attempts
    assert abandoned.status == "interrupted" and abandoned.duration_seconds is None
    assert abandoned.failure_reason == "Previous runner stopped before recording an outcome"
    assert retry.status == "interrupted" and retry.duration_seconds >= 0


def test_history_lists_only_existing_logs_and_replays(memory, tmp_path, capsys):
    directory = tmp_path / "tournament run"
    bracket = event()
    bracket.status = "paused"
    finished, next_game = bracket.games[:2]
    completed = directory / "completed"
    failed = directory / "failed"
    (completed / "slot_1").mkdir(parents=True)
    (completed / "slot_2").mkdir()
    (failed / "storage" / "checkpoints").mkdir(parents=True)
    (failed / "match.json").write_text("{}")
    (completed / "slot_1" / "turn-1.jsonl").touch()
    (completed / "slot_1.token").write_text("test only")
    saved_run(memory, completed)
    match_id = UUID(json.loads((completed / "match.json").read_text())["match_id"])
    finished.attempts.append(
        tournament.Attempt(
            directory="completed",
            match_id=match_id,
            status="completed",
            duration_seconds=12.4,
        )
    )
    finished.result = tournament.GameResult(match_id=match_id, outcome="draw", final_day=5)
    next_game.attempts.append(
        tournament.Attempt(
            directory="failed",
            status="failed",
            failure_reason="model host failed",
        )
    )
    tournament.write_report(directory, bracket)
    before = (directory / tournament.REPORT_NAME).read_bytes()

    tournament.main(["status", "--history", str(directory)])

    output = capsys.readouterr().out
    assert f"Next on resume · {next_game.id}" in output
    assert "completed · 12.4s · draw · final day 5" in output
    assert "failed · duration unavailable · model host failed" in output
    assert f"Command journal · {completed}/storage/commands.jsonl" in output
    assert f"slot_1 turn logs · {completed}/slot_1" in output
    assert "slot_2 turn logs" not in output and "slot_1.token" not in output
    assert output.count("Replay ·") == 1
    assert f"aw2-lab replay '{completed}'" in output
    assert (directory / tournament.REPORT_NAME).read_bytes() == before


@pytest.mark.anyio
async def test_heartbeat_keeps_updating_without_committed_actions(tmp_path, monkeypatch):
    monkeypatch.setattr(tournament, "HEARTBEAT_INTERVAL", 0.01)
    bracket = event()
    stop = asyncio.Event()
    ready_to_stall = asyncio.Event()

    async def play_game(game, directory, ready, record, record_cost, observe, record_timing):
        match_id = uuid4()
        ready(match_id)
        observe(
            MatchUpdatedEvent.model_construct(
                payload=SimpleNamespace(
                    observation=SimpleNamespace(
                        game_state=SimpleNamespace(
                            battle=SimpleNamespace(
                                value=SimpleNamespace(day=3, active_player_slot=2)
                            )
                        )
                    )
                )
            )
        )
        command = CommandResult(
            command_id=uuid4(),
            request_id=uuid4(),
            match_id=match_id,
            status=CommandStatus.COMPLETED,
            accepted_revision=5,
            resulting_revision=6,
        )
        observe(CommandUpdatedEvent(match_id=match_id, event_id="1", payload=command))
        last_action = game.attempts[-1].last_action_at
        assert last_action is not None
        rolled_back = command.model_copy(update={"status": CommandStatus.ROLLED_BACK})
        observe(CommandUpdatedEvent(match_id=match_id, event_id="2", payload=rolled_back))
        # A transient computer-seat power announcement changes no progress.
        observe(
            PowerUpdatedEvent(
                match_id=match_id,
                event_id="3",
                payload=PowerActivation(
                    match_id=match_id,
                    revision=6,
                    slot=PlayerSlot.SLOT_2,
                    co_id=1,
                    power="co_power",
                ),
            )
        )
        assert game.attempts[-1].last_action_at == last_action
        ready_to_stall.set()
        await stop.wait()

    async def wait_for_snapshot(after):
        async with asyncio.timeout(2):
            while True:
                snapshot = tournament.read_report(tmp_path)
                if snapshot.heartbeat_at > after:
                    return snapshot
                await asyncio.sleep(0.01)

    runner = asyncio.create_task(tournament.run_tournament(tmp_path, bracket, play_game, stop))
    try:
        await asyncio.wait_for(ready_to_stall.wait(), 2)
        first = await wait_for_snapshot(bracket.heartbeat_at)
        later = await wait_for_snapshot(first.heartbeat_at)
        [attempt] = later.games[0].attempts
        assert (attempt.day, attempt.active_slot) == (3, 2)
        assert attempt.last_action_at == first.games[0].attempts[0].last_action_at
        assert attempt.last_action_at is not None
    finally:
        stop.set()
        await runner
    paused = tournament.read_report(tmp_path)
    assert paused.status == "paused"
    assert paused.games[0].attempts[0].status == "interrupted"


def test_watch_refreshes_live_details_and_stops_when_paused(tmp_path, monkeypatch, capsys):
    bracket = event(ai_turn_timeout=5)
    game = bracket.games[0]
    game.map = "bean_island"
    now = datetime.now(UTC)
    bracket.heartbeat_at = now
    game.attempts.append(
        tournament.Attempt(
            directory="current",
            started_at=now - timedelta(seconds=10),
            day=2,
            active_slot=1,
            last_action_at=now - timedelta(seconds=7),
        )
    )
    tournament.write_report(tmp_path, bracket)
    report_path = tmp_path / tournament.REPORT_NAME
    before = report_path.read_bytes()
    sleeps = 0

    def advance(_interval):
        nonlocal sleeps
        sleeps += 1
        if sleeps == 1:
            assert report_path.read_bytes() == before
            bracket.heartbeat_at = now - timedelta(seconds=20)
            game.attempts[0].last_action_at = datetime.now(UTC)
        else:
            bracket.status = "paused"
        tournament.write_report(tmp_path, bracket)

    monkeypatch.setattr(tournament, "sleep", advance)
    tournament.main(["status", "--watch", str(tmp_path)])
    output = capsys.readouterr().out
    assert sleeps == 2 and output.count("Tournament running") == 2
    assert f"{game.id} · bean_island · {game.slot_1} vs. {game.slot_2}" in output
    assert f"Day 2 · slot 1 {game.slot_1} to play" in output
    assert "Game elapsed · 0:00:" in output
    assert "Last committed action · 0:00:" in output
    assert output.count("no committed action within the AI turn timeout") == 1
    assert output.count("stale (runner may have stopped)") == 1
    assert "Tournament paused" in output


def test_status_is_read_only_and_runner_lock_is_exclusive(tmp_path, capsys):
    bracket = event()
    game = bracket.games[0]
    game.attempts.append(tournament.Attempt(directory="old", status="interrupted"))
    game.attempts.append(
        tournament.Attempt(
            directory="running",
            costs={PlayerSlot.SLOT_1: InferenceCost(Decimal("0.01"), reported=True)},
        )
    )
    tournament.write_report(tmp_path, bracket)
    report_path = tmp_path / tournament.REPORT_NAME
    report = json.loads(report_path.read_text())
    report["play_settings"].pop("thinking")
    report.pop("heartbeat_at")
    report["games"][0]["attempts"][0].pop("costs")
    for attempt in report["games"][0]["attempts"]:
        for field in (
            "started_at",
            "ready_at",
            "day",
            "active_slot",
            "last_action_at",
            "duration_seconds",
            "failure_reason",
        ):
            attempt.pop(field)
    report_path.write_text(json.dumps(report))
    before_status = report_path.read_bytes()
    with tournament.lock_run(tmp_path):
        with (
            pytest.raises(tournament.TournamentError, match="Another runner"),
            tournament.lock_run(tmp_path),
        ):
            pytest.fail("the second runner acquired the lock")
        tournament.main(["status", str(tmp_path)])
    output = capsys.readouterr().out
    assert "0/14 games" in output
    assert "AI thinking level · Unavailable" in output
    assert "Runner heartbeat · unavailable" in output
    assert "Tournament inference cost (estimated USD) · $0.010000 (partial)" in output
    assert f"Model {game.slot_2} · unavailable" in output
    assert f"Game {game.id} · $0.010000 (partial)" in output
    assert report_path.read_bytes() == before_status


def test_cli_run_and_resume_reuse_saved_match_and_ai_settings(tmp_path, monkeypatch, capsys):
    config_path = tmp_path / "config.toml"
    config_path.write_text(f"size = 4\nmodels = {json.dumps(MODELS[:4])}\nday_limit = 9\n")
    run_directory = tmp_path / "tournament"
    calls = []

    async def scripted_match(
        args, *, config, stop, on_ready, on_result, on_ai_cost, on_ai_timing, on_match_event
    ):
        calls.append((args.run_dir.name, args.model_1, args.model_2))
        assert args.thinking == "low" and args.ai_mcp_profile == "compact"
        assert args.no_browser and config.rules.day_limit == 9
        match_id = uuid4()
        on_ready(match_id)
        on_ai_cost(PlayerSlot.SLOT_1, InferenceCost(Decimal("0.02"), True, True))
        on_ai_timing(PlayerSlot.SLOT_1, TurnMetrics(turns=1, seconds=4, model=3))
        assert (
            tournament.read_report(run_directory)
            .inference_costs()
            .games[args.run_dir.parent.name]
            .display()
            == "$0.020000 (partial)"
        )
        on_result(
            SimpleNamespace(
                settled=True,
                summary=SimpleNamespace(lifecycle=MatchLifecycle.FINISHED, match_id=match_id),
                observation=SimpleNamespace(
                    game_state=SimpleNamespace(
                        versus_result=tuple(
                            VersusPlayerResult(slot, VersusOutcome.DRAW)
                            for slot in (PlayerSlot.SLOT_1, PlayerSlot.SLOT_2)
                        ),
                        versus_final_day=9,
                    )
                ),
            )
        )
        on_ai_cost(PlayerSlot.SLOT_1, InferenceCost(Decimal("0.03"), reported=True))
        if len(calls) == 1:
            stop.set()

    monkeypatch.setattr(tournament, "preflight", lambda args: None)
    monkeypatch.setattr(play, "run", scripted_match)
    with pytest.raises(SystemExit) as paused:
        tournament.main(
            [
                "run",
                str(config_path),
                "--run-dir",
                str(run_directory),
                "--thinking",
                "low",
                "--ai-mcp-profile",
                "compact",
            ]
        )
    assert paused.value.code == 130
    config_path.unlink()
    capsys.readouterr()
    tournament.main(["resume", str(run_directory)])
    bracket = tournament.read_report(run_directory)
    assert bracket.completed
    assert bracket.inference_costs().total.display() == "$0.420000"
    assert calls == [("attempt-1", game.slot_1, game.slot_2) for game in bracket.games]
    assert f"Next on resume · {bracket.games[1].id}" in capsys.readouterr().out


@pytest.mark.skipif(
    os.environ.get("AW2_RUN_TOURNAMENT_TESTS") != "1" or not os.environ.get("AW2_ROM_PATH"),
    reason="set AW2_RUN_TOURNAMENT_TESTS=1 and AW2_ROM_PATH for real mGBA games",
)
@pytest.mark.parametrize("draw", [False, True])
@pytest.mark.anyio
async def test_live_runner_collects_result_and_issues_read_only_view(tmp_path, monkeypatch, draw):
    run_directory = tmp_path / "match"
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "index.html").write_text('<meta name="aw2-local-launch" content="1">')
    (assets / "tournament.html").touch()
    config = event().config.model_copy(update={"day_limit": 5}).match_configuration()
    options = play.parser().parse_args(
        [
            "ai-vs-ai",
            "--run-dir",
            str(run_directory),
            "--client-dist",
            str(assets),
            "--pi-bin",
            "true",
            "--model",
            MODELS[0],
            "--thinking",
            "high",
            "--no-browser",
        ]
    )
    results = []
    match_events = []
    watch_verified = asyncio.Event()
    bracket = event()
    game = bracket.games[0]
    attempt = tournament.Attempt(directory="match")
    game.attempts.append(attempt)
    dashboard_token = "test-dashboard-token" * 2
    dashboard = create_tournament_app(tmp_path, dashboard_token, assets=assets)

    def record_ready(match_id):
        attempt.match_id = match_id
        tournament.write_report(tmp_path, bracket)

    async def scripted_slot(*, slot, token, match_id, base_url, **_):
        if slot is PlayerSlot.SLOT_1:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=dashboard), base_url="http://127.0.0.1"
            ) as client:
                link = await client.post(
                    f"/tournament/games/{game.id}/watch",
                    headers={"Authorization": f"Bearer {dashboard_token}"},
                )
                assert link.status_code == 200, link.text
                ticket = link.json()["url"].split("#launch=")[1]
            async with httpx.AsyncClient(base_url=base_url, trust_env=False) as viewer:
                claim = await viewer.post("/local-launch/claim", json={"ticket": ticket})
                assert claim.status_code == 200 and claim.json()["match_id"] == str(match_id)
                viewer.headers["Authorization"] = f"Bearer {claim.json()['token']}"
                identity = await viewer.get(f"/v1/matches/{match_id}/identity")
                assert identity.headers["x-aw2-ai-settings"] == "1"
                endpoint = f"/local-launch/matches/{match_id}/ai-settings"
                assert (await viewer.get(endpoint)).json() == {
                    "players": [
                        {"slot": player.value, "model": MODELS[0], "thinking": "high"}
                        for player in (PlayerSlot.SLOT_1, PlayerSlot.SLOT_2)
                    ]
                }
                assert (
                    await viewer.get(endpoint, headers={"Authorization": ""})
                ).status_code == 401
                assert (await viewer.get(f"/v1/matches/{match_id}/state")).status_code == 200
                assert (await viewer.post(f"/v1/matches/{match_id}/commands")).status_code == 403
            watch_verified.set()
        else:
            await watch_verified.wait()
        async with AsyncAW2Client(base_url, credential=token) as player:
            while True:
                state = await player.wait_for_turn(match_id, slot)
                if state.summary.lifecycle is MatchLifecycle.FINISHED:
                    return
                action = EndTurnAction() if draw else SurrenderAction()
                receipt = await player.submit(match_id, state.summary.revision, action)
                result = await player.wait_for_command(match_id, receipt.command_id, timeout=120)
                assert result.status is CommandStatus.COMPLETED, result

    monkeypatch.setattr(play, "ai_player", scripted_slot)
    async with asyncio.timeout(240):
        await play.run(
            options,
            config=config,
            stop=asyncio.Event(),
            on_ready=record_ready,
            on_result=lambda state: results.append(tournament.GameResult.from_match(state)),
            on_match_event=match_events.append,
        )
    assert watch_verified.is_set()
    assert len(results) == 1 and results[0].outcome == ("draw" if draw else "slot_2")
    assert isinstance(match_events[0], SnapshotEvent)
    assert match_events[0].payload.observation.game_state.battle.value.day == 1
    if draw:
        assert results[0].final_day == 5
        assert any(
            isinstance(event, CommandUpdatedEvent)
            and event.payload.status is CommandStatus.COMPLETED
            for event in match_events
        )
    metadata = json.loads((run_directory / "match.json").read_text())
    assert metadata["match_id"] == str(results[0].match_id)
    assert tournament.has_replay(run_directory, results[0].match_id)
    async with httpx.AsyncClient(timeout=1, trust_env=False) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get(metadata["base_url"] + "/health")


@pytest.mark.skipif(
    os.environ.get("AW2_RUN_TOURNAMENT_TESTS") != "1" or not os.environ.get("AW2_ROM_PATH"),
    reason="set AW2_RUN_TOURNAMENT_TESTS=1 and AW2_ROM_PATH for real mGBA games",
)
@pytest.mark.anyio
async def test_live_tournament_plays_a_computer_entrant_game(tmp_path, monkeypatch):
    """A scripted model host plays one seat while the computer entrant plays inside mGBA."""
    bracket = tournament.Tournament.create(
        tournament.TournamentConfig(size=4, models=COMPUTER_ROSTER, seed=42, map="bean_island"),
        tournament.PlaySettings(),
    )
    game = next(candidate for candidate in bracket.games if tournament.computer_seats(candidate))
    (computer_slot,) = tournament.computer_seats(game)
    model_slot = PlayerSlot.SLOT_2 if computer_slot is PlayerSlot.SLOT_1 else PlayerSlot.SLOT_1
    run_directory = tmp_path / "match"
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "index.html").write_text('<meta name="aw2-local-launch" content="1">')
    arguments = [
        "ai-vs-ai",
        "--run-dir",
        str(run_directory),
        "--client-dist",
        str(assets),
        "--pi-bin",
        "true",
        "--thinking",
        "medium",
        "--startup-timeout",
        "300",
        "--no-browser",
    ]
    profile = os.environ.get("AW2_SAVE_PROFILE_PATH")
    if profile:
        arguments += ["--save-profile", profile]
    options = play.parser().parse_args(arguments)
    options.open_browser = False
    attempt = tournament.Attempt(
        directory="games",
        costs={},
        started_at=datetime.now(UTC),
        turn_metrics={},
    )
    game.attempts.append(attempt)
    hosts: list[PlayerSlot] = []
    first_state = None

    async def scripted_host(*, slot, token, match_id, base_url, **_):
        hosts.append(slot)
        nonlocal first_state
        async with AsyncAW2Client(base_url, credential=SecretStr(token)) as client:
            played = 0
            while played < 3:
                state = await client.wait_for_turn(match_id, slot, timeout=300)
                if state.summary.lifecycle is not MatchLifecycle.PLAYABLE:
                    return
                battle = state.observation.game_state.battle.value
                assert battle is not None and battle.active_player_slot == int(slot.value[-1])
                if first_state is None:
                    first_state = state
                # End two turns, then surrender so the game finishes with the
                # computer seat as the verified winner.
                action = SurrenderAction() if played == 2 else EndTurnAction()
                receipt = await client.submit(match_id, state.summary.revision, action)
                result = await client.wait_for_command(match_id, receipt.command_id, timeout=120)
                assert result.status is CommandStatus.COMPLETED, result
                played += 1

    monkeypatch.setattr(play, "ai_player", scripted_host)
    monkeypatch.setattr(play.shutil, "which", lambda executable: "/nix/store/pi")

    async def run_one(directory, run, play_game, stop):
        def ready(match_id):
            attempt.match_id = match_id
            tournament.write_report(directory, run)

        def record(result):
            attempt.status = "completed"
            game.result = result

        await play_game(
            game,
            directory / attempt.directory,
            ready,
            record,
            lambda *_: None,
            attempt.observe,
            lambda *_: None,
        )
        # Persist the recorded result so the saved report carries the outcome.
        tournament.write_report(directory, run)

    monkeypatch.setattr(tournament, "run_tournament", run_one)
    async with asyncio.timeout(900):
        await tournament.execute(options, tmp_path, bracket)
    # Only the model seat got a host; the computer seat was never hosted. The
    # launcher records the attempt inside its own run directory, not --run-dir.
    assert hosts == [model_slot]
    assert not (tmp_path / "games" / f"{computer_slot.value}.token").exists()
    assert (tmp_path / "games" / f"{model_slot.value}.token").is_file()
    assert (tmp_path / "games" / "match.json").is_file()
    controls = {player.slot: player.control for player in first_state.summary.configuration.players}
    assert controls == {
        PlayerSlot.SLOT_1.value: "computer" if computer_slot is PlayerSlot.SLOT_1 else "external",
        PlayerSlot.SLOT_2.value: "computer" if computer_slot is PlayerSlot.SLOT_2 else "external",
    }
    battle = first_state.observation.game_state.battle.value
    assert {player.slot: player.control_type for player in battle.players} == {
        int(computer_slot.value[-1]): 2,
        int(model_slot.value[-1]): 1,
    }
    # The computer seat's win was recorded from the authoritative AW2 result.
    assert game.result is not None and game.result.outcome == computer_slot.value
    assert game.winner == tournament.COMPUTER_MODEL
    saved = tournament.read_report(tmp_path)
    assert saved.games[saved.games.index(game)].result == game.result
