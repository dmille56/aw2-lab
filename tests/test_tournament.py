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
from pydantic import ValidationError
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
    SurrenderAction,
)
from aw2_lab.match_events import CommandUpdatedEvent, MatchUpdatedEvent, SnapshotEvent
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
async def test_execute_resolves_unset_thinking_for_a_sandboxed_local_report(tmp_path, monkeypatch):
    # A saved sandboxed report can carry an unset level; execute must resolve
    # it like the roster preflight instead of passing medium and failing games,
    # and the report must record the effective level instead of staying null.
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
    assert launch.await_args.args[0].thinking == "off"
    assert bracket.play_settings.thinking == "off"


def _resume_unset_thinking_bracket(monkeypatch, tmp_path, local_wins):
    """A sandboxed size-8 report with an unset thinking level whose local
    entrant has settled its group: it wins or loses all group games and the
    rest draw, leaving one group open. Resume plays the next unscored game."""
    local = "local/model-a"
    models = (local,) + tuple(f"provider/model-{index}" for index in range(1, 8))
    bracket = tournament.Tournament.create(
        tournament.TournamentConfig(size=8, models=models, seed=42),
        tournament.PlaySettings(sandbox_pi=True, thinking="off"),
    )
    bracket = bracket.model_copy(
        update={"play_settings": bracket.play_settings.model_copy(update={"thinking": None})}
    )
    group = next(name for name, members in bracket.groups.items() if local in members)
    for game in bracket.games:
        if game.pairing != group:
            continue
        if game.slot_1 == local:
            outcome = "slot_1" if local_wins else "slot_2"
        elif game.slot_2 == local:
            outcome = "slot_2" if local_wins else "slot_1"
        else:
            outcome = "draw"
        game.result = tournament.GameResult(match_id=uuid4(), outcome=outcome)
    game = next(candidate for candidate in bracket.games if candidate.result is None)
    launch = AsyncMock()

    async def run_one(directory, tournament, play_game, stop):
        await play_game(game, directory / "trial", None, None, None, None, None)

    monkeypatch.setattr(tournament, "run_tournament", run_one)
    monkeypatch.setattr(play, "run", launch)
    monkeypatch.setattr(play, "stop_on_signals", lambda _stop: nullcontext())
    return bracket, launch


@pytest.mark.anyio
async def test_execute_keeps_the_hosted_default_once_a_local_entrant_is_eliminated(
    tmp_path, monkeypatch
):
    # The local entrant lost its settled group and cannot reach the playoffs;
    # the remaining seats are hosted-only, so the unset level keeps medium.
    bracket, launch = _resume_unset_thinking_bracket(monkeypatch, tmp_path, local_wins=False)
    await tournament.execute(SimpleNamespace(open_browser=False), tmp_path, bracket)
    assert launch.await_args.args[0].thinking == "medium"
    assert bracket.play_settings.thinking == "medium"


@pytest.mark.anyio
async def test_execute_resolves_off_when_a_settled_group_qualifier_is_local(tmp_path, monkeypatch):
    # The local entrant won its settled group; playoff games are only
    # scheduled once every game settles, so the unset level must account for
    # the qualifier instead of failing the soon-to-be-scheduled local game.
    bracket, launch = _resume_unset_thinking_bracket(monkeypatch, tmp_path, local_wins=True)
    await tournament.execute(SimpleNamespace(open_browser=False), tmp_path, bracket)
    assert launch.await_args.args[0].thinking == "off"
    assert bracket.play_settings.thinking == "off"


