"""Launch an isolated local human/AI match and supervise its owned resources."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import secrets
import shutil
import signal
import socket
import sys
import webbrowser
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from html.parser import HTMLParser
from importlib.resources import files
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import uvicorn
from pydantic import SecretStr

from aw2_lab.ai_host import prepare_pi
from aw2_lab.ai_turn_log import (
    InferenceCost,
    LogMode,
    TurnMetrics,
    color_ai_log_prefix,
    follow_ai_log,
    time_ai_turn,
)
from aw2_lab.api.app import create_app
from aw2_lab.api.client_web import configure_client
from aw2_lab.api_contract import (
    VERIFIED_CONFIGURATION,
    MatchConfiguration,
    StateResponse,
    configuration_from_controller,
    default_players,
)
from aw2_lab.api_validation import validate_configuration
from aw2_lab.authorization import AuthorizationError
from aw2_lab.checkpoint import CheckpointError
from aw2_lab.emulator import EmulatorMode, EmulatorSettings
from aw2_lab.local_launch import LocalLaunch
from aw2_lab.map_catalog import MAPS_BY_ID
from aw2_lab.match_contract import CO_ID_VALUES, CommandStatus, MatchLifecycle, PlayerSlot
from aw2_lab.match_controller import MatchController
from aw2_lab.match_events import EventSubscription, MatchEvent, MatchUpdatedEvent, SnapshotEvent
from aw2_lab.pi_sandbox import (
    LocalServer,
    PiSandbox,
    is_local_model,
    resolve_seat_thinking,
    sandbox_relay,
)
from aw2_lab.play_resume import (
    DEFAULT_THINKING,
    HostSettings,
    ResumeError,
    RunMetadata,
    SavedPlayRun,
    Thinking,
    load_play_run,
    lock_play_run,
    replace_private_file,
)
from aw2_lab.replay_thinking import TURN_BRIEF_MARKER
from aw2_lab.sdk import AsyncAW2Client, SDKError, WaitTimeout
from aw2_lab.turn_brief import BriefFormat, TurnBrief, build_turn_brief, compact_turn_brief


class PlayError(RuntimeError):
    """An actionable local startup or host failure."""


class ClientLaunchMetadata(HTMLParser):
    """The selected browser build must understand the helper's launch handoff."""

    version: str | None = None
    replay_version: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "meta" and values.get("name") == "aw2-local-launch":
            self.version = values.get("content")
        if tag == "meta" and values.get("name") == "aw2-replay":
            self.replay_version = values.get("content")


def validate_client_assets(directory: Path, *, replay: bool = False) -> None:
    index = directory.expanduser() / "index.html"
    rebuild = "nix build .#client-web --out-link prototypes/client/dist"
    if not index.is_file():
        raise PlayError(
            f"Client build missing; run `{rebuild}` or set --client-dist/AW2_CLIENT_DIST"
        )
    try:
        metadata = ClientLaunchMetadata()
        metadata.feed(index.read_text())
    except OSError, UnicodeError:
        raise PlayError(f"Cannot read client build; rebuild with `{rebuild}`") from None
    version = metadata.replay_version if replay else metadata.version
    if version != "1":
        feature = "saved-match replay" if replay else "automatic match connection"
        raise PlayError(
            f"Client build is out of date or incompatible with {feature}. "
            f"Run `{rebuild}`, use a fresh nix shell, or select a current --client-dist."
        )


def positive(value: str) -> float:
    result = float(value)
    if not 0 < result < 86400:
        raise argparse.ArgumentTypeError("must be between 0 and 86400 seconds")
    return result


def turn_attempts(value: str) -> int:
    result = int(value)
    if result < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return result


def port_number(value: str) -> int:
    result = int(value)
    if not 0 <= result <= 65535:
        raise argparse.ArgumentTypeError("port must be 0 (automatic) or 1–65535")
    return result


def optional_limit(value: str) -> int | None:
    return None if value == "none" else int(value)


def initial_funds_amount(value: str) -> int:
    result = int(value)
    if not 0 <= result <= 9_999_990 or result % 10:
        raise argparse.ArgumentTypeError("must be 0–9,999,990 in multiples of 10")
    return result


def seat_slot_list(value: str, example: str) -> tuple[PlayerSlot, ...]:
    try:
        slots = tuple(PlayerSlot(item.strip()) for item in value.split(",") if item.strip())
    except ValueError:
        raise argparse.ArgumentTypeError(f"use a comma-separated list such as {example}") from None
    if not slots or len(set(slots)) != len(slots):
        raise argparse.ArgumentTypeError("list each slot at most once")
    return slots


def initial_funds_slots(value: str) -> tuple[PlayerSlot, ...]:
    return seat_slot_list(value, "slot_1,slot_3")


