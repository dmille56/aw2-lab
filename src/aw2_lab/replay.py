"""Read saved local matches without starting an emulator."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import struct
import webbrowser
import zlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import UUID

import uvicorn
from pydantic import TypeAdapter, ValidationError

from aw2_lab.api_contract import StateResponse, summary_from_controller
from aw2_lab.checkpoint import CheckpointError
from aw2_lab.checkpoint_store import CheckpointStore
from aw2_lab.command_journal import CommandJournalEntry, JournalEvent, JsonlCommandJournal
from aw2_lab.match_contract import (
    CheckpointManifest,
    CommandStatus,
    ContractModel,
    GameplayAction,
    MatchLifecycle,
    PlayerSlot,
    Revision,
)
from aw2_lab.match_observation import (
    ActionReadiness,
    IdentityStatus,
    MatchObservation,
    UnitIdentityObservation,
)
from aw2_lab.play import PlayError, bind_local, port_number, validate_client_assets
from aw2_lab.replay_thinking import (
    ReplayActionSource,
    ReplayAIUsage,
    ReplayThinkingLogs,
    index_thinking_logs,
    read_ai_usage,
)
from aw2_lab.state_decoder import decode_snapshot
from aw2_lab.state_model import ValueStatus
from aw2_lab.state_validation import BattleLayout, BattleMemorySnapshot, load_battle_layout

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# mGBA's GBASerializedState v11, as used by the pinned mGBA frontend.
_STATE_SIZE = 0x61000
_STATE_MAGIC = 0x0100000B
_IWRAM_OFFSET = 0x19000
_EWRAM_OFFSET = 0x21000
_ACTION: TypeAdapter[GameplayAction] = TypeAdapter(GameplayAction)
_SLOT = TypeAdapter(PlayerSlot)


class ReplayError(ValueError):
    """A saved-run problem that can be displayed in the viewer."""


class ReplayTurn(ContractModel):
    day: int | None
    player: int | None
    finished: bool
    has_thinking_log: bool = False


class ReplayStep(ContractModel):
    label: str
    revision: Revision
    has_board: bool
    turn_boundary: bool = False
    turn: ReplayTurn | None = None
    status: CommandStatus | None = None
    action: GameplayAction | None = None
    player_slot: PlayerSlot | None = None
    error: str | None = None
    action_thinking_id: UUID | None = None


class ReplayTimeline(ContractModel):
    match_id: UUID
    steps: tuple[ReplayStep, ...]
    warnings: tuple[str, ...] = ()
    ai_usage: ReplayAIUsage | None = None


@dataclass(frozen=True, slots=True)
class SavedReplay:
    timeline: ReplayTimeline
    store: CheckpointStore
    checkpoints: dict[int, UUID]
    layout: BattleLayout
    thinking_logs: ReplayThinkingLogs | None = None
    action_thinking: dict[UUID, ReplayActionSource] = field(default_factory=dict)

    def state(self, revision: int) -> StateResponse:
        manifest, state = self.store.load(self.checkpoints[revision])
        if manifest.match.match_id != self.timeline.match_id or manifest.match.revision != revision:
            raise ReplayError("The checkpoint does not match this recorded board revision.")
        if manifest.rom_sha256 != self.layout.profile.sha256:
            raise ReplayError("The checkpoint was recorded with a different ROM.")
        return _decode_state(manifest, state, self.layout)


def open_replay(root: Path, layout: BattleLayout) -> SavedReplay:
    try:
        metadata = json.loads((root / "match.json").read_text())
        match_id = UUID(metadata["match_id"])
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
        raise ReplayError(
            "Select a saved aw2-lab play run directory containing match.json."
        ) from error
    store = CheckpointStore(root / "storage" / "checkpoints")
    current = store.current()
    if current is None or current.match_id != match_id:
        raise ReplayError("This run does not have a committed checkpoint for its match.")

    journal = JsonlCommandJournal(root / "storage" / "commands.jsonl").inspect_entries()
    entries = [
        entry
        for entry in journal.entries
        if entry.match_id == match_id and entry.event is JournalEvent.TERMINAL
    ]
    checkpoints = {
        entry.resulting_revision: entry.checkpoint_id
        for entry in entries
        if entry.resulting_revision is not None
        and entry.resulting_revision <= current.revision
        and entry.checkpoint_id is not None
    }
    checkpoints[current.revision] = current.checkpoint_id
    # Ignore a terminal record for a newer commit if the run advanced while we opened it.
    steps = [
        step
        for entry in entries
        if entry.resulting_revision is None or entry.resulting_revision <= current.revision
        if (step := _step(entry, checkpoints)) is not None
    ]
    if not any(step.revision == current.revision and step.has_board for step in steps):
        steps.append(
            ReplayStep(
                label="Last saved position",
                revision=current.revision,
                has_board=True,
                turn_boundary=True,
            )
        )

    replay = SavedReplay(
        ReplayTimeline(
            match_id=match_id,
            steps=tuple(steps),
            warnings=tuple(error.message for error in journal.diagnostics),
        ),
        store,
        checkpoints,
        layout,
    )
    annotated = tuple(_with_turn(replay, step, current.revision) for step in steps)
    turn_slots = {
        step.revision: f"slot_{step.turn.player}"
        for step in annotated
        if step.turn is not None and not step.turn.finished and step.turn.player is not None
    }
    logs = index_thinking_logs(root, match_id, turn_slots)
    submitted_at = {entry.command_id: entry.accepted_revision for entry in entries}
    action_thinking = _action_thinking_sources(annotated, turn_slots, submitted_at, logs)
    return replace(
        replay,
        timeline=replay.timeline.model_copy(
            update={
                "ai_usage": read_ai_usage(root, match_id, metadata, turn_slots, current.revision),
                "steps": tuple(
                    step.model_copy(
                        update={
                            "turn": step.turn.model_copy(update={"has_thinking_log": True})
                            if step.turn is not None and step.revision in logs.paths
                            else step.turn,
                            "action_thinking_id": step.action_thinking_id
                            if step.action_thinking_id in action_thinking
                            else None,
                        }
                    )
                    for step in annotated
                ),
            }
        ),
        thinking_logs=logs,
        action_thinking=action_thinking,
    )


def _action_thinking_sources(
    steps: tuple[ReplayStep, ...],
    turn_slots: dict[int, str],
    submitted_at: dict[UUID, int],
    logs: ReplayThinkingLogs,
) -> dict[UUID, ReplayActionSource]:
    sources = {}
    for step in steps:
        command_id = step.action_thinking_id
        if command_id is None or step.action is None or step.player_slot is None:
            continue
        # End Turn displays the next player's board. Use the pre-action revision
        # and submitting slot to find the log for the player who issued it.
        start = max(
            (
                revision
                for revision, slot in turn_slots.items()
                if slot == step.player_slot and revision <= submitted_at[command_id]
            ),
            default=None,
        )
        if start is not None and start in logs.paths:
            sources[command_id] = ReplayActionSource(start, step.action.kind)
    return sources


def _with_turn(replay: SavedReplay, step: ReplayStep, latest: int) -> ReplayStep:
    if not step.has_board or not (
        step.turn_boundary or (step.revision == latest and step.status is CommandStatus.COMPLETED)
    ):
        return step
    try:
        position = replay.state(step.revision)
    except CheckpointError, ValueError:
        return step  # The viewer can still navigate the entry and show the board error.
    game = position.observation.game_state if position.observation else None
    battle = game.battle.value if game else None
    finished = position.summary.lifecycle is MatchLifecycle.FINISHED
    if not step.turn_boundary and not finished:
        return step
    return step.model_copy(
        update={
            "turn_boundary": True,
            "turn": ReplayTurn(
                day=battle.day if battle else game.versus_final_day if game else None,
                player=battle.active_player_slot if battle else None,
                finished=finished,
            ),
        }
    )


def _step(entry: CommandJournalEntry, checkpoints: dict[int, UUID]) -> ReplayStep | None:
    action = None
    slot = None
    if entry.operation_name == "gameplay":
        try:
            action = _ACTION.validate_python(entry.payload.get("action"))
            slot = _SLOT.validate_python(entry.payload.get("player_slot"))
        except ValidationError:
            pass
    elif entry.checkpoint_id is None:
        return None

    revision = entry.resulting_revision
    if entry.status is CommandStatus.REJECTED or revision is None:
        revision = (
            entry.expected_revision
            if entry.expected_revision is not None
            else entry.accepted_revision
        )
    labels = {"start_match": "Match start", "activate_match": "Match start"}
    return ReplayStep(
        label=labels.get(entry.operation_name, entry.operation_name.replace("_", " ").capitalize()),
        revision=revision,
        has_board=revision in checkpoints,
        turn_boundary=entry.status is CommandStatus.COMPLETED
        and (entry.operation_name in labels or (action is not None and action.kind == "end_turn")),
        status=entry.status,
        action=action,
        player_slot=slot,
        error=entry.error.message if entry.error else None,
        action_thinking_id=entry.command_id if action is not None else None,
    )


def _read_ram(state: bytes, frame: int, layout: BattleLayout) -> BattleMemorySnapshot:
    if state.startswith(_PNG_SIGNATURE):
        offset = len(_PNG_SIGNATURE)
        while offset + 12 <= len(state):
            size, kind = struct.unpack_from(">I4s", state, offset)
            start = offset + 8
            end = start + size
            if end + 4 > len(state) or kind == b"IEND":
                break
            if kind == b"gbAs":
                try:
                    decoder = zlib.decompressobj()
                    state = decoder.decompress(state[start:end], _STATE_SIZE + 1)
                except zlib.error as error:
                    raise ReplayError("The mGBA checkpoint has invalid compressed RAM.") from error
                if not decoder.eof or decoder.unused_data:
                    raise ReplayError("The mGBA checkpoint has incomplete or oversized RAM.")
                break
            offset = end + 4
        else:
            raise ReplayError("The mGBA checkpoint has a truncated PNG container.")

    if len(state) != _STATE_SIZE or struct.unpack_from("<I", state)[0] != _STATE_MAGIC:
        raise ReplayError("Unsupported mGBA checkpoint format for offline replay.")
    if (
        state[16:28] != layout.profile.title.encode()
        or state[28:32] != layout.profile.game_code.encode()
    ):
        raise ReplayError("The checkpoint header does not identify the supported AW2 cartridge.")
    return BattleMemorySnapshot(
        frame=frame,
        layout=layout,
        ewram=state[_EWRAM_OFFSET:],
        iwram=state[_IWRAM_OFFSET:_EWRAM_OFFSET],
    )


def _decode_state(
    manifest: CheckpointManifest, state: bytes, layout: BattleLayout
) -> StateResponse:
    summary = manifest.match
    if summary.lifecycle not in {MatchLifecycle.PLAYABLE, MatchLifecycle.FINISHED}:
        raise ReplayError("The checkpoint does not contain a settled match position.")
    game = decode_snapshot(
        _read_ram(state, manifest.last_frame, layout),
        versus=summary.configuration,
    )
    battle = game.battle.value
    identities = {slot.reference: slot for slot in manifest.identity_metadata.slots if slot.active}
    if summary.lifecycle is MatchLifecycle.PLAYABLE and battle is None:
        raise ReplayError("The saved checkpoint does not contain a decodable battle board.")
    available = game.battle.status is ValueStatus.AVAILABLE and battle is not None
    if battle is not None and {unit.reference: unit.unit_type for unit in battle.units} != {
        reference: slot.unit_type for reference, slot in identities.items()
    }:
        raise ReplayError("The saved unit identities do not match the battle board.")
    observation = MatchObservation(
        match_id=summary.match_id,
        revision=summary.revision,
        game_state=game,
        unit_identities=tuple(
            UnitIdentityObservation(unit.reference, str(unit.identity_id), unit.generation)
            for unit in identities.values()
        )
        if available
        else (),
        identity_status=IdentityStatus.AVAILABLE if available else IdentityStatus.UNAVAILABLE,
        identity_reasons=() if available else ("No battle units at the match result.",),
        action_readiness=ActionReadiness.BLOCKED,
        action_readiness_reasons=("Saved match replay is read only.",),
    )
    return StateResponse(
        summary=summary_from_controller(summary), settled=True, observation=observation
    )


def main(argv: list[str] | None = None) -> None:
    from aw2_lab.api.replay import create_replay_app

    parser = argparse.ArgumentParser(prog="aw2-lab replay", description=__doc__)
    parser.add_argument("run_dir", type=Path, help="private directory printed by aw2-lab play")
    parser.add_argument("--rom", type=Path, default=os.environ.get("AW2_ROM_PATH"))
    parser.add_argument(
        "--client-dist",
        type=Path,
        default=os.environ.get("AW2_CLIENT_DIST", "prototypes/client/dist"),
    )
    parser.add_argument("--sprite-pack", type=Path, default=os.environ.get("AW2_CLIENT_SPRITES"))
    parser.add_argument("--port", type=port_number, default=0)
    parser.add_argument("--no-browser", action="store_true", help="print the private replay link")
    args = parser.parse_args(argv)
    try:
        if args.rom is None:
            raise ReplayError("Set AW2_ROM_PATH or pass --rom for the AW2 decoder lookup tables.")
        assets = args.client_dist.expanduser().resolve()
        validate_client_assets(assets, replay=True)
        replay = open_replay(
            args.run_dir.expanduser().resolve(), load_battle_layout(args.rom.expanduser())
        )
        token = secrets.token_urlsafe(32)
        with bind_local(args.port) as sock:
            sock.listen()
            url = f"http://127.0.0.1:{sock.getsockname()[1]}/client/#replay={token}"

            @asynccontextmanager
            async def lifespan(_app: object) -> AsyncIterator[None]:
                print(f"Private replay link: {url}\nPress Ctrl-C to close the viewer.", flush=True)
                if not args.no_browser:
                    webbrowser.open_new_tab(url)
                yield

            app = create_replay_app(
                replay, token, assets=assets, sprite_pack=args.sprite_pack, lifespan=lifespan
            )
            uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False)).run(
                sockets=[sock]
            )
    except (OSError, ValueError, PlayError, CheckpointError) as error:
        parser.exit(1, f"aw2-lab replay: {error}\n")