@pytest.mark.anyio
async def test_execute_keeps_the_hosted_default_after_a_local_quarterfinal_loss(
    tmp_path, monkeypatch
):
    # The local entrant qualified from a settled group but lost its
    # quarterfinal series; quarterfinal losers have no further games, so the
    # unset level must not keep them as an unresolved entrant.
    local = "local/model-a"
    models = (local,) + tuple(f"provider/model-{index}" for index in range(1, 16))
    bracket = tournament.Tournament.create(
        tournament.TournamentConfig(size=16, models=models, seed=42),
        tournament.PlaySettings(sandbox_pi=True, thinking="off"),
    )
    bracket = bracket.model_copy(
        update={"play_settings": bracket.play_settings.model_copy(update={"thinking": None})}
    )
    # Settle every group with the local entrant on top of its group.
    group = next(name for name, members in bracket.groups.items() if local in members)
    for game in bracket.games:
        if game.pairing != group:
            continue
        if game.slot_1 == local:
            outcome = "slot_1"
        elif game.slot_2 == local:
            outcome = "slot_2"
        else:
            outcome = "draw"
        game.result = tournament.GameResult(match_id=uuid4(), outcome=outcome)
    for game in bracket.games:
        if game.result is None:
            game.result = tournament.GameResult(match_id=uuid4(), outcome="draw")
    bracket.advance()
    # The local entrant loses its quarterfinal series.
    quarterfinal = next(
        game.pairing
        for game in bracket.games
        if game.result is None and local in (game.slot_1, game.slot_2)
    )
    for game in bracket.games:
        if game.pairing != quarterfinal:
            continue
        if game.slot_1 == local:
            outcome = "slot_2"
        else:
            outcome = "slot_1"
        game.result = tournament.GameResult(match_id=uuid4(), outcome=outcome)
    game = next(candidate for candidate in bracket.games if candidate.result is None)
    launch = AsyncMock()

    async def run_one(directory, tournament, play_game, stop):
        await play_game(game, directory / "trial", None, None, None, None, None)

    monkeypatch.setattr(tournament, "run_tournament", run_one)
    monkeypatch.setattr(play, "run", launch)
    monkeypatch.setattr(play, "stop_on_signals", lambda _stop: nullcontext())
    await tournament.execute(SimpleNamespace(open_browser=False), tmp_path, bracket)
    assert launch.await_args.args[0].thinking == "medium"
    assert bracket.play_settings.thinking == "medium"


@pytest.mark.anyio
async def test_execute_excludes_an_eliminated_local_from_an_unsettled_group(tmp_path, monkeypatch):
    # The local entrant lost every group match while another matchup in its
    # group is still pending. It cannot overtake the top two, so it must stay
    # out of the resume roster even though the group has not settled; the
    # hosted-only seats keep the medium default instead of downgrading to off.
    local = "local/model-a"
    models = (local,) + tuple(f"provider/model-{index}" for index in range(1, 8))
    bracket = tournament.Tournament.create(
        tournament.TournamentConfig(size=8, models=models, seed=42),
        tournament.PlaySettings(sandbox_pi=True, thinking="off"),
    )
    bracket = bracket.model_copy(
        update={"play_settings": bracket.play_settings.model_copy(update={"thinking": None})}
    )
    group = next(name for name, members in bracket.groups.items() if local in members)
    rivals = [model for model in bracket.groups[group] if model != local]
    open_pair = frozenset(rivals[:2])
    for game in bracket.games:
        if game.pairing != group:
            continue
        if {game.slot_1, game.slot_2} == open_pair:
            continue  # leave one hosted matchup pending so the group stays open
        if local in (game.slot_1, game.slot_2):
            outcome = "slot_2" if game.slot_1 == local else "slot_1"  # the local loses
        else:
            outcome = "draw"
        game.result = tournament.GameResult(match_id=uuid4(), outcome=outcome)
    standings = bracket.group_standings()[group]
    local_row = next(row for row in standings if row.model == local)
    assert all(row.points > local_row.points for row in standings if row.model != local)
    game = next(candidate for candidate in bracket.games if candidate.result is None)
    launch = AsyncMock()

    async def run_one(directory, tournament, play_game, stop):
        await play_game(game, directory / "trial", None, None, None, None, None)

    monkeypatch.setattr(tournament, "run_tournament", run_one)
    monkeypatch.setattr(play, "run", launch)
    monkeypatch.setattr(play, "stop_on_signals", lambda _stop: nullcontext())
    await tournament.execute(SimpleNamespace(open_browser=False), tmp_path, bracket)
    assert launch.await_args.args[0].thinking == "medium"
    assert bracket.play_settings.thinking == "medium"