def computer_seat_slots(value: str) -> tuple[PlayerSlot, ...]:
    return seat_slot_list(value, "slot_2,slot_3")


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="aw2-lab play",
        description=__doc__,
        epilog="Resume a saved match with aw2-lab play resume --help.",
    )
    result.add_argument("mode", choices=("pvp", "ai-vs-player", "ai-vs-ai"))
    result.add_argument(
        "--map",
        choices=tuple(MAPS_BY_ID),
        default="bean_island",
        help="catalog map identifier; three- and four-player maps use that many CO slots",
    )
    result.add_argument("--human-slot", type=int, choices=(1, 2, 3, 4), default=1)
    result.add_argument(
        "--computer-slots",
        type=computer_seat_slots,
        default=None,
        metavar="SLOTS",
        help=(
            "comma-separated native computer opponent seats (for example slot_2); "
            "the built-in AW2 computer AI controls them and no client or model joins"
        ),
    )
    for slot, co in ((1, "andy"), (2, "max"), (3, "sami"), (4, "flak")):
        result.add_argument(f"--co-{slot}", choices=CO_ID_VALUES, default=co)
        result.add_argument(
            f"--model-{slot}", help=f"Pi provider/model for slot {slot}; overrides --model"
        )
    result.add_argument("--income", type=int, choices=range(1000, 9501, 500), default=1000)
    result.add_argument("--weather", choices=("clear", "snow", "rain", "random"), default="clear")
    result.add_argument("--day-limit", type=optional_limit, default=30, help="5–99 or none")
    result.add_argument("--capture-limit", type=optional_limit, default=None, help="12–27 or none")
    result.add_argument("--fog", action=argparse.BooleanOptionalAction, default=False)
    result.add_argument("--co-powers", action=argparse.BooleanOptionalAction, default=True)
    result.add_argument(
        "--initial-funds",
        type=initial_funds_amount,
        metavar="AMOUNT",
        default=None,
        help="shared starting funds (0–9,999,990, multiples of 10) for the selected slots",
    )
    result.add_argument(
        "--initial-funds-slots",
        type=initial_funds_slots,
        metavar="SLOTS",
        default=None,
        help="comma-separated slots receiving --initial-funds (default: all players)",
    )
    add_runtime_arguments(result)
    result.add_argument(
        "--run-dir", type=Path, help="new private directory; existing directories are never reused"
    )
    result.add_argument(
        "--no-browser",
        action="store_true",
        help="save private launch links instead of opening tabs",
    )
    result.add_argument(
        "--model",
        default=os.environ.get("AW2_AI_MODEL"),
        help="Pi provider/model (otherwise use existing Pi default)",
    )
    add_ai_arguments(result)
    result.add_argument(
        "--max-ai-turns",
        type=int,
        default=0,
        help="stop after this many AI turns; 0 means unlimited",
    )
    return result


def resume_parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="aw2-lab play resume", description="Resume a saved match at its committed position."
    )
    result.add_argument("resume_dir", type=Path)
    result.add_argument("--human-slot", type=int, choices=(1, 2, 3, 4), help="for older mixed runs")
    result.add_argument("--model", help="default Pi provider/model for the saved AI seats")
    for slot in range(1, 5):
        result.add_argument(f"--model-{slot}", help=f"Pi provider/model for AI seat {slot}")
    result.add_argument("--no-browser", action="store_true")
    result.add_argument("--max-ai-turns", type=int, default=0, help="AI turn limit for this launch")
    add_runtime_arguments(result, resuming=True)
    add_ai_arguments(result, resuming=True)
    return result


def add_runtime_arguments(result: argparse.ArgumentParser, *, resuming: bool = False) -> None:
    result.add_argument("--rom", type=Path, default=os.environ.get("AW2_ROM_PATH"))
    if resuming:
        result.set_defaults(save_profile=None, emulator_mode=None)
    else:
        result.add_argument(
            "--save-profile", type=Path, default=os.environ.get("AW2_SAVE_PROFILE_PATH")
        )
        result.add_argument("--emulator-mode", choices=tuple(EmulatorMode), default="headless")
    result.add_argument(
        "--client-dist",
        type=Path,
        default=os.environ.get("AW2_CLIENT_DIST", "prototypes/client/dist"),
    )
    result.add_argument("--sprite-pack", type=Path, default=os.environ.get("AW2_CLIENT_SPRITES"))
    result.add_argument("--mgba-headless")
    result.add_argument("--mgba-windowed")
    result.add_argument("--port", type=port_number, default=0)
    result.add_argument("--bridge-port", type=port_number, default=0)
    result.add_argument("--pi-bin", default=os.environ.get("AW2_PI_BIN", "pi"))
    result.add_argument("--startup-timeout", type=positive, default=120)
    result.add_argument(
        "--ai-log",
        nargs="?",
        const="summary",
        choices=("summary", "details"),
        help="show a live AI turn log; details adds tool payloads, assistant text and thinking",
    )


def add_ai_arguments(result: argparse.ArgumentParser, *, resuming: bool = False) -> None:
    result.add_argument(
        "--sandbox-pi",
        action="store_true",
        default=None if resuming else False,
        help="isolate Pi with Bubblewrap and relay AW2 MCP and OpenAI Responses traffic",
    )
    result.add_argument(
        "--ai-mcp-profile",
        choices=("standard", "compact"),
        default=None if resuming else "compact",
        help=(
            "model-facing MCP tools and turn replies (default: compact)"
            if not resuming
            else "model-facing MCP tools and turn replies "
            "(default: the profile recorded with the saved run)"
        ),
    )
    result.add_argument(
        "--thinking",
        choices=("off", "minimal", "low", "medium", "high", "xhigh", "max"),
        default=None,
        help=(
            "reasoning level for AI seats; unset keeps the launcher default for "
            "hosted seats while sandboxed local/MODEL seats record off"
        ),
    )
    result.add_argument("--ai-turn-timeout", type=positive, default=None if resuming else 600)
    result.add_argument(
        "--ai-turn-attempts",
        type=turn_attempts,
        default=None if resuming else 3,
        help="host attempts per AI turn; a turn left open by an attempt is resumed within this bound",
    )


def slots_for(player_count: int) -> tuple[PlayerSlot, ...]:
    return tuple(PlayerSlot(f"slot_{index}") for index in range(1, player_count + 1))


def selected_slots(map_id: str) -> tuple[PlayerSlot, ...]:
    """Every slot the selected map advertises, in contract order."""
    return slots_for(MAPS_BY_ID[map_id].player_count)


def ai_slots(
    mode: str, human_slot: int, player_count: int = 2, computer_slots: tuple[PlayerSlot, ...] = ()
) -> tuple[PlayerSlot, ...]:
    computer = set(computer_slots)
    return tuple(
        slot
        for index, slot in enumerate(slots_for(player_count), 1)
        if slot not in computer
        and (mode == "ai-vs-ai" or (mode == "ai-vs-player" and index != human_slot))
    )


