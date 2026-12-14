"""Schedule local AW2 tournaments and record verified game results."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import itertools
import json
import os
import random
import secrets
import shlex
import shutil
import sys
import tempfile
import tomllib
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic, sleep
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from aw2_lab import play
from aw2_lab.ai_turn_log import InferenceCost, TurnMetrics
from aw2_lab.api_contract import VERIFIED_CONFIGURATION, MatchConfiguration, StateResponse
from aw2_lab.api_validation import validate_configuration
from aw2_lab.authorization import AuthorizationError
from aw2_lab.checkpoint import CheckpointError
from aw2_lab.checkpoint_store import CheckpointStore
from aw2_lab.map_catalog import MAPS_BY_ID, MapId
from aw2_lab.match_contract import CoId, CommandStatus, MatchLifecycle, PlayerSlot
from aw2_lab.match_events import CommandUpdatedEvent, MatchEvent
from aw2_lab.pi_sandbox import (
    resolve_local_thinking,
    sandbox_model,
    validate_local_server_config,
)
from aw2_lab.play_resume import DEFAULT_THINKING, Thinking
from aw2_lab.sdk import SDKError
from aw2_lab.state_model import VersusOutcome
from aw2_lab.storage import resolve_storage_root
from aw2_lab.turn_brief import BriefFormat

Size = Literal[4, 8, 16]
Stage = Literal["groups", "quarterfinal", "semifinal", "medals"]
Outcome = Literal["slot_1", "slot_2", "draw"]
RunStatus = Literal["running", "paused", "completed"]
AttemptStatus = Literal["running", "completed", "interrupted", "failed", "timed_out"]
GAME_COUNTS: dict[Size, int] = {4: 14, 8: 20, 16: 40}
# Each round uses every model once. Each model plays first once or twice.
GROUP_PAIRINGS = ((0, 1), (2, 3), (0, 2), (1, 3), (3, 0), (1, 2))
INITIAL_ELO = 1500
ELO_K = 32
REPORT_NAME = "tournament.json"
HEARTBEAT_INTERVAL = 5.0
HEARTBEAT_STALE_AFTER = 15.0
WATCH_INTERVAL = 2.0


class TournamentError(play.PlayError):
    """An actionable tournament configuration or execution failure."""


class TournamentModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class TournamentConfig(TournamentModel):
    size: Size
    models: tuple[
        Annotated[
            str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*/[^/\s\p{Cc}]+(?:/[^/\s\p{Cc}]+)*$")
        ],
        ...,
    ]
    seed: Annotated[int, Field(strict=True, ge=0, lt=2**63)] = Field(
        default_factory=lambda: secrets.randbits(63)
    )
    map: MapId = "sabre_range"
    maps: tuple[MapId, ...] = ()
    co: CoId = "andy"
    day_limit: Annotated[int, Field(strict=True, ge=5, le=99)] = 30

    @model_validator(mode="after")
    def validate_roster(self) -> TournamentConfig:
        if len(self.models) != self.size or len(set(self.models)) != self.size:
            raise ValueError("Provide exactly size distinct Pi provider/model identifiers")
        if self.maps and (len(self.maps) < 2 or len(set(self.maps)) != len(self.maps)):
            raise ValueError("Provide at least two distinct maps for a multi-map tournament")
        if any(MAPS_BY_ID[map_id].player_count != 2 for map_id in self.maps or (self.map,)):
            raise ValueError("Tournament maps must support exactly two players")
        return self

    def match_configuration(self) -> MatchConfiguration:
        data = VERIFIED_CONFIGURATION.model_dump(mode="json")
        data["map_id"] = self.maps[0] if self.maps else self.map
        for player in data["players"]:
            player["co_id"] = self.co
        data["rules"]["day_limit"] = self.day_limit
        return validate_configuration(MatchConfiguration.model_validate(data))


class PlaySettings(TournamentModel):
    thinking: Thinking | None = None
    ai_mcp_profile: BriefFormat = "compact"
    sandbox_pi: bool = False
    ai_turn_timeout: Annotated[float, Field(gt=0, lt=86400)] = 600
    ai_turn_attempts: Annotated[int, Field(ge=1)] = 3
    game_timeout: Annotated[float, Field(gt=0, lt=86400)] = 14400


class GameResult(TournamentModel):
    match_id: UUID
    outcome: Outcome
    final_day: int | None = None

    @classmethod
    def from_match(cls, state: StateResponse) -> GameResult:
        if (
            state.settled
            and state.summary.lifecycle is MatchLifecycle.FINISHED
            and state.observation
        ):
            game_state = state.observation.game_state
            results = game_state.versus_result or ()
            slots = {result.slot: result.outcome for result in results}
            if len(results) == 2 and slots.keys() == {PlayerSlot.SLOT_1, PlayerSlot.SLOT_2}:
                outcomes = slots[PlayerSlot.SLOT_1], slots[PlayerSlot.SLOT_2]
                verified: dict[tuple[VersusOutcome, VersusOutcome], Outcome] = {
                    (VersusOutcome.WIN, VersusOutcome.LOSS): "slot_1",
                    (VersusOutcome.LOSS, VersusOutcome.WIN): "slot_2",
                    (VersusOutcome.DRAW, VersusOutcome.DRAW): "draw",
                }
                result = verified.get(outcomes)
                if result is not None:
                    return cls(
                        match_id=state.summary.match_id,
                        outcome=result,
                        final_day=game_state.versus_final_day,
                    )
        raise TournamentError("AW2 finished without a verified two-player win or draw")


class Attempt(TournamentModel):
    directory: str
    status: AttemptStatus = "running"
    match_id: UUID | None = None
    costs: dict[PlayerSlot, InferenceCost] | None = None
    started_at: AwareDatetime | None = None
    ready_at: AwareDatetime | None = None
    day: int | None = None
    active_slot: int | None = Field(default=None, ge=1, le=2)
    last_action_at: AwareDatetime | None = None
    duration_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    failure_reason: str | None = None
    turn_metrics: dict[PlayerSlot, TurnMetrics] | None = None

    def observe(self, event: MatchEvent) -> None:
        if isinstance(event, CommandUpdatedEvent):
            command = event.payload
            if (
                command.status is CommandStatus.COMPLETED
                and command.resulting_revision is not None
                and command.resulting_revision > command.accepted_revision
            ):
                self.last_action_at = datetime.now(UTC)
            return
        observation = event.payload.observation
        battle = observation.game_state.battle.value if observation else None
        if battle is not None:
            self.day = battle.day
            self.active_slot = (
                battle.active_player_slot if battle.active_player_slot in (1, 2) else None
            )


class Game(TournamentModel):
    id: str
    pairing: str
    slot_1: str
    slot_2: str
    map: MapId | None = None
    attempts: list[Attempt] = Field(default_factory=list)
    result: GameResult | None = None

    @property
    def winner(self) -> str | None:
        if self.result is None or self.result.outcome == "draw":
            return None
        return self.slot_1 if self.result.outcome == "slot_1" else self.slot_2


class GroupStanding(TournamentModel):
    model: str
    wins: int = 0
    draws: int = 0
    losses: int = 0

    @property
    def points(self) -> int:
        return 3 * self.wins + self.draws


class Rating(GroupStanding):
    elo: float = INITIAL_ELO


class SeriesStanding(TournamentModel):
    id: str
    models: tuple[str, str]
    score: tuple[float, float]
    winner: str | None = None
    loser: str | None = None
    decided_by_seed: bool = False


class TournamentCosts(TournamentModel):
    total: InferenceCost
    models: dict[str, InferenceCost]
    games: dict[str, InferenceCost]


class Tournament(TournamentModel):
    schema_version: Literal[1] = 1
    config: TournamentConfig
    match_configuration: MatchConfiguration
    play_settings: PlaySettings
    groups: dict[str, tuple[str, ...]]
    games: list[Game]
    stage: Stage = "groups"
    status: RunStatus = "running"
    heartbeat_at: AwareDatetime | None = None

    @property
    def completed(self) -> bool:
        return self.status == "completed"

    @property
    def next_game(self) -> Game | None:
        return next((game for game in self.games if game.result is None), None)

    @property
    def game_count(self) -> int:
        original = GAME_COUNTS[self.config.size]
        if self.config.maps:
            return len(self.config.maps) * (original + len(self.groups) * len(GROUP_PAIRINGS))
        return original

    def inference_costs(self) -> TournamentCosts:
        costs = TournamentCosts(
            total=InferenceCost(),
            models={model: InferenceCost() for model in self.config.models},
            games={},
        )
        for game in self.games:
            if not game.attempts:
                continue
            game_cost = costs.games[game.id] = InferenceCost()
            for attempt in game.attempts:
                for slot, model in (
                    (PlayerSlot.SLOT_1, game.slot_1),
                    (PlayerSlot.SLOT_2, game.slot_2),
                ):
                    cost = (
                        InferenceCost(incomplete=True)
                        if attempt.costs is None
                        else attempt.costs.get(slot)
                    )
                    if cost is None:
                        continue
                    game_cost.add(cost)
                    costs.models[model].add(cost)
            costs.total.add(game_cost)
        return costs

    @classmethod
    def create(cls, config: TournamentConfig, settings: PlaySettings) -> Tournament:
        entrants = sorted(config.models)
        random.Random(config.seed).shuffle(entrants)
        groups = {
            chr(ord("A") + chunk // 4): tuple(entrants[chunk : chunk + 4])
            for chunk in range(0, config.size, 4)
        }
        pairings = (
            (f"group-{group.lower()}-{number}", group, members[a], members[b])
            for group, members in groups.items()
            for number, (a, b) in enumerate(GROUP_PAIRINGS, 1)
        )
        games = []
        for name, group, first, second in pairings:
            if config.maps:
                games.extend(mirrored_games(name, group, first, second, config.maps))
            else:
                games.append(Game(id=name, pairing=group, slot_1=first, slot_2=second))
        if settings.thinking is None:
            # An unset level resolves like the play launcher for sandboxed
            # rosters (off with a warning when a local seat is present);
            # everything else keeps the medium default. Explicit levels stay
            # untouched so the sandbox roster preflight can still reject a
            # doomed combination.
            settings = settings.model_copy(
                update={
                    "thinking": resolve_local_thinking(config.models, settings.thinking)
                    if settings.sandbox_pi
                    else DEFAULT_THINKING
                }
            )
        return cls(
            config=config,
            match_configuration=config.match_configuration(),
            play_settings=settings,
            groups=groups,
            games=games,
        )

    def group_standings(self) -> dict[str, list[GroupStanding]]:
        return {
            group: rank_group(members, [game for game in self.games if game.pairing == group])
            for group, members in self.groups.items()
        }

    def seeds(self) -> dict[str, int]:
        shuffled = tuple(model for group in self.groups.values() for model in group)
        rows = [
            (place, -row.points, -row.wins, shuffled.index(row.model), row.model)
            for standings in self.group_standings().values()
            for place, row in enumerate(standings, 1)
        ]
        return {row[-1]: seed for seed, row in enumerate(sorted(rows), 1)}

    def series_standings(self) -> dict[str, SeriesStanding]:
        pairs: dict[str, list[Game]] = {}
        for game in self.games:
            if game.pairing not in self.groups:
                pairs.setdefault(game.pairing, []).append(game)
        seeds = self.seeds()
        return {name: rank_series(name, games, seeds) for name, games in pairs.items()}

    def schedule_series(self, name: str, first: str, second: str) -> None:
        self.games.extend(mirrored_games(name, name, first, second, self.config.maps))

    def advance(self) -> None:
        """Schedule the next complete round once the current round has settled."""
        if any(game.result is None for game in self.games):
            return
        if self.stage == "medals":
            self.status = "completed"
            return
        if self.stage == "groups":
            groups = {
                group: [row.model for row in rows] for group, rows in self.group_standings().items()
            }
            self.stage = "quarterfinal" if self.config.size == 16 else "semifinal"
            a = groups["A"]
            if self.config.size == 4:
                pairs = [(a[0], a[3]), (a[1], a[2])]
            else:
                b = groups["B"]
                pairs = [(a[0], b[1]), (b[0], a[1])]
                if self.config.size == 16:
                    c, d = groups["C"], groups["D"]
                    pairs = [(a[0], b[1]), (c[0], d[1]), (b[0], a[1]), (d[0], c[1])]
            for number, (higher, lower) in enumerate(pairs, 1):
                self.schedule_series(f"{self.stage}-{number}", higher, lower)
            return
        series = self.series_standings()
        if self.stage == "quarterfinal":
            self.stage = "semifinal"
            for semifinal, quarterfinal in enumerate((1, 3), 1):
                first = series[f"quarterfinal-{quarterfinal}"].winner
                second = series[f"quarterfinal-{quarterfinal + 1}"].winner
                assert first is not None and second is not None
                self.schedule_series(f"semifinal-{semifinal}", first, second)
        else:
            self.stage = "medals"
            one, two = series["semifinal-1"], series["semifinal-2"]
            assert one.loser and two.loser and one.winner and two.winner
            self.schedule_series("bronze", one.loser, two.loser)
            self.schedule_series("final", one.winner, two.winner)

    def ratings(self) -> list[Rating]:
        ratings = {model: Rating(model=model) for model in self.config.models}
        for game in self.games:
            if game.result is not None:
                rate_game(game, ratings[game.slot_1], ratings[game.slot_2])
        return sorted(ratings.values(), key=lambda row: (-row.elo, row.model))

    def elo_history(self) -> list[tuple[str, dict[str, float]]]:
        ratings = {model: Rating(model=model) for model in self.config.models}
        history = []
        for game in self.games:
            if game.result is not None:
                first, second = ratings[game.slot_1], ratings[game.slot_2]
                rate_game(game, first, second)
                history.append((game.id, {first.model: first.elo, second.model: second.elo}))
        return history


def rate_game(game: Game, first: Rating, second: Rating) -> None:
    score = game_score(game, first.model)
    expected = 1 / (1 + 10 ** ((second.elo - first.elo) / 400))
    change = ELO_K * (score - expected)
    first.elo += change
    second.elo -= change
    count_game(first, score)
    count_game(second, 1 - score)


def mirrored_games(
    name: str, pairing: str, first: str, second: str, maps: tuple[MapId, ...]
) -> list[Game]:
    venues: tuple[MapId | None, ...] = maps or (None,)
    seats = ((first, second), (second, first))
    return [
        Game(id=f"{name}-{number}", pairing=pairing, slot_1=red, slot_2=blue, map=map_id)
        for number, (map_id, (red, blue)) in enumerate(
            ((map_id, pair) for map_id in venues for pair in seats), 1
        )
    ]


def game_score(game: Game, model: str) -> float:
    assert game.result is not None
    if game.result.outcome == "draw":
        return 0.5
    return float(game.winner == model)


def count_game(standing: GroupStanding, score: float) -> None:
    if score == 1:
        standing.wins += 1
    elif score == 0.5:
        standing.draws += 1
    else:
        standing.losses += 1


def rank_group(members: tuple[str, ...], games: list[Game]) -> list[GroupStanding]:
    standings = {model: GroupStanding(model=model) for model in members}
    mini_table = dict.fromkeys(members, 0)
    for game in games:
        if game.result is not None:
            score = game_score(game, game.slot_1)
            count_game(standings[game.slot_1], score)
            count_game(standings[game.slot_2], 1 - score)
    for game in games:
        first, second = standings[game.slot_1], standings[game.slot_2]
        if game.result is None or first.points != second.points:
            continue
        if game.winner is None:
            mini_table[first.model] += 1
            mini_table[second.model] += 1
        else:
            mini_table[game.winner] += 3
    return sorted(
        standings.values(),
        key=lambda row: (-row.points, -mini_table[row.model], -row.wins, members.index(row.model)),
    )


def rank_series(name: str, games: list[Game], seeds: dict[str, int]) -> SeriesStanding:
    first, second = games[0].slot_1, games[0].slot_2
    completed = [game for game in games if game.result is not None]
    score = sum(game_score(game, first) for game in completed)
    other_score = len(completed) - score
    series = SeriesStanding(id=name, models=(first, second), score=(score, other_score))
    if len(completed) == len(games):
        series.decided_by_seed = score == other_score
        first_wins = seeds[first] < seeds[second] if series.decided_by_seed else score > other_score
        series.winner, series.loser = (first, second) if first_wins else (second, first)
    return series


def write_report(directory: Path, tournament: Tournament) -> None:
    series = tournament.series_standings()
    snapshot = {
        **tournament.model_dump(mode="json"),
        "standings": {
            group: [{**row.model_dump(), "points": row.points} for row in rows]
            for group, rows in tournament.group_standings().items()
        },
        "bracket": [round_.model_dump() for round_ in series.values()],
        "podium": podium(series),
        "costs": tournament.inference_costs().model_dump(mode="json"),
        "ratings": [
            {"rank": place, **row.model_dump(), "change": row.elo - INITIAL_ELO}
            for place, row in enumerate(tournament.ratings(), 1)
        ],
    }
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=directory, prefix=".tournament-", delete=False
    ) as output:
        temporary = Path(output.name)
        try:
            json.dump(snapshot, output, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
            output.close()
            temporary.replace(directory / REPORT_NAME)
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            temporary.unlink(missing_ok=True)


def read_report(directory: Path) -> Tournament:
    data = json.loads((directory / REPORT_NAME).read_text())
    if not isinstance(data, dict):
        raise TournamentError("Invalid tournament report")
    for field in ("standings", "bracket", "podium", "ratings", "costs"):
        data.pop(field, None)
    return Tournament.model_validate(data)


def podium(series: dict[str, SeriesStanding]) -> dict[str, str]:
    final, bronze = series.get("final"), series.get("bronze")
    if final and bronze and final.winner and final.loser and bronze.winner:
        return {"first": final.winner, "second": final.loser, "third": bronze.winner}
    return {}


def game_matchup(tournament: Tournament, game: Game) -> str:
    map_id = game.map or tournament.match_configuration.map_id
    return f"{game.id} · {map_id} · {game.slot_1} vs. {game.slot_2}"


def show_live_status(tournament: Tournament) -> None:
    count = sum(game.result is not None for game in tournament.games)
    lines = [f"Tournament {tournament.status} · {count}/{tournament.game_count} games"]
    lines.append(f"AI thinking level · {tournament.play_settings.thinking or 'Unavailable'}")
    lines.append(f"AI tool profile · {tournament.play_settings.ai_mcp_profile}")
    if tournament.status == "running":
        now = datetime.now(UTC)

        def age(timestamp: datetime) -> float:
            return max(0, (now - timestamp).total_seconds())

        def elapsed(timestamp: datetime | None) -> str:
            return str(timedelta(seconds=int(age(timestamp)))) if timestamp else "unavailable"

        heartbeat = tournament.heartbeat_at
        if heartbeat is None:
            lines.append("Runner heartbeat · unavailable")
        else:
            freshness = (
                " · stale (runner may have stopped)"
                if age(heartbeat) >= HEARTBEAT_STALE_AFTER
                else ""
            )
            lines.append(f"Runner heartbeat · {elapsed(heartbeat)} ago{freshness}")

        game = tournament.next_game
        if game and game.attempts and game.attempts[-1].status == "running":
            attempt = game.attempts[-1]
            lines.append(f"Active game · {game_matchup(tournament, game)}")
            if attempt.day is not None and attempt.active_slot is not None:
                turn = game.slot_1 if attempt.active_slot == 1 else game.slot_2
                lines.append(f"Day {attempt.day} · slot {attempt.active_slot} {turn} to play")
            else:
                lines.append("Day and current player · unavailable")
            lines.append(f"Game elapsed · {elapsed(attempt.started_at)}")
            last_action = attempt.last_action_at
            action_time = f"{elapsed(last_action)} ago" if last_action else "none recorded yet"
            lines.append(f"Last committed action · {action_time}")
            progress = last_action or attempt.ready_at
            if progress and age(progress) >= tournament.play_settings.ai_turn_timeout:
                lines.append("Game progress · no committed action within the AI turn timeout")
    elif tournament.status == "paused" and (game := tournament.next_game) is not None:
        lines.append(f"Next on resume · {game_matchup(tournament, game)}")
    print("\n".join(lines), flush=True)


def show_status(tournament: Tournament) -> None:
    show_live_status(tournament)
    for group, rows in tournament.group_standings().items():
        standings = ", ".join(f"{row.model} ({row.points} pts)" for row in rows)
        print(f"Group {group} · {standings}")
    series = tournament.series_standings()
    for pairing in series.values():
        first, second = pairing.models
        one, two = pairing.score
        decision = f" · {pairing.winner} wins" if pairing.winner is not None else ""
        if pairing.decided_by_seed:
            decision += " on group-stage seed"
        print(f"{pairing.id.capitalize()} · {first} {one:g}–{two:g} {second}{decision}")
    for medal_place, model in podium(series).items():
        print(f"{medal_place.capitalize()} · {model}")
    costs = tournament.inference_costs()
    print(f"Tournament inference cost (estimated USD) · {costs.total.display()}")
    for model, cost in costs.models.items():
        print(f"  Model {model} · {cost.display()}")
    for game_id, cost in costs.games.items():
        print(f"  Game {game_id} · {cost.display()}")
    if not any(game.result is not None for game in tournament.games):
        return
    print("Tournament Elo")
    for place, row in enumerate(tournament.ratings(), 1):
        change = round(row.elo) - INITIAL_ELO
        print(
            f"{place:>2}. {row.model}  {row.elo:.0f} ({change:+d})"
            f"  {row.wins}W {row.draws}D {row.losses}L"
        )


def watch_status(directory: Path) -> None:
    try:
        while True:
            tournament = read_report(directory)
            if sys.stdout.isatty():
                print("\033[H\033[2J", end="")
            if tournament.status != "running":
                show_status(tournament)
                return
            show_live_status(tournament)
            sleep(WATCH_INTERVAL)
    except KeyboardInterrupt:
        return


def has_replay(directory: Path, match_id: UUID | None) -> bool:
    try:
        metadata = json.loads((directory / "match.json").read_text())
        recorded_id = UUID(str(metadata["match_id"]))
        pointer = CheckpointStore(directory / "storage" / "checkpoints").current()
    except CheckpointError, OSError, ValueError, KeyError, TypeError:
        return False
    return (
        pointer is not None and pointer.match_id == recorded_id and match_id in (None, recorded_id)
    )


def attempt_path(root: Path, attempt: Attempt) -> Path | None:
    path = (root / attempt.directory).resolve()
    return path if path != root and path.is_relative_to(root) and path.is_dir() else None


def show_history(directory: Path, tournament: Tournament) -> None:
    show_live_status(tournament)
    root = directory.resolve()
    if not any(game.attempts for game in tournament.games):
        print("No game attempts recorded")
        return
    for game in tournament.games:
        if not game.attempts:
            continue
        print(game_matchup(tournament, game))
        for number, attempt in enumerate(game.attempts, 1):
            duration = attempt.duration_seconds
            elapsed = f"{duration:.1f}s" if duration is not None else "duration unavailable"
            details = [attempt.status.replace("_", " "), elapsed]
            result = game.result
            if result is not None and result.match_id == attempt.match_id:
                details.append(f"{game.winner} won" if game.winner else "draw")
                if result.final_day is not None:
                    details.append(f"final day {result.final_day}")
            if attempt.failure_reason:
                details.append(attempt.failure_reason)
            print(f"  Attempt {number} · " + " · ".join(details))
            path = attempt_path(root, attempt)
            if path is None:
                continue
            print(f"    Directory · {path}")
            journal = path / "storage" / "commands.jsonl"
            if journal.is_file():
                print(f"    Command journal · {journal}")
            for slot in (PlayerSlot.SLOT_1, PlayerSlot.SLOT_2):
                logs = path / slot.value
                if any(log.is_file() for log in logs.glob("turn-*.jsonl")):
                    print(f"    {slot.value} turn logs · {logs}")
            if has_replay(path, attempt.match_id):
                print(f"    Replay · aw2-lab replay {shlex.quote(str(path))}")


@contextmanager
def lock_run(directory: Path) -> Iterator[None]:
    with (directory / ".runner.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise TournamentError("Another runner is active for this tournament") from None
        yield


PlayGame = Callable[
    [
        Game,
        Path,
        Callable[[UUID], None],
        Callable[[GameResult], None],
        Callable[[PlayerSlot, InferenceCost], None],
        Callable[[MatchEvent], None],
        Callable[[PlayerSlot, TurnMetrics], None],
    ],
    Awaitable[None],
]


def attempt_failure_reason(error: Exception) -> str:
    if isinstance(error, (play.PlayError, SDKError, CheckpointError, AuthorizationError)):
        return str(error) or type(error).__name__
    if isinstance(error, OSError) and error.strerror:
        return f"{type(error).__name__}: {error.strerror}"
    return type(error).__name__


async def run_tournament(
    directory: Path, tournament: Tournament, play_game: PlayGame, stop: asyncio.Event
) -> None:
    if tournament.completed:
        return
    tournament.status = "running"
    tournament.heartbeat_at = datetime.now(UTC)
    for game in tournament.games:
        for attempt in game.attempts:
            if attempt.status == "running":
                attempt.status = "interrupted"
                attempt.failure_reason = "Previous runner stopped before recording an outcome"

    async def run_game(game: Game) -> None:
        started = monotonic()
        pending = Attempt(
            directory=f"games/{game.id}/attempt-{len(game.attempts) + 1}",
            costs={},
            started_at=datetime.now(UTC),
            turn_metrics={},
        )
        slot_costs = pending.costs
        turn_metrics = pending.turn_metrics
        assert slot_costs is not None and turn_metrics is not None
        game.attempts.append(pending)
        number = sum(item.result is not None for item in tournament.games) + 1

        def match_ready(match_id: UUID) -> None:
            pending.match_id = match_id
            pending.ready_at = datetime.now(UTC)
            write_report(directory, tournament)

        def record_cost(slot: PlayerSlot, cost: InferenceCost) -> None:
            if slot_costs.get(slot) == cost:
                return
            slot_costs[slot] = cost
            try:
                write_report(directory, tournament)
            except OSError as error:
                raise TournamentError(f"Could not save tournament costs: {error}") from error

        def record_result(result: GameResult) -> None:
            if game.result is not None or result.match_id != pending.match_id:
                raise TournamentError("Result does not match the active unscored game")
            pending.status = "completed"
            pending.duration_seconds = monotonic() - started
            game.result = result
            tournament.advance()
            write_report(directory, tournament)

        def record_timing(slot: PlayerSlot, metrics: TurnMetrics) -> None:
            turn_metrics.setdefault(slot, TurnMetrics()).add(metrics)
            write_report(directory, tournament)

        game_timeout = tournament.play_settings.game_timeout
        deadline = asyncio.timeout(game_timeout)
        try:
            write_report(directory, tournament)
            print(
                f"Game {number}/{tournament.game_count} · {game_matchup(tournament, game)}",
                flush=True,
            )
            async with deadline:
                await play_game(
                    game,
                    directory / pending.directory,
                    match_ready,
                    record_result,
                    record_cost,
                    pending.observe,
                    record_timing,
                )
            if game.result is None and not stop.is_set():
                raise TournamentError("Match runner stopped without reporting a result")
        except Exception as error:
            if isinstance(error, TimeoutError) and deadline.expired():
                reason = f"Game timed out after {game_timeout:g} seconds"
                if game.result is None:
                    pending.status = "timed_out"
                    pending.failure_reason = reason
                raise TournamentError(
                    f"{reason}. Inspect {directory / pending.directory}"
                ) from None
            if game.result is None:
                pending.status = "failed"
                pending.failure_reason = attempt_failure_reason(error)
            raise
        finally:
            if pending.duration_seconds is None:
                pending.duration_seconds = monotonic() - started
            if pending.status == "running":
                pending.status = "interrupted"
                pending.failure_reason = "Tournament stopped before recording an outcome"
            if game.result is not None:
                write_report(directory, tournament)
                print(f"Result · {game.winner or 'draw'}", flush=True)
                show_status(tournament)

    async def run_games() -> None:
        while not stop.is_set() and not tournament.completed:
            game = tournament.next_game
            if game is None:
                raise TournamentError("No unscored game is scheduled for this tournament")
            await run_game(game)

    runner = asyncio.create_task(run_games())
    try:
        while not runner.done():
            done, _ = await asyncio.wait((runner,), timeout=HEARTBEAT_INTERVAL)
            if not done and not tournament.completed:
                tournament.heartbeat_at = datetime.now(UTC)
                write_report(directory, tournament)
        await runner
    finally:
        if not runner.done():
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
        if not tournament.completed:
            tournament.status = "paused"
            write_report(directory, tournament)


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(prog="aw2-lab tournament", description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="create and run a tournament from TOML")
    run.add_argument("config", type=Path)
    run.add_argument("--run-dir", type=Path, help="new private tournament directory")
    run.add_argument(
        "--game-timeout",
        type=play.positive,
        default=14400,
        metavar="SECONDS",
        help="complete-game timeout (default: four hours)",
    )
    play.add_ai_arguments(run)
    resume = commands.add_parser("resume", help="continue a saved tournament")
    resume.add_argument("directory", type=Path)
    status = commands.add_parser("status", help="show the saved tournament report")
    status.add_argument("directory", type=Path)
    status_view = status.add_mutually_exclusive_group()
    status_view.add_argument(
        "--watch", action="store_true", help="refresh until paused or completed"
    )
    status_view.add_argument("--history", action="store_true", help="show games and attempts")
    view = commands.add_parser("view", help="open the local tournament dashboard")
    view.add_argument("directory", type=Path)
    view.add_argument(
        "--compare", type=Path, metavar="DIRECTORY", help="compare a second saved run"
    )
    view.add_argument("--rom", type=Path, default=os.environ.get("AW2_ROM_PATH"))
    view.add_argument(
        "--client-dist",
        type=Path,
        default=os.environ.get("AW2_CLIENT_DIST", "prototypes/client/dist"),
    )
    view.add_argument("--sprite-pack", type=Path, default=os.environ.get("AW2_CLIENT_SPRITES"))
    view.add_argument("--port", type=play.port_number, default=0)
    view.add_argument("--no-browser", action="store_true", help="print the private dashboard link")
    for command in (run, resume):
        play.add_runtime_arguments(command)
        command.add_argument("--open-browser", action="store_true", help="open each live game")
    return cli


async def execute(args: argparse.Namespace, directory: Path, tournament: Tournament) -> None:
    config = validate_configuration(tournament.match_configuration)
    stop = asyncio.Event()
    settings = tournament.play_settings.model_dump(exclude={"game_timeout"})
    thinking: str | None = tournament.play_settings.thinking
    if thinking is None and tournament.play_settings.sandbox_pi:
        # A saved sandboxed report can carry an unset level; resolve it from
        # the entrants that can still appear instead of failing every game.
        thinking = resolve_local_thinking(unresolved_entrants(tournament), thinking)
        if not any(game.attempts for game in tournament.games):
            # Record the effective level only while no game has been attempted
            # yet. Once earlier attempts exist their level is unknown, so the
            # tournament-wide value stays unset rather than being overwritten
            # with the level chosen for the remaining games.
            tournament.play_settings = tournament.play_settings.model_copy(
                update={"thinking": thinking}
            )
    settings["thinking"] = thinking or DEFAULT_THINKING

    async def play_game(
        game: Game,
        attempt: Path,
        ready: Callable[[UUID], None],
        record: Callable[[GameResult], None],
        record_cost: Callable[[PlayerSlot, InferenceCost], None],
        observe: Callable[[MatchEvent], None],
        record_timing: Callable[[PlayerSlot, TurnMetrics], None],
    ) -> None:
        match_args = argparse.Namespace(
            **(
                vars(args)
                | settings
                | {
                    "mode": "ai-vs-ai",
                    "human_slot": 1,
                    "model": None,
                    "model_1": game.slot_1,
                    "model_2": game.slot_2,
                    "max_ai_turns": 0,
                    "no_browser": not args.open_browser,
                    "run_dir": attempt,
                }
            )
        )
        game_config = (
            validate_configuration(config.model_copy(update={"map_id": game.map}))
            if game.map is not None
            else config
        )
        await play.run(
            match_args,
            config=game_config,
            stop=stop,
            on_ready=ready,
            on_result=lambda state: record(GameResult.from_match(state)),
            on_ai_cost=record_cost,
            on_ai_timing=record_timing,
            on_match_event=observe,
        )

    with play.stop_on_signals(stop):
        await run_tournament(directory, tournament, play_game, stop)


def preflight(args: argparse.Namespace) -> None:
    play.validate_runtime(args)
    if shutil.which(args.pi_bin) is None:
        raise TournamentError("AI tournaments require Pi. Set --pi-bin to the Pi executable.")


def unscored_models(tournament: Tournament) -> list[str]:
    """Models of the games that can still be played, in slot order.

    Every game carries concrete slots — playoff games are only scheduled once
    the previous round has settled and been saved — so this covers exactly the
    seats a resume still has to run.
    """
    return [
        model
        for game in tournament.games
        if game.result is None
        for model in (game.slot_1, game.slot_2)
    ]


# Projecting every outcome of a group's pending games costs three outcomes per
# game, so cap the games a resume will enumerate. Past this the group-stage
# resume falls back to the coarser points check rather than stall; multi-map
# series with a scored-out entrant are the only realistic way to hit it.
_PROJECTION_MAX_PENDING = 9
_PROJECTION_OUTCOMES: tuple[Outcome, ...] = ("slot_1", "slot_2", "draw")


def _can_still_qualify(members: tuple[str, ...], games: list[Game], seats: int) -> set[str]:
    """Members of an unsettled group that can still finish in a qualifying place.

    Mirrors advance() and rank_group(): the cut is the top ``seats`` by
    (-points, -mini_table, -wins, seed order). Each pending game is projected
    onto every outcome (slot_1 win, slot_2 win, draw) and a member stays in the
    set when any outcome seats it in the cut, so an entrant is dropped only
    once no remaining result can place it in a qualification place. The seed
    tiebreak matters — an entrant tied on points can still be seated by seeding
    or dropped by it, which a points-only check cannot see. Callers keep the
    pending-game count within ``_PROJECTION_MAX_PENDING`` so this stays cheap.
    """
    scored = [game for game in games if game.result is not None]
    pending = [game for game in games if game.result is None]
    candidates: set[str] = set()
    for outcomes in itertools.product(_PROJECTION_OUTCOMES, repeat=len(pending)):
        projected = scored + [
            game.model_copy(update={"result": GameResult(match_id=uuid4(), outcome=outcome)})
            for game, outcome in zip(pending, outcomes)
        ]
        candidates.update(row.model for row in rank_group(members, projected)[:seats])
    return candidates


def unresolved_entrants(tournament: Tournament) -> list[str]:
    """Models that can still appear in a game, sorted.

    Covers every unscored game's seats plus the entrants a round can still
    seat, since the next round is only scheduled once the whole stage has
    settled. During the group stage those are the qualifiers of a settled group
    plus the members of an unsettled group that can still overtake the cut (a
    single group sends everyone to the playoffs; larger brackets the top two,
    mirroring advance()). During the playoffs they are the winners of a settled
    current-round series, plus the losers while those losers can still reach the
    bronze-medal game. Entrants already eliminated stay out, so a hosted-only
    resume keeps the launcher default instead of downgrading.
    """
    models = set(unscored_models(tournament))
    open_pairings = {game.pairing for game in tournament.games if game.result is None}
    if tournament.stage == "groups":
        single_group = len(tournament.groups) == 1
        for group, standings in tournament.group_standings().items():
            if group in open_pairings:
                # An unsettled group has no fixed qualifiers yet. Keep a member
                # only while some remaining outcome can still seat it in a
                # qualification place, so an entrant already unable to reach the
                # cut stays out even though other matchups are still pending.
                seats = len(standings) if single_group else 2
                members = tuple(tournament.groups[group])
                group_games = [game for game in tournament.games if game.pairing == group]
                pending = [game for game in group_games if game.result is None]
                pending_models = {model for game in pending for model in (game.slot_1, game.slot_2)}
                if len(pending_models) == len(standings):
                    # Every member still has a game to play, so the unscored
                    # seats already keep the whole group.
                    continue
                if len(pending) <= _PROJECTION_MAX_PENDING:
                    models.update(_can_still_qualify(members, group_games, seats))
                else:
                    # More pending games than the projection budget allows;
                    # fall back to the points check, which over-includes rather
                    # than risk dropping an entrant that can still play.
                    for row in standings:
                        ahead = sum(1 for other in standings if other.points > row.points)
                        if ahead < seats:
                            models.add(row.model)
            else:
                qualifiers = standings if single_group else standings[:2]
                models.update(row.model for row in qualifiers)
    else:
        for name, standing in tournament.series_standings().items():
            if name in open_pairings or not name.startswith(tournament.stage):
                continue
            if standing.winner is not None:
                models.add(standing.winner)
            if tournament.stage == "semifinal" and standing.loser is not None:
                models.add(standing.loser)
    return sorted(models)


def validate_sandbox_roster(tournament: Tournament, models: Iterable[str] | None = None) -> None:
    """Fail before any storage when sandboxed local seats cannot run the roster.

    A sandboxed tournament with a local/MODEL seat and an explicit thinking
    level other than off can never complete a game, so reject the whole roster
    up front instead of saving a doomed report (run) or appending another
    failed attempt on every resume. An unset level resolves like the play
    launcher: off with a warning, since Pi clamps local seats to off anyway.
    A local seat also needs the well-formed operator server settings
    PiSandbox.load requires, checked here for the same reason.

    ``models`` limits the check to the seats that can still play; resume passes
    the unscored games' models so an eliminated entrant cannot block a
    hosted-only playoff resume.
    """
    settings = tournament.play_settings
    if not settings.sandbox_pi:
        return
    checked = set(tournament.config.models if models is None else models)
    resolve_local_thinking(checked, settings.thinking)
    # Resolve every entrant's provider, not just until the first local seat:
    # sandbox_model raises for an unsupported provider, and a short-circuiting
    # any() would let one hide behind a local entrant and slip past the
    # before-storage preflight into a game Pi rejects mid-run.
    providers = [sandbox_model(model)[0] for model in checked]
    if "local" in providers:
        validate_local_server_config()


def main(argv: list[str] | None = None) -> None:
    cli = parser()
    args = cli.parse_args(argv)
    old_mask = os.umask(0o077)
    try:
        if args.command == "view":
            from aw2_lab.api.tournament_view import serve

            serve(args)
            return
        if args.command == "status":
            directory = args.directory.expanduser()
            if args.watch:
                watch_status(directory)
            elif args.history:
                show_history(directory, read_report(directory))
            else:
                show_status(read_report(directory))
            return
        if args.command == "run":
            with args.config.expanduser().open("rb") as source:
                config = TournamentConfig.model_validate(tomllib.load(source))
            settings = PlaySettings.model_validate(
                {name: getattr(args, name) for name in PlaySettings.model_fields}
            )
            tournament = Tournament.create(config, settings)
            preflight(args)
            validate_sandbox_roster(tournament)
            directory = resolve_storage_root(
                args.run_dir
                or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
                / "aw2-lab/tournaments"
                / str(uuid4())
            )
            directory.mkdir(parents=True, mode=0o700)
        else:
            directory = resolve_storage_root(args.directory)
        with lock_run(directory):
            if args.command == "run":
                write_report(directory, tournament)
            else:
                tournament = read_report(directory)
                if tournament.completed:
                    show_status(tournament)
                    return
                preflight(args)
                validate_sandbox_roster(tournament, unscored_models(tournament))
            print(f"Tournament report · {directory / REPORT_NAME}", flush=True)
            show_status(tournament)
            if (
                args.command == "resume"
                and tournament.status == "running"
                and (game := tournament.next_game) is not None
            ):
                print(f"Next on resume · {game_matchup(tournament, game)}", flush=True)
            try:
                asyncio.run(execute(args, directory, tournament))
            except play.PlayError, SDKError, OSError, ValueError:
                print(f"Resume with aw2-lab tournament resume {directory}", flush=True)
                raise
            if tournament.status == "paused":
                print(f"Tournament paused · aw2-lab tournament resume {directory}", flush=True)
                cli.exit(130)
    except (play.PlayError, SDKError, OSError, ValueError) as error:
        cli.exit(1, f"aw2-lab tournament: {error}\n")
    finally:
        os.umask(old_mask)
