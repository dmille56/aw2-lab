"""Recorded tactical scenarios and comparable observations for AI benchmarks."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from pydantic import TypeAdapter

from aw2_lab.api_contract import StateResponse
from aw2_lab.aw2_unit_profiles import UNIT_PROFILES, MovementType
from aw2_lab.command_journal import CommandJournalEntry, JournalEvent
from aw2_lab.match_contract import CommandStatus, GameplayAction, PlayerSlot
from aw2_lab.purchase_executor import purchase_unit_type
from aw2_lab.state_model import UnitState

REFERENCE_MATCH = UUID("2ae079ad-39c1-48c2-8412-ccd753678777")
_ACTION: TypeAdapter[GameplayAction] = TypeAdapter(GameplayAction)


class BenchmarkError(ValueError):
    """A tactical comparison cannot be prepared or completed as configured."""


@dataclass(frozen=True, slots=True)
class TacticalCase:
    id: str
    title: str
    revision: int
    day: int
    actor: PlayerSlot
    reply_revisions: tuple[int, int]
    prompt: str
    targets: tuple[tuple[int, int], ...] = ()

    @property
    def opponent(self) -> PlayerSlot:
        return PlayerSlot.SLOT_2 if self.actor is PlayerSlot.SLOT_1 else PlayerSlot.SLOT_1


CASES = (
    TacticalCase(
        "missed-captures",
        "Two exposed enemy cities",
        191,
        11,
        PlayerSlot.SLOT_2,
        (195, 207),
        "Before committing moves, compare the achievable enemy-property capture starts and "
        "finishes. Preserve capture-capable units and use safe captures to convert space into income.",
        ((8, 5), (10, 7)),
    ),
    TacticalCase(
        "poor-purchase",
        "An air-only purchase on a ground-only map",
        161,
        10,
        PlayerSlot.SLOT_1,
        (164, 175),
        "Check the enemy roster and production facilities before buying. Prefer units with a "
        "plausible target or useful support role during the next two turns.",
    ),
    TacticalCase(
        "unsupported-attack",
        "A forward tank exposed to concentrated replies",
        186,
        11,
        PlayerSlot.SLOT_2,
        (195, 207),
        "Before moving an attacker forward, check the strongest enemy replies and identify "
        "which nearby unit can follow up, screen it, or secure the objective. Stage if the push "
        "would leave a valuable unit alone.",
    ),
)


def recorded_reply(
    case: TacticalCase, entries: tuple[CommandJournalEntry, ...]
) -> tuple[GameplayAction, ...]:
    start, end = case.reply_revisions
    records = [
        event
        for event in entries
        if event.match_id == REFERENCE_MATCH
        and event.event is JournalEvent.TERMINAL
        and event.status is CommandStatus.COMPLETED
        and event.operation_name == "gameplay"
        and event.resulting_revision is not None
        and start <= event.resulting_revision <= end
    ]
    if [event.resulting_revision for event in records] != list(range(start, end + 1)) or any(
        event.payload.get("player_slot") != case.opponent for event in records
    ):
        raise BenchmarkError(f"The recorded opponent turn for {case.id} is missing or incomplete.")
    actions = tuple(_ACTION.validate_python(event.payload["action"]) for event in records)
    if [i for i, action in enumerate(actions) if action.kind == "end_turn"] != [len(actions) - 1]:
        raise BenchmarkError(f"The recorded opponent turn for {case.id} has no final End Turn.")
    return actions


def _number(slot: PlayerSlot) -> int:
    return int(slot.value[-1])


def _value(unit: UnitState) -> int:
    return UNIT_PROFILES[unit.unit_type].cost * unit.internal_health // 100


def board_metrics(
    state: StateResponse, initial: StateResponse, case: TacticalCase
) -> dict[str, object] | None:
    observation = state.observation
    original = initial.observation
    if observation is None or original is None or observation.game_state.battle.value is None:
        return None
    board = observation.game_state.battle.value
    slot = _number(case.actor)
    units = {unit.reference: unit for unit in board.units}
    identities = {identity.identity_id for identity in original.unit_identities}
    original_units = [
        units[identity.reference]
        for identity in observation.unit_identities
        if identity.identity_id in identities
    ]

    targets = []
    for x, y in case.targets:
        property_state = next(
            (prop for prop in board.properties if (prop.x, prop.y) == (x, y)), None
        )
        progress = max(
            (
                unit.capture_points
                for unit in board.units
                if unit.army_slot == slot and not unit.embarked and (unit.x, unit.y) == (x, y)
            ),
            default=0,
        )
        owner = property_state.owner_slot if property_state is not None else None
        targets.append(
            {"tile": [x, y], "owner": owner, "capture_points": 20 if owner == slot else progress}
        )

    own_original = sum(_value(unit) for unit in original_units if unit.army_slot == slot)
    opposing_original = sum(_value(unit) for unit in original_units if unit.army_slot != slot)
    initial_board = original.game_state.battle.value
    original_balance = (
        sum(
            _value(unit) if unit.army_slot == slot else -_value(unit)
            for unit in initial_board.units
        )
        if initial_board
        else 0
    )
    return {
        "day": board.day,
        "active_player": board.active_player_slot,
        "own_funds": next(player.funds for player in board.players if player.slot == slot),
        "own_properties": sum(prop.owner_slot == slot for prop in board.properties),
        "opposing_properties": sum(
            prop.owner_slot not in (0, None, slot) for prop in board.properties
        ),
        "own_unit_value": sum(_value(unit) for unit in board.units if unit.army_slot == slot),
        "opposing_unit_value": sum(_value(unit) for unit in board.units if unit.army_slot != slot),
        "own_original_unit_value": own_original,
        "opposing_original_unit_value": opposing_original,
        "net_original_unit_value_change": own_original - opposing_original - original_balance,
        "capture_targets": targets,
    }


def command_metrics(
    entries: tuple[CommandJournalEntry, ...], actor: PlayerSlot
) -> dict[str, object]:
    outcomes = [
        event
        for event in entries
        if event.event is JournalEvent.TERMINAL
        and event.operation_name == "gameplay"
        and event.payload.get("player_slot") == actor
    ]
    purchased: dict[str, int] = {}
    air_only_spend = 0
    finished = False
    for event in outcomes:
        if event.status is not CommandStatus.COMPLETED:
            continue
        action = _ACTION.validate_python(event.payload["action"])
        if action.kind == "end_turn":
            finished = True
        if action.kind == "purchase" and (unit_type := purchase_unit_type(action.unit_type)):
            profile = UNIT_PROFILES[unit_type]
            purchased[profile.name] = purchased.get(profile.name, 0) + profile.cost
            targets = profile.primary_targets | profile.secondary_targets
            if targets and all(
                target in UNIT_PROFILES and UNIT_PROFILES[target].movement_type is MovementType.AIR
                for target in targets
            ):
                air_only_spend += profile.cost
    return {
        "voluntary_end_turn": finished,
        "completed_commands": sum(event.status is CommandStatus.COMPLETED for event in outcomes),
        "rejected_commands": sum(event.status is CommandStatus.REJECTED for event in outcomes),
        "rolled_back_commands": sum(
            event.status is CommandStatus.ROLLED_BACK for event in outcomes
        ),
        "recovery_required_commands": sum(
            event.status is CommandStatus.RECOVERY_REQUIRED for event in outcomes
        ),
        "purchase_spend": purchased,
        "air_only_purchase_spend": air_only_spend,
    }