def computer_seat_configuration(args: argparse.Namespace) -> tuple[PlayerSlot, ...]:
    """Validate the requested native computer seats against the selected map and mode."""
    computer = tuple(getattr(args, "computer_slots", None) or ())
    player_count = MAPS_BY_ID[args.map].player_count
    if any(slot not in slots_for(player_count) for slot in computer):
        raise PlayError(f"--computer-slots exceeds the {player_count}-slot map {args.map}")
    if len(computer) == player_count:
        raise PlayError("A match requires at least one human- or model-controlled seat")
    # Only ai-vs-ai has no human seat; pvp and ai-vs-player keep theirs playable.
    if args.mode != "ai-vs-ai" and PlayerSlot(f"slot_{args.human_slot}") in computer:
        raise PlayError("The human seat cannot also be a native computer seat")
    return computer


def configuration(args: argparse.Namespace) -> MatchConfiguration:
    player_count = MAPS_BY_ID[args.map].player_count
    if args.mode != "pvp" and args.human_slot > player_count:
        raise PlayError(
            f"--human-slot {args.human_slot} exceeds the {player_count}-slot map {args.map}"
        )
    computer = computer_seat_configuration(args)
    data = VERIFIED_CONFIGURATION.model_dump(mode="json")
    data["map_id"] = args.map
    data["players"] = [player.model_dump(mode="json") for player in default_players(player_count)]
    for index in range(player_count):
        data["players"][index]["co_id"] = getattr(args, f"co_{index + 1}")
    for slot in computer:
        data["players"][int(slot.value[-1]) - 1]["control"] = "computer"
    data["rules"].update(
        fog=args.fog,
        weather=args.weather,
        income_per_property=args.income,
        day_limit=args.day_limit,
        capture_limit=args.capture_limit,
        co_powers=args.co_powers,
    )
    if args.initial_funds is not None or args.initial_funds_slots is not None:
        if args.initial_funds is None:
            raise PlayError("--initial-funds-slots requires --initial-funds")
        grant_slots = args.initial_funds_slots or slots_for(player_count)
        data["rules"]["initial_funds"] = {
            "amount": args.initial_funds,
            "slots": [slot.value for slot in grant_slots],
        }
    return validate_configuration(MatchConfiguration.model_validate(data))


def default_model() -> str | None:
    provider = Path(os.environ.get("PI_CODING_AGENT_DIR", Path.home() / ".pi/agent"))
    try:
        data = json.loads((provider / "settings.json").read_text())
    except OSError, ValueError:
        return None
    if not isinstance(data, dict):
        return None
    model, name = data.get("defaultModel"), data.get("defaultProvider")
    return f"{name}/{model}" if isinstance(name, str) and isinstance(model, str) else None


def bind_local(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
    except OSError:
        sock.close()
        raise PlayError(f"Local port {port} is unavailable; choose another port") from None
    return sock


def private_file(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as output:
        output.write(text)
        output.flush()
        os.fsync(output.fileno())


async def provision(
    client: AsyncAW2Client,
    config: MatchConfiguration,
    base_url: str,
    *,
    before_start: Callable[[UUID, dict[PlayerSlot, str]], None] | None = None,
) -> tuple[UUID, dict[PlayerSlot, str]]:
    summary = await client.create_match(config)
    credentials = {}
    joinable = (
        PlayerSlot(player.slot) for player in config.players if player.control == "external"
    )
    for slot in joinable:
        invitation, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        await client.invite(summary.match_id, slot, SecretStr(invitation))
        async with AsyncAW2Client(base_url, credential=token) as player:
            joined = await player.join(
                summary.match_id, slot, SecretStr(invitation), f"Player {slot.value[-1]}"
            )
        summary = joined.match
        credentials[slot] = token
    if before_start is not None:
        before_start(summary.match_id, credentials)
    receipt = await client.start(summary.match_id, summary.revision)
    result = await client.wait_for_command(summary.match_id, receipt.command_id, timeout=120)
    if result.status is not CommandStatus.COMPLETED:
        raise PlayError(f"Match startup {result.status.value}; inspect the private run directory")
    return summary.match_id, credentials


async def stop_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGTERM)
            else:
                process.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), 5)
        except TimeoutError:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
            await process.wait()


@dataclass
class TurnBudget:
    limit: int
    started: int = 0
    completed: int = 0
    cost: InferenceCost = field(default_factory=InferenceCost)
    log_offset: int = 0


FIRST_TURN_INSTRUCTION = (
    "Read your assigned match and play exactly this turn. Choose gameplay actions "
    "yourself. After successfully ending this turn, stop and return immediately; do "
    "not wait for the next turn in this invocation. Stop on a finished or "
    "recovery-required match."
)
UNCOMMITTED_TURN_INSTRUCTION = (
    "This turn is still open and nothing from your previous attempt committed, so the "
    "board is at its last committed state. Reread the authoritative match state, take a "
    "different legal action or end your turn, then stop and return immediately. Stop only "
    "on a finished, closed, or recovery-required match."
)
COMMITTED_TURN_INSTRUCTION = (
    "This turn is still open after a committed action. Reread the authoritative match "
    "state, end your turn or take another legal action, then stop and return immediately. "
    "Stop only on a finished, closed, or recovery-required match."
)
AI_COMMAND_SETTLE_TIMEOUT = 30.0


