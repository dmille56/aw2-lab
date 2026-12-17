"""Compare AI prompt and tool variants against recorded tactical checkpoints."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import secrets
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from time import perf_counter
from uuid import UUID, uuid4

import uvicorn
from pydantic import SecretStr

from aw2_lab import play
from aw2_lab.ai_turn_log import InferenceCost
from aw2_lab.api.app import create_app
from aw2_lab.api_contract import (
    CreateMatchRequest,
    IssueInvitationRequest,
    JoinSlotRequest,
    StateResponse,
    configuration_from_controller,
)
from aw2_lab.authorization import AuthorizationError, AuthorizationService
from aw2_lab.benchmark_cases import (
    CASES,
    REFERENCE_MATCH,
    BenchmarkError,
    TacticalCase,
    board_metrics,
    command_metrics,
    recorded_reply,
)
from aw2_lab.checkpoint import CheckpointError
from aw2_lab.checkpoint_store import CheckpointStore
from aw2_lab.command_journal import JsonlCommandJournal
from aw2_lab.emulator import EmulatorMode, EmulatorSettings
from aw2_lab.match_contract import (
    CheckpointManifest,
    GameplayAction,
    MatchLifecycle,
    PlayerSlot,
)
from aw2_lab.pi_sandbox import LocalServer, PiSandbox, resolve_seat_thinking
from aw2_lab.play_resume import DEFAULT_THINKING, Thinking
from aw2_lab.replay import open_replay
from aw2_lab.sdk import AsyncAW2Client, SDKError
from aw2_lab.state_validation import load_battle_layout
from aw2_lab.turn_brief import BriefFormat


@dataclass(frozen=True, slots=True)
class Scenario:
    case: TacticalCase
    manifest: CheckpointManifest
    state: bytes
    initial: StateResponse
    reply: tuple[GameplayAction, ...]


@dataclass(frozen=True, slots=True)
class Variant:
    name: str
    profile: BriefFormat
    prompt_suffix: str = ""


def source_run(path: Path | None) -> Path:
    if path is not None:
        return path.expanduser().resolve()
    matches = []
    home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    for metadata in (home / "aw2-lab/play").glob("*/match.json"):
        try:
            if json.loads(metadata.read_bytes()).get("match_id") == str(REFERENCE_MATCH):
                matches.append(metadata.parent)
        except OSError, ValueError, AttributeError:
            continue
    if len(matches) != 1:
        raise BenchmarkError(
            "Pass --source-run with the private December 1 Little Island match directory."
        )
    return matches[0]


def load_scenarios(root: Path, rom: Path, selected: set[str]) -> tuple[Scenario, ...]:
    replay = open_replay(root, load_battle_layout(rom))
    if replay.timeline.match_id != REFERENCE_MATCH:
        raise BenchmarkError("The built-in scenarios require the recorded December 1 match.")
    entries = JsonlCommandJournal(root / "storage" / "commands.jsonl").inspect_entries().entries
    scenarios = []
    for case in CASES:
        if selected and case.id not in selected:
            continue
        if case.revision not in replay.checkpoints:
            raise BenchmarkError(
                f"The source run is missing revision {case.revision} for {case.id}."
            )
        initial = replay.state(case.revision)
        board = initial.observation.game_state.battle.value if initial.observation else None
        if (
            board is None
            or initial.summary.lifecycle is not MatchLifecycle.PLAYABLE
            or board.day != case.day
            or board.active_player_slot != int(case.actor.value[-1])
        ):
            raise BenchmarkError(f"The saved board does not match {case.id}.")
        manifest, state = replay.store.load(replay.checkpoints[case.revision])
        scenarios.append(Scenario(case, manifest, state, initial, recorded_reply(case, entries)))
    return tuple(scenarios)


def describe(scenario: Scenario) -> dict[str, object]:
    return {
        "case": scenario.case.id,
        "title": scenario.case.title,
        "revision": scenario.case.revision,
        "map": scenario.initial.summary.configuration.map_id,
        "day": scenario.case.day,
        "actor": scenario.case.actor,
        "checkpoint_id": str(scenario.manifest.checkpoint_id),
        "checkpoint_sha256": scenario.manifest.state_artifact.sha256,
        "rom_sha256": scenario.manifest.rom_sha256,
        "emulator_build": scenario.manifest.emulator_build,
        "opponent_reply": [action.model_dump(mode="json") for action in scenario.reply],
    }


def variants(
    case: TacticalCase, profile: BriefFormat, candidate: str | None
) -> tuple[Variant, ...]:
    other_profile: BriefFormat = "standard" if profile == "compact" else "compact"
    return (
        Variant("baseline", profile),
        Variant("prompt", profile, candidate if candidate is not None else case.prompt),
        Variant("tools", other_profile),
    )


def prepare_trial(root: Path, scenario: Scenario) -> tuple[UUID, str, dict[PlayerSlot, str]]:
    """Seed a new match from the board bytes, with its own authorization and journal."""
    root.mkdir(mode=0o700)
    storage = root / "storage"
    operator = SecretStr(secrets.token_urlsafe(32))
    play.private_file(root / "operator", operator.get_secret_value())
    authorization = AuthorizationService(storage / "authorization.json", operator)
    principal = authorization.authenticate(operator)
    config = configuration_from_controller(scenario.manifest.match.configuration)
    summary = authorization.create_match(
        principal, CreateMatchRequest(request_id=uuid4(), configuration=config)
    )
    credentials = {}
    for slot in summary.configuration.player_slots:
        invitation = SecretStr(secrets.token_urlsafe(32))
        token = secrets.token_urlsafe(32)
        authorization.issue_invitation(
            principal,
            summary.match_id,
            slot,
            IssueInvitationRequest(request_id=uuid4(), invitation_token=invitation),
        )
        authorization.claim_slot(
            summary.match_id,
            slot,
            SecretStr(token),
            JoinSlotRequest(
                request_id=uuid4(),
                invitation_token=invitation,
                display_name=f"Player {slot.value[-1]}",
            ),
        )
        credentials[slot] = token
    summary = authorization.summaries()[0].model_copy(
        update={"revision": scenario.manifest.match.revision, "lifecycle": MatchLifecycle.PLAYABLE}
    )
    authorization.record_boundary(summary)
    checkpoint = scenario.manifest.model_copy(
        update={
            "match": summary,
            "checkpoint_id": uuid4(),
            "originating_command_id": None,
            "slot_credential_hashes": authorization.credential_hashes(summary.match_id),
        }
    )
    store = CheckpointStore(storage / "checkpoints")
    store.save(checkpoint, scenario.state)
    store.commit(checkpoint.checkpoint_id)
    return summary.match_id, operator.get_secret_value(), credentials


@asynccontextmanager
async def trial_server(
    root: Path, scenario: Scenario, rom: Path, args: argparse.Namespace
) -> AsyncIterator[str]:
    with play.bind_local(0) as listener:
        with play.bind_local(0) as bridge:
            bridge_port = bridge.getsockname()[1]
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = create_app(
            settings=EmulatorSettings(
                rom_path=rom,
                mode=EmulatorMode(scenario.manifest.emulator_mode),
                bridge_port=bridge_port,
                headless_executable=args.mgba_headless,
                windowed_executable=args.mgba_windowed,
                suppress_emulator_output=True,
            ),
            storage_root=root / "storage",
            operator_secret_file=root / "operator",
            api_base_url=url,
        )
        server = LocalServer(uvicorn.Config(app, access_log=False, log_level="warning"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            await play.wait_ready(url, task, 60)
            yield url
        finally:
            app.state.match_controller.stop_event_streams()
            server.should_exit = True
            try:
                await asyncio.wait_for(asyncio.shield(task), 15)
            except TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def run_reply(
    player: AsyncAW2Client, match_id: UUID, scenario: Scenario, state: StateResponse
) -> tuple[StateResponse, list[dict[str, str]]]:
    """Attempt each recorded reply once, including the recorded End Turn."""
    results = []
    for action in scenario.reply:
        observation = state.observation
        board = observation.game_state.battle.value if observation else None
        if (
            not state.settled
            or state.summary.lifecycle is not MatchLifecycle.PLAYABLE
            or board is None
            or board.active_player_slot != int(scenario.case.opponent.value[-1])
        ):
            break
        receipt = await player.submit(match_id, state.summary.revision, action)
        result = await player.wait_for_command(match_id, receipt.command_id, timeout=60)
        row = {"action": action.kind, "status": result.status.value}
        if result.error:
            row["error"] = result.error.code.value
        results.append(row)
        state = await player.state(match_id)
    return state, results


def observed_models(path: Path) -> list[str]:
    models = set()
    if not path.is_file():
        return []
    with path.open("rb") as log:
        for line in log:
            try:
                event = json.loads(line)
            except ValueError, RecursionError:
                continue
            if not isinstance(event, dict) or event.get("type") != "message_end":
                continue
            message = event.get("message")
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            provider, model = message.get("provider"), message.get("model")
            if isinstance(provider, str) and provider and isinstance(model, str) and model:
                models.add(f"{provider}/{model}")
    return sorted(models)


async def run_trial(
    root: Path,
    scenario: Scenario,
    model: str,
    variant: Variant,
    executable: str,
    rom: Path,
    args: argparse.Namespace,
    *,
    thinking: str,
    sandbox: PiSandbox | None = None,
) -> dict[str, object]:
    match_id, token, credentials = prepare_trial(root, scenario)
    slot = scenario.case.actor
    async with (
        trial_server(root, scenario, rom, args) as url,
        AsyncAW2Client(url, credential=token) as operator,
        AsyncAW2Client(url, credential=credentials[scenario.case.opponent]) as opponent,
    ):
        initial = await operator.state(match_id)
        if (
            initial.observation is None
            or scenario.initial.observation is None
            or initial.observation.game_state.battle
            != scenario.initial.observation.game_state.battle
            or initial.observation.unit_identities != scenario.initial.observation.unit_identities
        ):
            raise BenchmarkError(
                "Trial restoration did not reproduce the starting board and identities."
            )
        cost = InferenceCost()

        def record_cost(_slot: PlayerSlot, value: InferenceCost) -> None:
            nonlocal cost
            cost = value

        began = perf_counter()
        failure = None
        try:
            await play.ai_player(
                slot=slot,
                token=credentials[slot],
                match_id=match_id,
                base_url=url,
                run_dir=root,
                model=model,
                executable=executable,
                thinking=thinking,
                timeout=args.ai_turn_timeout,
                budget=play.TurnBudget(1),
                stop=asyncio.Event(),
                attempts=1,
                mcp_profile=variant.profile,
                prompt_suffix=variant.prompt_suffix,
                on_ai_cost=record_cost,
                sandbox=sandbox,
            )
        except (play.PlayError, SDKError) as error:
            failure = str(error).split(";", 1)[0]
        elapsed = round(perf_counter() - began, 3)
        handoff = await operator.state(match_id)
        journal = JsonlCommandJournal(root / "storage" / "commands.jsonl").inspect_entries()
        metrics = command_metrics(journal.entries, slot)
        after, replies = (
            await run_reply(opponent, match_id, scenario, handoff)
            if metrics["voluntary_end_turn"]
            else (handoff, [])
        )
        return {
            "trial_match_id": str(match_id),
            "reported_models": observed_models(root / slot.value / "turn-1.jsonl"),
            "latency_seconds": elapsed,
            "inference_cost": {
                "usd": str(cost.usd) if cost.reported else None,
                "partial": cost.reported and cost.incomplete,
            },
            "error": failure,
            **metrics,
            "before": board_metrics(initial, initial, scenario.case),
            "after_ai": board_metrics(handoff, initial, scenario.case),
            "after_reply": board_metrics(after, initial, scenario.case) if replies else None,
            "after_ai_lifecycle": handoff.summary.lifecycle,
            "after_reply_lifecycle": after.summary.lifecycle if replies else None,
            "reply_results": replies,
        }


async def compare(
    output: Path,
    scenarios: tuple[Scenario, ...],
    candidate: str | None,
    executable: str,
    rom: Path,
    args: argparse.Namespace,
    seat_thinking: dict[str, Thinking],
    *,
    sandbox: PiSandbox | None = None,
) -> None:
    if sandbox is not None:
        await sandbox.check_provider_auth()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    sequence = 0
    output.mkdir(parents=True, mode=0o700)
    plan = {
        "source_match_id": str(REFERENCE_MATCH),
        "base_prompt_sha256": hashlib.sha256(
            files("aw2_lab").joinpath("ai_prompt.md").read_bytes()
        ).hexdigest(),
        "models": args.model,
        # Per-seat effective levels: a sandboxed local model records off while
        # hosted models keep the requested level or the launcher default.
        "seat_thinking": seat_thinking,
        "sandbox_pi": sandbox is not None,
        "repeats": args.repeats,
        "timeout_seconds": args.ai_turn_timeout,
        "scenarios": [
            describe(scenario)
            | {
                "variants": [
                    {
                        "name": variant.name,
                        "profile": variant.profile,
                        "prompt_suffix": variant.prompt_suffix,
                    }
                    for variant in variants(scenario.case, args.profile, candidate)
                ]
            }
            for scenario in scenarios
        ],
    }
    play.private_file(output / "plan.json", json.dumps(plan, indent=2) + "\n")
    print(f"Private benchmark directory: {output}", flush=True)
    with (output / "results.jsonl").open("x", encoding="utf-8") as report:
        for scenario in scenarios:
            comparison = variants(scenario.case, args.profile, candidate)
            for model in dict.fromkeys(args.model):
                for repeat in range(1, args.repeats + 1):
                    offset = (repeat - 1) % len(comparison)
                    for variant in comparison[offset:] + comparison[:offset]:
                        sequence += 1
                        name = f"trial-{sequence:03}"
                        result = await run_trial(
                            output / name,
                            scenario,
                            model,
                            variant,
                            executable,
                            rom,
                            args,
                            thinking=seat_thinking[model],
                            sandbox=sandbox,
                        )
                        row = {
                            "trial": name,
                            "case": scenario.case.id,
                            "model": model,
                            "variant": variant.name,
                            "repeat": repeat,
                            "thinking": seat_thinking[model],
                            **result,
                        }
                        report.write(json.dumps(row) + "\n")
                        report.flush()
                        os.fsync(report.fileno())
                        print(
                            f"{scenario.case.id} · {model} · {variant.name} · repeat {repeat} · "
                            f"{result['latency_seconds']}s · {result['rejected_commands']} rejected",
                            flush=True,
                        )


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(prog="aw2-lab benchmark", description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list the recorded tactical cases")
    preview = sub.add_parser("plan", help="verify checkpoints and show the fixed opponent replies")
    run = sub.add_parser("run", help="run model comparisons through Pi using your provider account")
    for command in (preview, run):
        command.add_argument("--source-run", type=Path, help="private source match directory")
        command.add_argument("--rom", type=Path, default=os.environ.get("AW2_ROM_PATH"))
        command.add_argument("--case", action="append", choices=tuple(case.id for case in CASES))
    run.add_argument("--model", action="append", required=True, help="Pi model, repeatable")
    run.add_argument("--run-dir", type=Path, required=True, help="new private result directory")
    run.add_argument("--repeats", type=play.turn_attempts, default=2)
    run.add_argument("--profile", choices=("compact", "standard"), default="compact")
    run.add_argument(
        "--prompt-file", type=Path, help="replace the built-in candidate prompt suffix"
    )
    run.add_argument(
        "--thinking",
        choices=("off", "minimal", "low", "medium", "high", "xhigh", "max"),
        default=None,
        help=(
            "reasoning level for the benchmark; unset keeps the launcher default "
            "for hosted models while sandboxed local/MODEL models record off"
        ),
    )
    run.add_argument("--ai-turn-timeout", type=play.positive, default=600)
    run.add_argument("--pi-bin", default=os.environ.get("AW2_PI_BIN", "pi"))
    run.add_argument("--sandbox-pi", action="store_true", help="isolate Pi with Bubblewrap")
    run.add_argument("--mgba-headless")
    run.add_argument("--mgba-windowed")
    return cli


def main(argv: list[str] | None = None) -> None:
    cli = parser()
    args = cli.parse_args(argv)
    if args.command == "list":
        for case in CASES:
            print(f"{case.id} · revision {case.revision} · {case.title}")
        return
    try:
        if args.rom is None:
            raise BenchmarkError("Provide --rom or AW2_ROM_PATH for the supported AW2 ROM.")
        rom = args.rom.expanduser().resolve()
        scenarios = load_scenarios(source_run(args.source_run), rom, set(args.case or ()))
        if args.command == "plan":
            print(json.dumps([describe(scenario) for scenario in scenarios], indent=2))
            return
        executable = shutil.which(args.pi_bin)
        if executable is None:
            raise BenchmarkError("Pi is required to run the benchmark. Use --pi-bin to select it.")
        sandbox = None
        # Key every model to itself: resolve_seat_thinking reads each seat's
        # model string, and the per-seat levels let a sandboxed local model
        # record off while the hosted models beside it keep the requested or
        # default level.
        seats = {model: model for model in dict.fromkeys(args.model)}
        if args.sandbox_pi:
            seat_thinking = resolve_seat_thinking(seats, args.thinking)
            sandbox = PiSandbox.load(executable, args.model)
            executable = str(sandbox.executable)
        else:
            seat_thinking = {model: args.thinking or DEFAULT_THINKING for model in seats}
        candidate = args.prompt_file.expanduser().read_text().strip() if args.prompt_file else None
        if candidate == "":
            raise BenchmarkError("The candidate prompt file is empty.")
        old_mask = os.umask(0o077)
        try:
            asyncio.run(
                compare(
                    args.run_dir.expanduser().resolve(),
                    scenarios,
                    candidate,
                    executable,
                    rom,
                    args,
                    seat_thinking,
                    sandbox=sandbox,
                )
            )
        finally:
            os.umask(old_mask)
    except KeyboardInterrupt:
        cli.exit(130, "aw2-lab benchmark: interrupted; completed rows are retained.\n")
    except (
        ValueError,
        OSError,
        SDKError,
        play.PlayError,
        CheckpointError,
        AuthorizationError,
    ) as error:
        cli.exit(1, f"aw2-lab benchmark: {error}\n")