@pytest.mark.anyio
async def test_execute_keeps_an_unset_level_when_earlier_attempts_exist(tmp_path, monkeypatch):
    # A saved report with earlier attempts has an unknown level for those
    # games. Resuming still resolves a level for the games about to run, but
    # the tournament-wide value must stay unset rather than be overwritten
    # with the level chosen for the remaining entrants.
    bracket = tournament.Tournament.create(
        tournament.TournamentConfig(size=4, models=SANDBOXED_LOCAL_MODELS, seed=42),
        tournament.PlaySettings(sandbox_pi=True, thinking="off"),
    )
    bracket = bracket.model_copy(
        update={"play_settings": bracket.play_settings.model_copy(update={"thinking": None})}
    )
    bracket.games[0].attempts.append(tournament.Attempt(directory="earlier"))
    game = next(candidate for candidate in bracket.games if candidate.result is None)
    launch = AsyncMock()

    async def run_one(directory, tournament, play_game, stop):
        await play_game(game, directory / "trial", None, None, None, None, None)

    monkeypatch.setattr(tournament, "run_tournament", run_one)
    monkeypatch.setattr(play, "run", launch)
    monkeypatch.setattr(play, "stop_on_signals", lambda _stop: nullcontext())
    await tournament.execute(SimpleNamespace(open_browser=False), tmp_path, bracket)
    assert launch.await_args.args[0].thinking == "off"
    assert bracket.play_settings.thinking is None


def test_run_defaults_sandboxed_local_thinking_off_with_a_warning(
    tmp_path, monkeypatch, capsys, caplog
):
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
    # The implicit thinking default no longer rejects the roster; the run stops
    # at the operator local-server check, and the downgrade was announced.
    assert "AW2_PI_LOCAL_BASE_URL" in capsys.readouterr().err
    assert "thinking defaults to off" in caplog.text
    assert not run_dir.exists()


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


def tiebreak_group(dominant, mid1, mid2, tied):
    """Games for the reviewer's group: the dominant seed wins everything, the
    tied entrant draws its two matches against the middle seeds, and the middle
    seeds still have a game between them. The tied entrant sits on the same
    points as the middle seeds but can only be seated by the seed tiebreak."""

    def game(first, second, outcome=None):
        item = tournament.Game(id=f"{first}>{second}", pairing="A", slot_1=first, slot_2=second)
        if outcome is not None:
            score(item, outcome)
        return item

    return [
        game(dominant, mid1, "slot_1"),
        game(dominant, mid2, "slot_1"),
        game(dominant, tied, "slot_1"),
        game(tied, mid1, "draw"),
        game(tied, mid2, "draw"),
        game(mid1, mid2),  # pending: the only undecided matchup
    ]


def test_can_still_qualify_drops_a_tied_entrant_that_loses_the_seed_tiebreak():
    # A decisive result for the middle seeds lifts one above the tied entrant;
    # a draw leaves it tied, where the seed tiebreak (it is seeded last) puts it
    # out of the top two. No remaining outcome seats it, so it must be dropped
    # from the resume roster even though its group is still open.
    dominant, mid1, mid2, tied = MODELS[:4]
    games = tiebreak_group(dominant, mid1, mid2, tied)
    candidates = tournament._can_still_qualify((dominant, mid1, mid2, tied), games, 2)
    assert candidates == {dominant, mid1, mid2}


def test_can_still_qualify_keeps_a_tied_entrant_that_wins_the_seed_tiebreak():
    # The same group with the tied entrant seeded first: the pending draw can
    # seat it in the top two, so it must stay in the resume roster rather than
    # be dropped by a points-only check.
    tied, dominant, mid1, mid2 = MODELS[:4]
    games = tiebreak_group(dominant, mid1, mid2, tied)
    candidates = tournament._can_still_qualify((tied, dominant, mid1, mid2), games, 2)
    assert candidates == {tied, dominant, mid1, mid2}


def test_unresolved_entrants_drops_a_tied_entrant_that_loses_the_seed_tiebreak():
    # End-to-end version in a two-group bracket (top two advance): the last
    # seed of one group can never be seated once its own games are scored, so
    # it stays out of the resume roster while the group is still open.
    bracket = event(size=8)
    group, members = next(iter(bracket.groups.items()))
    dominant, mid1, mid2, tied = members
    for game in bracket.games:
        if game.pairing != group:
            continue
        pair = {game.slot_1, game.slot_2}
        if pair == {mid1, mid2}:
            continue  # leave the middle matchup pending so the group stays open
        if dominant in pair:
            score(game, "slot_1" if game.slot_1 == dominant else "slot_2")
        else:
            score(game, "draw")  # the tied entrant drew its other two matches
    entrants = tournament.unresolved_entrants(bracket)
    assert tied not in entrants
    assert dominant in entrants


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