async def read_after_ai_attempt(
    player: AsyncAW2Client, match_id: UUID, *, day: int | None, slot: int
) -> StateResponse:
    """Allow the next player's command to run while the AI host exits."""
    async with asyncio.timeout(AI_COMMAND_SETTLE_TIMEOUT):
        while True:
            state = await player.state(match_id)
            if state.settled:
                return state
            # During execution this is still the last committed board, so it
            # already records any completed handoff to a different turn.
            battle = state.observation.game_state.battle.value if state.observation else None
            if battle is not None and (battle.day, battle.active_player_slot) != (day, slot):
                return state
            await asyncio.sleep(0.2)


async def ai_player(
    *,
    slot: PlayerSlot,
    token: str,
    match_id: UUID,
    base_url: str,
    run_dir: Path,
    model: str,
    executable: str,
    thinking: str,
    timeout: float,
    budget: TurnBudget,
    stop: asyncio.Event,
    attempts: int = 3,
    log_mode: LogMode | None = None,
    mcp_profile: BriefFormat = "compact",
    render_initial_brief: Callable[[StateResponse, TurnBrief], str] | None = None,
    on_ai_cost: Callable[[PlayerSlot, InferenceCost], None] | None = None,
    on_ai_timing: Callable[[PlayerSlot, TurnMetrics], None] | None = None,
    host_root: Path | None = None,
    prompt_suffix: str = "",
    sandbox: PiSandbox | None = None,
) -> None:
    if attempts < 1:
        raise ValueError("AI turn attempts must be at least 1")
    directory = run_dir / slot.value
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    host_directory = host_root / slot.value if host_root is not None else directory
    if sandbox is not None:
        host_directory /= "sandbox"
    prompt = files("aw2_lab").joinpath("ai_prompt.md").read_text()
    if prompt_suffix:
        prompt += "\n\n" + prompt_suffix
    host_command, env = prepare_pi(
        host_directory,
        url=base_url + "/mcp/",
        token=token,
        match_id=match_id,
        slot=slot,
        executable=executable,
        model=model,
        prompt=prompt,
        thinking=thinking,
        mcp_profile=mcp_profile,
        sandboxed=sandbox is not None,
    )
    base_command = [
        *host_command,
        "--print",
        "--mode",
        "json",
        "--session-id",
        str(match_id),
    ]
    settled_cost = InferenceCost()

    def report_cost(cost: InferenceCost, finished: bool) -> None:
        assert on_ai_cost is not None
        current = InferenceCost(incomplete=not finished)
        current.add(settled_cost)
        current.add(cost)
        if finished:
            settled_cost.add(cost)
        on_ai_cost(slot, current)

    def report_timing(metrics: TurnMetrics) -> None:
        assert on_ai_timing is not None
        on_ai_timing(slot, metrics)

    async with AsyncAW2Client(base_url, credential=token) as player:
        while not stop.is_set():
            try:
                state = await player.wait_for_turn(match_id, slot, timeout=30)
            except WaitTimeout:
                continue
            if state.summary.lifecycle is MatchLifecycle.RECOVERY_REQUIRED:
                raise PlayError("Match requires recovery; saved state has been retained")
            if state.summary.lifecycle in {MatchLifecycle.FINISHED, MatchLifecycle.CLOSED}:
                return
            if stop.is_set():
                return
            if budget.limit and budget.started >= budget.limit:
                await stop.wait()
                return
            budget.started += 1
            battle = state.observation.game_state.battle.value if state.observation else None
            day = battle.day if battle else None
            own_slot = int(slot.value[-1])
            turn_number = budget.log_offset + budget.started
            log = directory / f"turn-{turn_number}.jsonl"
            committed = battle
            changed = False
            turn_label = (
                f"[AI {own_slot} · Day {day if day is not None else '?'} · Turn {turn_number}"
            )
            turn_prefix = f"{turn_label}]"
            if log_mode:
                turn_prefix = color_ai_log_prefix(turn_prefix, own_slot)
            with time_ai_turn(
                log_mode,
                turn_prefix,
                configured_model=model,
                token=token,
                match_cost=budget.cost,
                on_timing=report_timing if on_ai_timing is not None else None,
            ) as timing:
                for attempt in range(1, attempts + 1):
                    if attempt == 1:
                        instruction = FIRST_TURN_INSTRUCTION
                    elif changed:
                        instruction = COMMITTED_TURN_INSTRUCTION
                    else:
                        instruction = UNCOMMITTED_TURN_INSTRUCTION
                    brief = build_turn_brief(state, slot)
                    if attempt == 1 and render_initial_brief is not None:
                        rendered = render_initial_brief(state, brief)
                    elif mcp_profile == "compact":
                        rendered = compact_turn_brief(brief, state=state).model_dump_json(
                            exclude_none=True
                        )
                    else:
                        rendered = brief.model_dump_json()
                    instruction = f"{instruction}{TURN_BRIEF_MARKER}{rendered}"
                    print(
                        f"AI {slot.value}: playing turn {turn_number} "
                        f"(attempt {attempt}/{attempts}, private log: {log})",
                        flush=True,
                    )
                    prefix = f"{turn_label} · Attempt {attempt}/{attempts}]"
                    with log.open("xb" if attempt == 1 else "ab") as output:
                        async with follow_ai_log(
                            log,
                            offset=output.tell(),
                            mode=log_mode,
                            prefix=color_ai_log_prefix(prefix, own_slot) if log_mode else prefix,
                            token=token,
                            timing=timing,
                            on_cost=report_cost if on_ai_cost is not None else None,
                        ) as attempt_log:
                            try:
                                with (
                                    attempt_log.measure_process() if attempt_log else nullcontext()
                                ):
                                    async with (
                                        sandbox_relay(
                                            sandbox,
                                            mcp_url=base_url + "/mcp/",
                                            token=token,
                                            model=model,
                                        )
                                        if sandbox is not None
                                        else nullcontext()
                                    ) as relay:
                                        command = [*base_command, instruction]
                                        if sandbox is not None:
                                            assert relay is not None
                                            command = sandbox.command(
                                                command, host_directory, relay
                                            )
                                        process = None
                                        try:
                                            process = await asyncio.create_subprocess_exec(
                                                *command,
                                                env=env,
                                                cwd=host_directory,
                                                stdin=asyncio.subprocess.DEVNULL
                                                if sandbox is not None
                                                else None,
                                                stdout=output,
                                                stderr=output,
                                                start_new_session=True,
                                            )
                                            code = await asyncio.wait_for(process.wait(), timeout)
                                        finally:
                                            if process is not None:
                                                await stop_process(process)
                            except TimeoutError:
                                raise PlayError(f"AI turn timed out; inspect {log}") from None
                    if code:
                        raise PlayError(f"AI host exited with status {code}; inspect {log}")
                    try:
                        with timing.measure_state_check() if timing else nullcontext():
                            state = await read_after_ai_attempt(
                                player, match_id, day=day, slot=own_slot
                            )
                    except TimeoutError:
                        raise PlayError(
                            f"Match command did not settle after the AI returned; inspect {log}"
                        ) from None
                    observed = (
                        state.observation.game_state.battle.value if state.observation else None
                    )
                    if state.summary.lifecycle is MatchLifecycle.RECOVERY_REQUIRED:
                        raise PlayError(f"Match requires recovery after the AI turn; inspect {log}")
                    if (
                        state.summary.lifecycle is MatchLifecycle.PLAYABLE
                        and observed
                        and observed.day == day
                        and observed.active_player_slot == own_slot
                    ):
                        if attempt < attempts:
                            changed = observed != committed
                            committed = observed
                            reason = (
                                "a committed action left it open"
                                if changed
                                else "no action committed"
                            )
                            print(
                                f"AI {slot.value}: turn {turn_number} is still open after "
                                f"{reason}; continuing with the current state "
                                f"(attempt {attempt + 1}/{attempts})",
                                flush=True,
                            )
                            continue
                        raise PlayError(
                            f"AI returned without ending its turn after {attempts} attempts; "
                            f"inspect {log}"
                        )
                    break
            budget.completed += 1
            if budget.limit and budget.completed >= budget.limit:
                print(f"AI turn limit reached (--max-ai-turns={budget.limit}).", flush=True)
                stop.set()


async def wait_ready(base_url: str, task: asyncio.Task[None], timeout: float) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    async with httpx.AsyncClient(timeout=0.5, trust_env=False) as client:
        while asyncio.get_running_loop().time() < deadline:
            if task.done():
                raise PlayError(
                    "Local server stopped during startup; check the emulator diagnostic"
                )
            try:
                response = await client.get(base_url + "/health")
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
    raise PlayError("Timed out waiting for the local server/emulator")


def validate_runtime(args: argparse.Namespace) -> None:
    if not args.rom or not args.rom.expanduser().is_file():
        raise PlayError("Provide --rom or AW2_ROM_PATH pointing to your local ROM")
    validate_client_assets(args.client_dist)
    if args.save_profile and (
        not args.save_profile.expanduser().is_file()
        or args.save_profile.suffix.lower() not in {".sav", ".sps"}
    ):
        raise PlayError("Save profile must be an existing .sav or .sps file")


@contextmanager
def stop_on_signals(stop: asyncio.Event) -> Iterator[None]:
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    previous = {item: signal.getsignal(item) for item in signals}
    for item in signals:
        loop.add_signal_handler(item, stop.set)
    try:
        yield
    finally:
        for item in signals:
            loop.remove_signal_handler(item)
            signal.signal(item, previous[item])


async def wait_for_result(
    subscription: EventSubscription,
    on_match_event: Callable[[MatchEvent], None] | None,
    *,
    tolerate_recovery: bool = False,
) -> StateResponse:
    try:
        while True:
            event = (await subscription.next()).event
            if on_match_event is not None:
                on_match_event(event)
            if not isinstance(event, (SnapshotEvent, MatchUpdatedEvent)):
                continue
            state = event.payload
            if state.summary.lifecycle is MatchLifecycle.FINISHED:
                return state
            if state.summary.lifecycle in {MatchLifecycle.RECOVERY_REQUIRED, MatchLifecycle.CLOSED}:
                if (
                    tolerate_recovery
                    and state.summary.lifecycle is MatchLifecycle.RECOVERY_REQUIRED
                ):
                    # The operator may still restore and finish in this process.
                    continue
                raise PlayError(f"Match became {state.summary.lifecycle.value} without a result")
    except StopAsyncIteration:
        raise PlayError("Match event stream ended without a result") from None
    finally:
        subscription.close()


def _display_run_directory(root: Path) -> str:
    # Undecodable path bytes surface as surrogates, which JSON cannot
    # serialize; escape them for display while filesystem operations keep
    # using the original Path.
    return str(root).encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


async def announce_match_finished(
    controller: MatchController, match_id: UUID, root: Path, announced: asyncio.Event
) -> None:
    """Announce the private directory when a standalone run's match finishes.

    Standalone play keeps serving the post-match page after FINISHED, so the
    closing announcement cannot wait for process exit. Interrupted runs leave
    the flag unset and keep the exit-time fallback.
    """
    subscription = await controller.subscribe_events(match_id)
    try:
        await wait_for_result(subscription, None, tolerate_recovery=True)
    except PlayError:
        return
    announced.set()
    print(f"Private run directory: {_display_run_directory(root)}", flush=True)


async def run(
    args: argparse.Namespace,
    *,
    config: MatchConfiguration | None = None,
    stop: asyncio.Event | None = None,
    on_ready: Callable[[UUID], None] | None = None,
    on_result: Callable[[StateResponse], None] | None = None,
    on_ai_cost: Callable[[PlayerSlot, InferenceCost], None] | None = None,
    on_ai_timing: Callable[[PlayerSlot, TurnMetrics], None] | None = None,
    on_match_event: Callable[[MatchEvent], None] | None = None,
    expose_run_directory: bool = False,
) -> None:
    if stop is None:
        stop = asyncio.Event()
        with stop_on_signals(stop):
            await run(
                args,
                config=config,
                stop=stop,
                on_ready=on_ready,
                on_result=on_result,
                on_ai_cost=on_ai_cost,
                on_ai_timing=on_ai_timing,
                on_match_event=on_match_event,
                expose_run_directory=expose_run_directory,
            )
        return
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if stop.is_set():
        return
    validate_runtime(args)
    if args.max_ai_turns < 0:
        raise PlayError("--max-ai-turns must be nonnegative")
    resume_dir = getattr(args, "resume_dir", None)
    root = (
        (
            resume_dir
            or args.run_dir
            or Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
            / "aw2-lab/play"
            / str(uuid4())
        )
        .expanduser()
        .resolve()
    )
    requested_thinking = getattr(args, "thinking", None)
    with ExitStack() as stack:
        resumed = None
        if resume_dir is not None:
            if not root.is_dir():
                raise ResumeError("Select an existing private play run directory.")
            stack.enter_context(lock_play_run(root))
            resumed = load_play_run(root)
            args = resume_settings(args, resumed)
            config = configuration_from_controller(resumed.manifest.match.configuration)
            if resumed.metadata.host_settings is None:
                await reject_live_legacy_run(resumed)
        else:
            config = config or configuration(args)

        computer = tuple(
            PlayerSlot(player.slot) for player in config.players if player.control == "computer"
        )
        slots = ai_slots(args.mode, args.human_slot, len(config.players), computer)
        executable = shutil.which(args.pi_bin) if slots else None
        models = {
            slot: model
            for slot in slots
            if (
                model := getattr(args, f"model_{slot.value[-1]}", None)
                or args.model
                or (default_model() if resumed is None and not args.sandbox_pi else None)
            )
        }
        if slots and (not executable or len(models) != len(slots)):
            raise PlayError(
                "AI requires Pi and an available model for each seat; use --model or --model-N."
            )
        saved = resumed.metadata.host_settings if resumed is not None else None
        saved_seats = saved.seat_thinking if saved is not None else None
        sandbox = None
        seat_thinking: dict[PlayerSlot, Thinking] = {}
        if args.sandbox_pi and executable:
            # Per-seat levels let a mixed hosted/local run keep the hosted
            # seats at the requested or default level; local seats, which Pi
            # clamps to off, record off beside them instead of downgrading
            # the whole run. An explicitly requested non-off level still
            # fails loudly on a local seat before any storage happens. A
            # level inherited from the saved run is not an explicit request:
            # it resolves per seat, so a seat that became a sandboxed local
            # records off while the other seats keep the saved level.
            seat_thinking = resolve_seat_thinking(
                models, args.thinking, inherited=requested_thinking is None
            )
            sandbox = PiSandbox.load(executable, models.values())
            await sandbox.check_provider_auth()
            executable = str(sandbox.executable)
        elif slots:
            seat_thinking = {slot: args.thinking or DEFAULT_THINKING for slot in slots}
        if requested_thinking is None and saved is not None and saved_seats is not None:
            # Resume keeps the level each unchanged seat launched at instead of
            # re-deriving every seat from today's defaults. Seats whose model
            # was replaced keep the freshly resolved level, and a sandboxed
            # local seat keeps the policy level — Pi clamps local models to
            # off, so a pre-sandbox saved level for that seat must not record
            # a level that never runs. An explicit --thinking already won
            # precedence through resume_settings.
            seat_thinking = {
                slot: saved_seats[slot]
                if slot in saved_seats
                and saved.models.get(slot) == models.get(slot)
                and not (sandbox is not None and is_local_model(models[slot]))
                else seat_thinking[slot]
                for slot in slots
            }
        if resumed is None:
            try:
                root.mkdir(parents=True, mode=0o700)
            except FileExistsError:
                raise PlayError(
                    "Run directory already exists; choose a new directory to preserve existing games"
                ) from None
            stack.enter_context(lock_play_run(root))
        announced = asyncio.Event()
        try:
            await _serve_run(
                args,
                root,
                config,
                resumed,
                models,
                executable,
                stop,
                sandbox=sandbox,
                seat_thinking=seat_thinking,
                on_ready=on_ready,
                on_result=on_result,
                on_ai_cost=on_ai_cost,
                on_ai_timing=on_ai_timing,
                on_match_event=on_match_event,
                run_directory=_display_run_directory(root) if expose_run_directory else None,
                announced=announced,
            )
        finally:
            # The run directory stays private, but its location is safe to repeat
            # so checkpoints and credentials can be found after the run ends.
            if not announced.is_set():
                print(f"Private run directory: {_display_run_directory(root)}", flush=True)


def resume_settings(args: argparse.Namespace, run: SavedPlayRun) -> argparse.Namespace:
    saved = run.metadata.host_settings
    mode = run.metadata.mode
    if saved is not None and args.human_slot not in (None, saved.human_slot):
        raise ResumeError("Resume uses the original human seat for this run.")
    if saved is None and mode == "ai-vs-player" and args.human_slot is None:
        raise ResumeError("For an older mixed run, specify the original --human-slot.")
    human_slot = saved.human_slot if saved else args.human_slot or 1
    player_count = len(run.manifest.match.configuration.player_slots)
    if mode == "ai-vs-player" and human_slot > player_count:
        raise ResumeError("The saved map does not have the requested human seat.")
    values = vars(args) | {
        "mode": mode,
        "human_slot": human_slot,
        "emulator_mode": run.manifest.emulator_mode,
        "thinking": args.thinking or (saved.thinking if saved else None),
        "ai_mcp_profile": args.ai_mcp_profile or (saved.ai_mcp_profile if saved else "standard"),
        "sandbox_pi": bool(args.sandbox_pi or (saved and saved.sandbox_pi)),
        "ai_turn_timeout": args.ai_turn_timeout or (saved.ai_turn_timeout if saved else 600),
        "ai_turn_attempts": args.ai_turn_attempts or (saved.ai_turn_attempts if saved else 3),
    }
    if saved:
        for slot, model in saved.models.items():
            name = f"model_{slot.value[-1]}"
            values[name] = values[name] or args.model or model
    return argparse.Namespace(**values)


async def reject_live_legacy_run(run: SavedPlayRun) -> None:
    # Launchers predating the resume lock can still be serving the saved run.
    async with httpx.AsyncClient(timeout=1, trust_env=False) as client:
        try:
            response = await client.get(run.metadata.base_url + "/health")
            running = response.is_success and response.json() == {
                "status": "ok",
                "emulator": "running",
            }
        except httpx.HTTPError, ValueError:
            return
    if running:
        raise ResumeError("A play server is still running at the old address; stop it first.")


def bind_resume_port(port: int, used: tuple[int, ...]) -> socket.socket:
    if port in used:
        raise ResumeError(
            "Choose a fresh HTTP port so old clients cannot reconnect to this launch."
        )
    for _ in range(16):
        sock = bind_local(port)
        if sock.getsockname()[1] not in used:
            return sock
        sock.close()
    raise ResumeError("Cannot allocate a fresh local HTTP port.")


async def _serve_run(
    args: argparse.Namespace,
    root: Path,
    config: MatchConfiguration,
    resumed: SavedPlayRun | None,
    models: dict[PlayerSlot, str],
    executable: str | None,
    stop: asyncio.Event,
    *,
    sandbox: PiSandbox | None = None,
    seat_thinking: dict[PlayerSlot, Thinking],
    on_ready: Callable[[UUID], None] | None,
    on_result: Callable[[StateResponse], None] | None,
    on_ai_cost: Callable[[PlayerSlot, InferenceCost], None] | None,
    on_ai_timing: Callable[[PlayerSlot, TurnMetrics], None] | None,
    on_match_event: Callable[[MatchEvent], None] | None,
    run_directory: str | None = None,
    announced: asyncio.Event | None = None,
) -> None:
    host_settings = HostSettings(
        human_slot=args.human_slot,
        models=models,
        thinking=args.thinking,
        seat_thinking=seat_thinking,
        ai_mcp_profile=args.ai_mcp_profile,
        sandbox_pi=sandbox is not None,
        ai_turn_timeout=args.ai_turn_timeout,
        ai_turn_attempts=args.ai_turn_attempts,
    )

    http_socket = bind_resume_port(args.port, resumed.ports) if resumed else bind_local(args.port)
    try:
        with bind_local(args.bridge_port) as bridge_socket:
            bridge_port = bridge_socket.getsockname()[1]
        base_url = f"http://127.0.0.1:{http_socket.getsockname()[1]}"
        operator = resumed.operator if resumed else secrets.token_urlsafe(32)
        if not resumed:
            private_file(root / "operator", operator)
        print(f"Private run directory: {root}", flush=True)
        app = create_app(
            settings=EmulatorSettings(
                rom_path=args.rom.expanduser().resolve(),
                save_profile_path=args.save_profile.expanduser().resolve()
                if args.save_profile
                else None,
                mode=EmulatorMode(args.emulator_mode),
                bridge_port=bridge_port,
                headless_executable=args.mgba_headless,
                windowed_executable=args.mgba_windowed,
                suppress_emulator_output=True,
            ),
            storage_root=root / "storage",
            operator_secret_file=root / "operator",
            api_base_url=base_url,
            run_directory=run_directory,
        )
        configure_client(
            app, assets=args.client_dist.expanduser().resolve(), sprite_pack=args.sprite_pack
        )
        launch = LocalLaunch(app, base_url, operator, host_settings=host_settings)

        def report_ai_cost(slot: PlayerSlot, cost: InferenceCost) -> None:
            # Local clients poll the running estimates; embedded runs may also observe them.
            launch.record_ai_cost(slot, cost)
            if on_ai_cost is not None:
                on_ai_cost(slot, cost)

        server = LocalServer(
            uvicorn.Config(app, log_level="warning", access_log=False, timeout_graceful_shutdown=5)
        )
        server_task = asyncio.create_task(server.serve(sockets=[http_socket]))
        loop = asyncio.get_running_loop()
        tasks: list[asyncio.Task[None] | asyncio.Task[StateResponse]] = []
        failure: asyncio.Future[BaseException] = loop.create_future()

        def record_launch(match_id: UUID) -> None:
            metadata = RunMetadata(
                match_id=match_id,
                base_url=base_url,
                mode=args.mode,
                bridge_port=bridge_port,
                bridge_instance=app.state.emulator_launcher.instance_nonce,
                previous_ports=resumed.ports if resumed else (),
                host_settings=host_settings,
            )
            replace_private_file(root / "match.json", metadata.model_dump_json(indent=2) + "\n")

        def before_start(match_id: UUID, credentials: dict[PlayerSlot, str]) -> None:
            for slot, token in credentials.items():
                private_file(root / f"{slot.value}.token", token)
            record_launch(match_id)

        async def setup_match() -> tuple[UUID, dict[PlayerSlot, str]]:
            await wait_ready(base_url, server_task, args.startup_timeout)
            async with AsyncAW2Client(base_url, credential=operator) as client:
                if resumed is None:
                    return await provision(client, config, base_url, before_start=before_start)
                match_id = resumed.metadata.match_id
                state = await client.state(match_id)
                if (
                    state.summary.match_id != match_id
                    or state.summary.lifecycle is not MatchLifecycle.PLAYABLE
                    or not state.settled
                    or state.observation is None
                    or state.summary.revision <= resumed.manifest.match.revision
                ):
                    raise ResumeError("The server did not recover the run to a playable revision.")
                record_launch(match_id)
                return match_id, resumed.credentials

        stop_task = asyncio.create_task(stop.wait())
        setup_task = asyncio.create_task(setup_match())
        try:
            await asyncio.wait(
                (setup_task, stop_task, server_task), return_when=asyncio.FIRST_COMPLETED
            )
            if stop.is_set():
                return
            if server_task.done():
                raise PlayError(
                    "Local server stopped during startup; check the emulator diagnostic"
                )
            match_id, credentials = await setup_task
            if on_ready is not None:
                on_ready(match_id)
            launch.match_id = match_id
            views = {
                f"Player {slot.value[-1]}": launch.browser_url(token)
                for slot, token in credentials.items()
                if slot not in models
            }
            if args.mode == "ai-vs-ai":
                replace_private_file(root / "watch.token", launch.watch_token)
                views["Watch (read only)"] = launch.browser_url(launch.watch_token)
            replace_private_file(root / "views.json", json.dumps(views, indent=2) + "\n")
            computer_seats = ", ".join(
                player.slot for player in config.players if player.control == "computer"
            )
            seats = f"{args.mode}, {config.map_id}" + (
                f", computer seats: {computer_seats}" if computer_seats else ""
            )
            print(
                f"Match {match_id} ready: {seats}\nClient: {base_url}/client/\nPrivate launch links (one use, five minutes): {root / 'views.json'}\nPress Ctrl-C to stop owned processes; checkpoints are retained.",
                flush=True,
            )
            if not args.no_browser:
                for name, url in views.items():
                    if not webbrowser.open_new_tab(url):
                        print(
                            f"Could not open {name}; use its private link in views.json", flush=True
                        )
            budget = TurnBudget(
                args.max_ai_turns, log_offset=resumed.last_log_number if resumed else 0
            )
            host_root = root / "resumed-hosts" / str(uuid4()) if resumed else None

            def host_done(task: asyncio.Task[None]) -> None:
                if not task.cancelled() and task.exception() is not None and not failure.done():
                    error = task.exception()
                    assert error is not None
                    failure.set_result(error)

            result_task = None
            if on_result is not None or on_match_event is not None:
                subscription = await app.state.match_controller.subscribe_events(match_id)
                result_task = asyncio.create_task(wait_for_result(subscription, on_match_event))
                tasks.append(result_task)
            elif announced is not None:
                # Standalone runs keep serving after FINISHED; announce the
                # directory at the match boundary instead of process exit.
                tasks.append(
                    asyncio.create_task(
                        announce_match_finished(
                            app.state.match_controller, match_id, root, announced
                        )
                    )
                )
            for slot, model in models.items():
                assert executable
                task = asyncio.create_task(
                    ai_player(
                        slot=slot,
                        token=credentials[slot],
                        match_id=match_id,
                        base_url=base_url,
                        run_dir=root,
                        model=model,
                        executable=executable,
                        thinking=seat_thinking[slot],
                        timeout=args.ai_turn_timeout,
                        budget=budget,
                        stop=stop,
                        attempts=args.ai_turn_attempts,
                        log_mode=args.ai_log,
                        mcp_profile=args.ai_mcp_profile,
                        on_ai_cost=report_ai_cost,
                        on_ai_timing=on_ai_timing,
                        host_root=host_root,
                        sandbox=sandbox,
                    )
                )
                task.add_done_callback(host_done)
                tasks.append(task)
            waiters = (stop_task, server_task, failure)
            await asyncio.wait(
                (*waiters, result_task) if result_task is not None else waiters,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if result_task is not None and result_task.done():
                result = result_task.result()
                if on_result is not None:
                    on_result(result)
                return
            if (
                on_result is not None
                and not server_task.done()
                and (failure.done() or stop.is_set())
            ):
                # A terminal command may have committed just before a host exit or signal.
                try:
                    async with (
                        asyncio.timeout(2),
                        AsyncAW2Client(base_url, credential=operator) as operator_client,
                    ):
                        state = await operator_client.state(match_id)
                except SDKError, TimeoutError:
                    pass
                else:
                    if state.summary.lifecycle is MatchLifecycle.FINISHED:
                        on_result(state)
                        return
            if failure.done():
                raise failure.result()
            if server_task.done() and not stop.is_set():
                raise PlayError("Local server stopped unexpectedly")
        finally:
            setup_task.cancel()
            stop_task.cancel()
            await asyncio.gather(setup_task, stop_task, return_exceptions=True)
            for owned_task in tasks:
                owned_task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            app.state.match_controller.stop_event_streams()
            server.should_exit = True
            try:
                await asyncio.wait_for(asyncio.shield(server_task), 20)
            except TimeoutError:
                server_task.cancel()
                await asyncio.gather(server_task, return_exceptions=True)
    finally:
        http_socket.close()


def main(argv: list[str] | None = None) -> None:
    options = sys.argv[1:] if argv is None else argv
    resuming = options[:1] == ["resume"]
    cli = resume_parser() if resuming else parser()
    args = cli.parse_args(options[1:] if resuming else options)
    old_mask = os.umask(0o077)
    try:
        # Only the play command itself may name its private run directory.
        asyncio.run(run(args, expose_run_directory=True))
    except KeyboardInterrupt:
        pass
    except (PlayError, SDKError, OSError, ValueError, AuthorizationError, CheckpointError) as error:
        cli.exit(1, f"aw2-lab play: {error}\n")
    finally:
        os.umask(old_mask)
