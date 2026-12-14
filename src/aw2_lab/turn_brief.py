"""Player-specific planning data from one committed match observation."""

from collections.abc import Collection, Iterator
from dataclasses import replace
from heapq import heappop, heappush
from typing import Literal

from pydantic import BaseModel

from aw2_lab.api_contract import StateResponse
from aw2_lab.aw2_rules_data import TERRAIN_NAMES
from aw2_lab.aw2_unit_profiles import (
    UNIT_PROFILES,
    MovementType,
    RuleContext,
    movement_cost,
    observed_rule_context,
)
from aw2_lab.capture_rules import (
    CAPTURABLE_TERRAINS,
    CAPTURE_POINTS_REQUIRED,
    CAPTURE_UNIT_TYPES,
    capture_finishes,
)
from aw2_lab.co_power_brief import PowerBrief, build_power_brief
from aw2_lab.combat_forecast import CombatForecast, DamageRange, displayed_hp
from aw2_lab.match_contract import ContractModel, Coordinate, MatchLifecycle, PlayerSlot, Revision
from aw2_lab.match_observation import ActionReadiness, IdentityStatus, has_unsettled_map_cursor
from aw2_lab.production_rules import PRODUCTION_BY_TERRAIN
from aw2_lab.rom_profile import AW2_US_REVISION_0
from aw2_lab.state_model import BattleState, PropertyState, UnitState, ValueStatus, Weather
from aw2_lab.transport_rules import can_carry, free_capacity

TargetClass = Literal["ground", "air", "naval"]
ReinforcementReason = Literal["advance_to_property", "support_ally", "clear_production"]


class BriefUnit(ContractModel):
    unit_id: str
    unit_type: str
    tile: Coordinate
    hp: int


class AffordableUnit(ContractModel):
    unit_type: str
    cost: int


class EmptyFacility(ContractModel):
    tile: Coordinate
    facility: str
    affordable_units: tuple[AffordableUnit, ...]


class ReachableTile(ContractModel):
    tile: Coordinate
    path: tuple[Coordinate, ...]
    can_capture: bool


class CaptureOpportunity(ContractModel):
    unit_id: str
    tile: Coordinate
    path: tuple[Coordinate, ...]
    owner_slot: int
    points_captured: int
    finishes_this_turn: bool | None
    enemy_unit_ids: tuple[str, ...]


class PropertyOwnership(ContractModel):
    tile: Coordinate
    owner_slot: int
    terrain_class: str
    capture_points: int | None = None


class ReinforcementOption(ContractModel):
    unit_id: str
    destination: Coordinate
    path: tuple[Coordinate, ...]
    reason: ReinforcementReason
    objective: Coordinate
    enemy_unit_ids: tuple[str, ...]


class DamageForecast(ContractModel):
    dealt: DamageRange
    counterfire: DamageRange | None


class AttackOption(ContractModel):
    target_unit_id: str
    target: Coordinate
    firing_tile: Coordinate
    counterfire_possible: bool
    damage: DamageForecast | None = None


class CaptureInterruption(ContractModel):
    unit_id: str
    firing_tile: Coordinate
    dealt: DamageRange
    outcome: Literal["guaranteed", "possible"]


class EnemyCaptureThreat(ContractModel):
    unit_id: str
    tile: Coordinate
    owner_slot: int
    points_captured: int
    interrupting_attacks: tuple[CaptureInterruption, ...]


class AttackTrade(ContractModel):
    unit_id: str
    dealt: DamageRange
    counterfire: DamageRange


class AttackComparison(ContractModel):
    target_unit_id: str
    firing_tile: Coordinate
    favored: AttackTrade
    alternative: AttackTrade


class EnemyReply(ContractModel):
    destination: Coordinate
    enemy_unit_ids: tuple[str, ...]


class LoadOption(ContractModel):
    transport_id: str
    path: tuple[Coordinate, ...]


class UnloadOption(ContractModel):
    unit_id: str
    carrier_tile: Coordinate
    drop_tiles: tuple[Coordinate, ...]


class UnloadThreat(ContractModel):
    carrier_tile: Coordinate
    drop_tile: Coordinate
    enemy_unit_ids: tuple[str, ...]


class TurnBrief(ContractModel):
    player_slot: PlayerSlot
    revision: Revision
    lifecycle: MatchLifecycle
    turn_ready: bool = False
    cursor_recovery_available: bool = False
    day: int | None = None
    funds: int | None = None
    co_power: PowerBrief | None = None
    ready_units: tuple[BriefUnit, ...] = ()
    opposing_targets: tuple[BriefUnit, ...] = ()
    empty_facilities: tuple[EmptyFacility, ...] = ()
    purchase_targets: dict[str, tuple[TargetClass, ...]] | None = None
    enemy_air_units: int | None = None
    enemy_airports: int | None = None
    capture_opportunities: tuple[CaptureOpportunity, ...] | None = None
    property_ownership: tuple[PropertyOwnership, ...] | None = None
    enemy_capture_threats: tuple[EnemyCaptureThreat, ...] | None = None
    reinforcement_options: tuple[ReinforcementOption, ...] | None = None
    attack_comparisons: tuple[AttackComparison, ...] | None = None
    movement_unit_id: str | None = None
    reachable_tiles: tuple[ReachableTile, ...] | None = None
    attack_options: tuple[AttackOption, ...] | None = None
    repair_tiles: tuple[Coordinate, ...] | None = None
    load_options: tuple[LoadOption, ...] | None = None
    unload_options: tuple[UnloadOption, ...] | None = None
    unload_threats: tuple[UnloadThreat, ...] | None = None
    enemy_replies: tuple[EnemyReply, ...] | None = None


BriefFormat = Literal["standard", "compact"]
TilePair = tuple[int, int]
ReplyPosition = tuple[TilePair, TilePair | None]
UnitRow = tuple[str, str, TilePair, int]
PurchaseRow = tuple[str, int]
MovementRow = tuple[TilePair, tuple[TilePair, ...], bool]
CaptureRow = tuple[str, TilePair, tuple[TilePair, ...], int, int, bool | None, tuple[str, ...]]
OwnershipRow = tuple[TilePair, int, str] | tuple[TilePair, int, str, int]
InterruptionRow = tuple[str, TilePair, DamageRange, Literal["guaranteed", "possible"]]
EnemyCaptureRow = tuple[str, TilePair, int, int, tuple[InterruptionRow, ...]]
ReinforcementRow = tuple[
    str, TilePair, tuple[TilePair, ...], ReinforcementReason, TilePair, tuple[str, ...]
]
DamageRow = tuple[str, TilePair, DamageRange, DamageRange | None]
TradeRow = tuple[str, DamageRange, DamageRange]
ComparisonRow = tuple[str, TilePair, TradeRow, TradeRow]

_CAPTURE_OPPORTUNITY_LIMIT = 4
_CAPTURE_INTERRUPTION_LIMIT = 4
_REINFORCEMENT_LIMIT = 4
_ATTACK_COMPARISON_LIMIT = 4

_TARGET_CLASSES: dict[MovementType, TargetClass] = {
    MovementType.FOOT: "ground",
    MovementType.MECH: "ground",
    MovementType.TREADS: "ground",
    MovementType.WHEELS: "ground",
    MovementType.AIR: "air",
    MovementType.SHIP: "naval",
    MovementType.LANDER: "naval",
}
_PURCHASE_TARGETS = {
    profile.name: tuple(
        sorted(
            {
                _TARGET_CLASSES[UNIT_PROFILES[target].movement_type]
                for target in profile.primary_targets | profile.secondary_targets
                if target in UNIT_PROFILES  # Submerged targets also have a surfaced entry.
            }
        )
    )
    for profile in UNIT_PROFILES.values()
}


class FacilityGroup(BaseModel):
    facility: str
    tiles: tuple[TilePair, ...]
    affordable_units: tuple[PurchaseRow, ...]


class CaptureProgress(BaseModel):
    unit_id: str
    tile: TilePair
    points_captured: int
    finishes_this_turn: bool | None = None


class CompactTurnBrief(ContractModel):
    format: Literal["compact"] = "compact"
    player_slot: PlayerSlot
    revision: Revision
    lifecycle: MatchLifecycle
    turn_ready: bool
    cursor_recovery_available: bool
    day: int | None = None
    funds: int | None = None
    co_power: PowerBrief | None = None
    ready_units: tuple[UnitRow, ...]
    opposing_targets: tuple[UnitRow, ...]
    empty_facilities: tuple[FacilityGroup, ...]
    purchase_targets: dict[str, tuple[TargetClass, ...]] | None = None
    enemy_air_units: int | None = None
    enemy_airports: int | None = None
    capture_opportunities: tuple[CaptureRow, ...] | None = None
    enemy_capture_threats: tuple[EnemyCaptureRow, ...] | None = None
    reinforcement_options: tuple[ReinforcementRow, ...] | None = None
    attack_comparisons: tuple[ComparisonRow, ...] | None = None
    movement_unit_id: str | None = None
    reachable_tiles: tuple[MovementRow, ...] | None = None
    property_ownership: tuple[OwnershipRow, ...] | None = None
    capture_in_progress: tuple[CaptureProgress, ...] | None = None
    repair_tiles: tuple[TilePair, ...] | None = None
    load_options: tuple[tuple[str, tuple[TilePair, ...]], ...] | None = None
    unload_options: tuple[tuple[str, TilePair, tuple[TilePair, ...]], ...] | None = None
    unload_threats: tuple[tuple[TilePair, TilePair, tuple[str, ...]], ...] | None = None
    attack_options: tuple[tuple[str, TilePair, TilePair, bool], ...] | None = None
    attack_damage: tuple[DamageRow, ...] | None = None
    enemy_replies: tuple[tuple[TilePair, tuple[str, ...]], ...] | None = None


def _property_ownership(battle: BattleState, slot: int) -> tuple[PropertyOwnership, ...]:
    """List every property with its owner and any own-slot capture points on it."""
    progress: dict[TilePair, int] = {}
    for unit in battle.units:
        if (
            unit.army_slot == slot
            and not unit.embarked
            and unit.unit_type in CAPTURE_UNIT_TYPES
            and 0 < unit.capture_points < CAPTURE_POINTS_REQUIRED
        ):
            tile = (unit.x, unit.y)
            progress[tile] = max(progress.get(tile, 0), unit.capture_points)
    return tuple(
        PropertyOwnership(
            tile=Coordinate(x=prop.x, y=prop.y),
            owner_slot=prop.owner_slot,
            terrain_class=TERRAIN_NAMES.get(prop.terrain_class, f"Terrain {prop.terrain_class}"),
            capture_points=progress.get((prop.x, prop.y)),
        )
        for prop in battle.properties
    )


def _capture_progress(state: StateResponse, brief: TurnBrief) -> tuple[CaptureProgress, ...]:
    observation = state.observation
    if (
        not brief.turn_ready
        or not state.settled
        or state.summary.revision != brief.revision
        or observation is None
    ):
        return ()
    battle = observation.game_state.battle.value
    slot = int(brief.player_slot.value[-1])
    if battle is None or battle.active_player_slot != slot:
        return ()
    player = next((player for player in battle.players if player.slot == slot), None)
    if player is None:
        return ()
    allied_slots = {ally.slot for ally in battle.players if ally.team_id == player.team_id}
    properties = {
        (prop.x, prop.y): prop.terrain_class
        for prop in battle.properties
        if prop.terrain_class in CAPTURABLE_TERRAINS and prop.owner_slot not in allied_slots
    }
    context = observed_rule_context(battle, slot)
    ready_by_tile = {(unit.tile.x, unit.tile.y): unit for unit in brief.ready_units}
    entries = []
    for unit in battle.units:
        if (
            unit.army_slot != slot
            or unit.used_this_turn
            or unit.embarked
            or unit.unit_type not in CAPTURE_UNIT_TYPES
            or not 0 < unit.capture_points < CAPTURE_POINTS_REQUIRED
        ):
            continue
        tile = unit.x, unit.y
        ready = ready_by_tile.get(tile)
        terrain = properties.get(tile)
        if ready is not None and terrain is not None:
            entries.append(
                CaptureProgress(
                    unit_id=ready.unit_id,
                    tile=tile,
                    points_captured=unit.capture_points,
                    finishes_this_turn=capture_finishes(
                        points=unit.capture_points,
                        hp=ready.hp,
                        terrain_class=terrain,
                        context=context,
                    ),
                )
            )
    return tuple(entries)


def compact_turn_brief(brief: TurnBrief, *, state: StateResponse | None = None) -> CompactTurnBrief:
    def tile_pair(tile: Coordinate) -> TilePair:
        return tile.x, tile.y

    def unit_row(unit: BriefUnit) -> UnitRow:
        return unit.unit_id, unit.unit_type, tile_pair(unit.tile), unit.hp

    def trade_row(trade: AttackTrade) -> TradeRow:
        return trade.unit_id, trade.dealt, trade.counterfire

    def ownership_row(item: PropertyOwnership) -> OwnershipRow:
        base = (item.tile.x, item.tile.y), item.owner_slot, item.terrain_class
        if item.capture_points is None:
            return base
        return *base, item.capture_points

    facilities: dict[tuple[str, tuple[PurchaseRow, ...]], list[TilePair]] = {}
    for facility in brief.empty_facilities:
        menu = tuple((unit.unit_type, unit.cost) for unit in facility.affordable_units)
        facilities.setdefault((facility.facility, menu), []).append(tile_pair(facility.tile))
    damage = tuple(
        (option.target_unit_id, tile_pair(option.firing_tile), estimate.dealt, estimate.counterfire)
        for option in brief.attack_options or ()
        if (estimate := option.damage) is not None
    )

    return CompactTurnBrief(
        player_slot=brief.player_slot,
        revision=brief.revision,
        lifecycle=brief.lifecycle,
        turn_ready=brief.turn_ready,
        cursor_recovery_available=brief.cursor_recovery_available,
        day=brief.day,
        funds=brief.funds,
        co_power=brief.co_power,
        ready_units=tuple(map(unit_row, brief.ready_units)),
        opposing_targets=tuple(map(unit_row, brief.opposing_targets)),
        purchase_targets=brief.purchase_targets,
        enemy_air_units=brief.enemy_air_units,
        enemy_airports=brief.enemy_airports,
        capture_opportunities=tuple(
            (
                capture.unit_id,
                tile_pair(capture.tile),
                tuple(map(tile_pair, capture.path)),
                capture.owner_slot,
                capture.points_captured,
                capture.finishes_this_turn,
                capture.enemy_unit_ids,
            )
            for capture in brief.capture_opportunities or ()
        )
        or None,
        enemy_capture_threats=tuple(
            (
                threat.unit_id,
                tile_pair(threat.tile),
                threat.owner_slot,
                threat.points_captured,
                tuple(
                    (attack.unit_id, tile_pair(attack.firing_tile), attack.dealt, attack.outcome)
                    for attack in threat.interrupting_attacks
                ),
            )
            for threat in brief.enemy_capture_threats or ()
        )
        or None,
        reinforcement_options=tuple(
            (
                option.unit_id,
                tile_pair(option.destination),
                tuple(map(tile_pair, option.path)),
                option.reason,
                tile_pair(option.objective),
                option.enemy_unit_ids,
            )
            for option in brief.reinforcement_options or ()
        )
        or None,
        empty_facilities=tuple(
            FacilityGroup(facility=facility, tiles=tuple(tiles), affordable_units=menu)
            for (facility, menu), tiles in facilities.items()
        ),
        movement_unit_id=brief.movement_unit_id,
        repair_tiles=(
            tuple(map(tile_pair, brief.repair_tiles)) if brief.repair_tiles is not None else None
        ),
        load_options=(
            tuple(
                (option.transport_id, tuple(map(tile_pair, option.path)))
                for option in brief.load_options
            )
            if brief.load_options is not None
            else None
        ),
        unload_options=(
            tuple(
                (
                    option.unit_id,
                    tile_pair(option.carrier_tile),
                    tuple(map(tile_pair, option.drop_tiles)),
                )
                for option in brief.unload_options
            )
            if brief.unload_options is not None
            else None
        ),
        unload_threats=(
            tuple(
                (tile_pair(threat.carrier_tile), tile_pair(threat.drop_tile), threat.enemy_unit_ids)
                for threat in brief.unload_threats
            )
            if brief.unload_threats is not None
            else None
        ),
        attack_options=(
            tuple(
                (
                    option.target_unit_id,
                    tile_pair(option.target),
                    tile_pair(option.firing_tile),
                    option.counterfire_possible,
                )
                for option in brief.attack_options
            )
            if brief.attack_options is not None
            else None
        ),
        attack_damage=damage or None,
        attack_comparisons=tuple(
            (
                comparison.target_unit_id,
                tile_pair(comparison.firing_tile),
                trade_row(comparison.favored),
                trade_row(comparison.alternative),
            )
            for comparison in brief.attack_comparisons or ()
        )
        or None,
        enemy_replies=(
            tuple(
                (tile_pair(reply.destination), reply.enemy_unit_ids)
                for reply in brief.enemy_replies
            )
            if brief.enemy_replies is not None
            else None
        ),
        property_ownership=(
            tuple(map(ownership_row, brief.property_ownership))
            if brief.property_ownership is not None
            else None
        ),
        capture_in_progress=(_capture_progress(state, brief) or None)
        if state is not None
        else None,
        reachable_tiles=(
            None
            if brief.reachable_tiles is None
            else tuple(
                (tile_pair(move.tile), tuple(map(tile_pair, move.path)), move.can_capture)
                for move in brief.reachable_tiles
            )
        ),
    )


def build_turn_brief(
    state: StateResponse, slot: PlayerSlot, *, unit_id: str | None = None
) -> TurnBrief:
    """Return actionable choices only for the slot's settled, active turn."""
    brief = TurnBrief(
        player_slot=slot,
        revision=state.summary.revision,
        lifecycle=state.summary.lifecycle,
        movement_unit_id=unit_id,
    )
    observation = state.observation
    if (
        not state.settled
        or state.summary.lifecycle is not MatchLifecycle.PLAYABLE
        or observation is None
        or observation.identity_status is not IdentityStatus.AVAILABLE
    ):
        return brief
    observed_battle = observation.game_state.battle
    battle = observed_battle.value
    slot_number = list(PlayerSlot).index(slot) + 1
    if (
        observed_battle.status is not ValueStatus.AVAILABLE
        or battle is None
        or battle.active_player_slot != slot_number
    ):
        return brief
    if ownership := _property_ownership(battle, slot_number):
        brief = brief.model_copy(update={"property_ownership": ownership})
    if has_unsettled_map_cursor(observation.game_state):
        return brief.model_copy(update={"cursor_recovery_available": True, "day": battle.day})
    if observation.action_readiness is not ActionReadiness.READY:
        return brief
    player = next((item for item in battle.players if item.slot == slot_number), None)
    if player is None:
        return brief
    identities = {item.reference: item.identity_id for item in observation.unit_identities}
    units = tuple(unit for unit in battle.units if not unit.embarked)
    occupied = {(unit.x, unit.y): unit for unit in units}
    allied_slots = {item.slot for item in battle.players if item.team_id == player.team_id}
    ready = tuple(
        unit
        for unit in units
        if unit.army_slot == slot_number
        and not unit.used_this_turn
        and unit.reference in identities
    )

    def describe(unit: UnitState) -> BriefUnit:
        profile = UNIT_PROFILES.get(unit.unit_type)
        return BriefUnit(
            unit_id=identities[unit.reference],
            unit_type=profile.name if profile else f"Unit {unit.unit_type}",
            tile=Coordinate(x=unit.x, y=unit.y),
            hp=displayed_hp(unit.internal_health),
        )

    facilities = []
    for prop in battle.properties:
        facility = PRODUCTION_BY_TERRAIN.get(prop.terrain_class)
        if prop.owner_slot != slot_number or (prop.x, prop.y) in occupied or facility is None:
            continue
        facilities.append(
            EmptyFacility(
                tile=Coordinate(x=prop.x, y=prop.y),
                facility=facility.name,
                affordable_units=tuple(
                    AffordableUnit(unit_type=profile.name, cost=profile.cost)
                    for kind in facility.unit_types
                    if (profile := UNIT_PROFILES[kind]).cost <= player.funds
                ),
            )
        )

    selected = next((unit for unit in ready if identities[unit.reference] == unit_id), None)
    # Fog-disabled battles expose enemy positions and occupancy to the player.
    clear_visibility = (
        battle.fog_enabled.status is ValueStatus.AVAILABLE and battle.fog_enabled.value is False
    )
    enemies = tuple(
        unit
        for unit in units
        if clear_visibility
        and unit.army_slot not in allied_slots
        and unit.reference in identities
        and not unit.submerged
    )
    purchase_targets = {
        unit.unit_type: _PURCHASE_TARGETS[unit.unit_type]
        for facility in facilities
        for unit in facility.affordable_units
    }
    forecast = (
        CombatForecast(battle)
        if clear_visibility and observation.game_state.context.rom_profile == AW2_US_REVISION_0
        else None
    )
    captures = comparisons = reinforcements = None
    capture_threats = (
        _enemy_capture_threats(
            battle,
            ready if unit_id is None else (selected,) if selected is not None else (),
            enemies,
            identities,
            allied_slots,
            occupied,
            forecast,
        )
        if enemies
        else ()
    )
    if unit_id is None and clear_visibility:
        captures = _capture_opportunities(
            battle, ready, enemies, identities, allied_slots, occupied
        )
        reinforcements = _reinforcement_options(
            battle, ready, enemies, identities, allied_slots, occupied, slot_number, player.funds
        )
        if forecast is not None and len(ready) > 1 and enemies:
            comparisons = _compare_attacks(
                battle, ready, enemies, identities, allied_slots, occupied, forecast
            )
    reachable = attacks = replies = repairs = loads = unloads = unload_threats = None
    if selected is not None and clear_visibility:
        carriers = {
            tile: identities[unit.reference]
            for tile, unit in occupied.items()
            if unit.army_slot == slot_number
            and unit.unit_type == 7
            and unit.reference in identities
            and can_carry(unit.unit_type, selected.unit_type)
            and free_capacity(unit)
        }
        routes = _reachable_tiles(battle, selected, occupied, allied_slots, carriers)
        if routes is not None:
            reachable, loads = routes
            attacks, replies = _tactics(
                battle,
                selected,
                reachable,
                enemies,
                identities,
                allied_slots,
                occupied,
                forecast=forecast,
            )
            destinations = dict.fromkeys(
                ((selected.x, selected.y), *((move.tile.x, move.tile.y) for move in reachable))
            )
            repairs = _repair_tiles(battle, selected, destinations)
            unloads, unload_threats = _apc_unload_options(
                battle, selected, destinations, occupied, identities, enemies, allied_slots
            )
    return brief.model_copy(
        update={
            "turn_ready": True,
            "day": battle.day,
            "funds": player.funds,
            "co_power": (
                build_power_brief(player)
                if battle.co_effects_enabled.status is ValueStatus.AVAILABLE
                and battle.co_effects_enabled.value is True
                and observation.game_state.context.rom_profile == AW2_US_REVISION_0
                else None
            ),
            "ready_units": tuple(map(describe, ready)),
            "opposing_targets": tuple(map(describe, enemies)),
            "empty_facilities": tuple(facilities),
            "purchase_targets": purchase_targets or None,
            "enemy_air_units": (
                sum(
                    air_profile.movement_type is MovementType.AIR
                    for unit in battle.units
                    if unit.army_slot not in allied_slots
                    and (air_profile := UNIT_PROFILES.get(unit.unit_type)) is not None
                )
                if clear_visibility and purchase_targets
                else None
            ),
            "enemy_airports": (
                sum(
                    prop.terrain_class == 10 and prop.owner_slot not in allied_slots | {0}
                    for prop in battle.properties
                )
                if clear_visibility and purchase_targets
                else None
            ),
            "capture_opportunities": captures,
            "enemy_capture_threats": capture_threats or None,
            "reinforcement_options": reinforcements or None,
            "attack_comparisons": comparisons or None,
            "reachable_tiles": reachable,
            "attack_options": attacks,
            "repair_tiles": repairs,
            "load_options": loads,
            "unload_options": unloads,
            "unload_threats": unload_threats,
            "enemy_replies": replies,
        }
    )


def _enemy_capture_threats(
    battle: BattleState,
    ready: tuple[UnitState, ...],
    enemies: tuple[UnitState, ...],
    identities: dict[int, str],
    allied_slots: set[int],
    occupied: dict[TilePair, UnitState],
    forecast: CombatForecast | None,
) -> tuple[EnemyCaptureThreat, ...]:
    properties = {(prop.x, prop.y): prop for prop in battle.properties}
    teams = {player.slot: player.team_id for player in battle.players}
    # For each threat, find the smallest hit that leaves too little displayed HP to finish.
    threats: dict[str, tuple[UnitState, PropertyState, int]] = {}
    for enemy in enemies:
        prop = properties.get((enemy.x, enemy.y))
        context = observed_rule_context(battle, enemy.army_slot)
        if (
            enemy.unit_type not in CAPTURE_UNIT_TYPES
            or not 0 < enemy.capture_points < CAPTURE_POINTS_REQUIRED
            or prop is None
            or prop.terrain_class not in CAPTURABLE_TERRAINS
            or teams.get(prop.owner_slot) == teams.get(enemy.army_slot)
            or context is None
        ):
            continue
        context = replace(context, active_power=0)
        hp = displayed_hp(enemy.internal_health)
        if (
            capture_finishes(
                points=enemy.capture_points,
                hp=hp,
                terrain_class=prop.terrain_class,
                context=context,
            )
            is not True
        ):
            continue
        for remaining_hp in range(hp - 1, -1, -1):
            if (
                capture_finishes(
                    points=enemy.capture_points,
                    hp=remaining_hp,
                    terrain_class=prop.terrain_class,
                    context=context,
                )
                is False
            ):
                minimum_damage = enemy.internal_health - 10 * remaining_hp
                threats[identities[enemy.reference]] = (enemy, prop, minimum_damage)
                break

    interruptions: dict[str, list[CaptureInterruption]] = {target: [] for target in threats}
    if threats and forecast is not None:
        capturers = tuple(enemy for enemy, _, _ in threats.values())
        for unit in ready:
            routes = _reachable_tiles(battle, unit, occupied, allied_slots, {})
            if routes is None:
                continue
            reachable, _ = routes
            destinations = {(unit.x, unit.y): Coordinate(x=unit.x, y=unit.y)}
            destinations.update({(move.tile.x, move.tile.y): move.tile for move in reachable})
            for attack in (
                _attack_options(battle, unit, destinations, capturers, identities, forecast) or ()
            ):
                minimum_damage = threats[attack.target_unit_id][2]
                damage = attack.damage
                if damage is not None and damage.dealt[1] >= minimum_damage:
                    interruptions[attack.target_unit_id].append(
                        CaptureInterruption(
                            unit_id=identities[unit.reference],
                            firing_tile=attack.firing_tile,
                            dealt=damage.dealt,
                            outcome="guaranteed"
                            if damage.dealt[0] >= minimum_damage
                            else "possible",
                        )
                    )

    return tuple(
        EnemyCaptureThreat(
            unit_id=target,
            tile=Coordinate(x=enemy.x, y=enemy.y),
            owner_slot=prop.owner_slot,
            points_captured=enemy.capture_points,
            interrupting_attacks=tuple(
                sorted(
                    interruptions[target],
                    key=lambda option: (option.outcome != "guaranteed", -option.dealt[0]),
                )[:_CAPTURE_INTERRUPTION_LIMIT]
            ),
        )
        for target, (enemy, prop, _) in threats.items()
    )


def _capture_opportunities(
    battle: BattleState,
    ready: tuple[UnitState, ...],
    enemies: tuple[UnitState, ...],
    identities: dict[int, str],
    allied_slots: set[int],
    occupied: dict[TilePair, UnitState],
) -> tuple[CaptureOpportunity, ...]:
    properties = {
        (prop.x, prop.y): prop
        for prop in battle.properties
        if prop.terrain_class in CAPTURABLE_TERRAINS and prop.owner_slot not in allied_slots
    }
    if not properties:
        return ()
    options = []
    for unit in ready:
        if unit.unit_type not in CAPTURE_UNIT_TYPES:
            continue
        routes = _reachable_tiles(battle, unit, occupied, allied_slots, {})
        if routes is None:
            continue
        moves, _ = routes
        captures = tuple(move for move in moves if move.can_capture)
        positions = tuple(((move.tile.x, move.tile.y), None) for move in captures)
        threats = _enemy_threats(
            battle, unit, positions, enemies, identities, allied_slots, occupied
        )
        if threats is None:
            continue
        context = observed_rule_context(battle, unit.army_slot)
        hp = displayed_hp(unit.internal_health)
        for move, position in zip(captures, positions, strict=True):
            prop: PropertyState = properties[position[0]]
            points = 0 if move.path else unit.capture_points
            finishes = capture_finishes(
                points=points, hp=hp, terrain_class=prop.terrain_class, context=context
            )
            replies = threats[position]
            opportunity = CaptureOpportunity(
                unit_id=identities[unit.reference],
                tile=move.tile,
                path=move.path,
                owner_slot=prop.owner_slot,
                points_captured=points,
                finishes_this_turn=finishes,
                enemy_unit_ids=tuple(replies),
            )
            rank = (
                finishes is not True,
                bool(replies),
                prop.owner_slot == 0,
                -points,
                len(replies),
                -hp,
                len(move.path),
            )
            options.append((rank, opportunity))
    best_by_tile: dict[TilePair, CaptureOpportunity] = {}
    for _, option in sorted(options, key=lambda item: item[0]):
        best_by_tile.setdefault((option.tile.x, option.tile.y), option)
        if len(best_by_tile) == _CAPTURE_OPPORTUNITY_LIMIT:
            break
    return tuple(best_by_tile.values())


def _reinforcement_options(
    battle: BattleState,
    ready: tuple[UnitState, ...],
    enemies: tuple[UnitState, ...],
    identities: dict[int, str],
    allied_slots: set[int],
    occupied: dict[TilePair, UnitState],
    slot: int,
    funds: int,
) -> tuple[ReinforcementOption, ...]:
    objectives = {
        (prop.x, prop.y)
        for prop in battle.properties
        if prop.terrain_class in CAPTURABLE_TERRAINS and prop.owner_slot not in allied_slots
    }
    production = {
        (prop.x, prop.y): facility
        for prop in battle.properties
        if (facility := PRODUCTION_BY_TERRAIN.get(prop.terrain_class)) is not None
    }
    affordable_production = {
        (prop.x, prop.y)
        for prop in battle.properties
        if prop.owner_slot == slot
        and (facility := production.get((prop.x, prop.y))) is not None
        and any(UNIT_PROFILES[kind].cost <= funds for kind in facility.unit_types)
    }
    enemy_tiles = tuple((enemy.x, enemy.y) for enemy in enemies)

    def distance_to_enemy(tile: TilePair) -> int:
        return min(
            (_distance(tile, enemy) for enemy in enemy_tiles),
            default=battle.map.width + battle.map.height,
        )

    front = {
        tile: distance
        for tile, unit in occupied.items()
        if unit.army_slot in allied_slots and (distance := distance_to_enemy(tile)) <= 5
    }
    candidates = []
    for unit in ready:
        start = (unit.x, unit.y)
        if start in objectives and unit.unit_type in CAPTURE_UNIT_TYPES:
            continue
        clears_production = start in affordable_production
        property_tile = min(
            objectives, key=lambda tile: (_distance(start, tile), tile), default=None
        )
        enemy_distance = distance_to_enemy(start)
        support_tile = min(
            (tile for tile, distance in front.items() if distance < enemy_distance),
            key=lambda tile: (_distance(start, tile), tile),
            default=None,
        )
        if not clears_production and property_tile is None and support_tile is None:
            continue
        routes = _reachable_tiles(battle, unit, occupied, allied_slots, {})
        if routes is None:
            continue
        moves, _ = routes
        useful = []
        for move in moves:
            tile = (move.tile.x, move.tile.y)
            if tile in objectives or tile in production:
                continue
            reason: ReinforcementReason
            if clears_production:
                reason, objective = "clear_production", start
            elif (
                support_tile is not None
                and (support_distance := _distance(start, support_tile)) > 3
                and _distance(tile, support_tile) < support_distance
            ):
                reason, objective = "support_ally", support_tile
            elif property_tile is not None and _distance(tile, property_tile) < _distance(
                start, property_tile
            ):
                reason, objective = "advance_to_property", property_tile
            else:
                continue
            useful.append((move, (tile, None), reason, objective))
        threats = _enemy_threats(
            battle,
            unit,
            [position for _, position, _, _ in useful],
            enemies,
            identities,
            allied_slots,
            occupied,
        )
        if threats is None:
            continue
        for move, position, reason, objective in useful:
            tile, _ = position
            replies = threats[position]
            if reason == "clear_production":
                goal = property_tile if property_tile is not None else support_tile
            else:
                goal = objective
            progress = _distance(start, goal) - _distance(tile, goal) if goal is not None else 0
            rank = (
                bool(replies),
                reason != "clear_production",
                len(replies),
                -progress,
                len(move.path),
            )
            candidates.append(
                (
                    rank,
                    ReinforcementOption(
                        unit_id=identities[unit.reference],
                        destination=move.tile,
                        path=move.path,
                        reason=reason,
                        objective=Coordinate(x=objective[0], y=objective[1]),
                        enemy_unit_ids=tuple(replies),
                    ),
                )
            )
    options = []
    used_units = set()
    destinations = set()
    for _, option in sorted(candidates, key=lambda candidate: candidate[0]):
        if option.unit_id in used_units or option.destination in destinations:
            continue
        options.append(option)
        used_units.add(option.unit_id)
        destinations.add(option.destination)
        if len(options) == _REINFORCEMENT_LIMIT:
            break
    return tuple(options)


def _reachable_tiles(
    battle: BattleState,
    unit: UnitState,
    occupied: dict[tuple[int, int], UnitState],
    allied_slots: set[int],
    carriers: dict[TilePair, str],
) -> tuple[tuple[ReachableTile, ...], tuple[LoadOption, ...]] | None:
    """Find minimum-cost paths under the observed weather and CO rules."""
    profile = UNIT_PROFILES.get(unit.unit_type)
    context = observed_rule_context(battle, unit.army_slot)
    weather = battle.weather.value
    if (
        profile is None
        or context is None
        or battle.weather.status is not ValueStatus.AVAILABLE
        or weather is None
    ):
        return None
    limit = min(context.unit_limits(unit.unit_type)[0], unit.fuel)
    terrain = _movement_costs(battle, profile.movement_type, weather, context)
    capture_tiles = {
        (prop.x, prop.y)
        for prop in battle.properties
        if unit.unit_type in CAPTURE_UNIT_TYPES
        and prop.terrain_class in CAPTURABLE_TERRAINS
        and prop.owner_slot not in allied_slots
    }
    start = (unit.x, unit.y)
    moves = []
    loads = []
    for tile, steps in _paths(start, limit, terrain, occupied, allied_slots, carriers):
        path = tuple(Coordinate(x=x, y=y) for x, y in steps)
        if tile in carriers:
            loads.append(LoadOption(transport_id=carriers[tile], path=path))
        elif tile != start or tile in capture_tiles:
            moves.append(
                ReachableTile(
                    tile=Coordinate(x=tile[0], y=tile[1]),
                    path=path,
                    can_capture=tile in capture_tiles,
                )
            )
    return tuple(moves), tuple(loads)


def _repair_tiles(
    battle: BattleState, unit: UnitState, destinations: Collection[TilePair]
) -> tuple[Coordinate, ...]:
    if unit.internal_health >= 100:
        return ()
    movement = UNIT_PROFILES[unit.unit_type].movement_type
    service_terrain: tuple[int, ...]
    if movement is MovementType.AIR:
        service_terrain = (10,)  # Airport
    elif movement in (MovementType.SHIP, MovementType.LANDER):
        service_terrain = (11,)  # Port
    else:
        service_terrain = (6, 8, 14)  # City, HQ, Base
    return tuple(
        Coordinate(x=prop.x, y=prop.y)
        for prop in battle.properties
        if prop.owner_slot == unit.army_slot
        and prop.terrain_class in service_terrain
        and (prop.x, prop.y) in destinations
    )


def _apc_unload_options(
    battle: BattleState,
    carrier: UnitState,
    destinations: Collection[TilePair],
    occupied: dict[TilePair, UnitState],
    identities: dict[int, str],
    enemies: tuple[UnitState, ...],
    allied_slots: set[int],
) -> tuple[tuple[UnloadOption, ...], tuple[UnloadThreat, ...] | None]:
    if carrier.unit_type != 7 or len(carrier.cargo_references) != 1:
        return (), None
    (reference,) = carrier.cargo_references
    cargo = next((unit for unit in battle.units if unit.reference == reference), None)
    if (
        cargo is None
        or not cargo.embarked
        or cargo.army_slot != carrier.army_slot
        or not can_carry(carrier.unit_type, cargo.unit_type)
        or reference not in identities
    ):
        return (), None
    context = observed_rule_context(battle, carrier.army_slot)
    weather = battle.weather.value
    assert context is not None and weather is not None
    terrain = _movement_costs(
        battle, UNIT_PROFILES[cargo.unit_type].movement_type, weather, context
    )
    options = []
    for x, y in destinations:
        drops = tuple(
            Coordinate(x=tile[0], y=tile[1])
            for tile in _neighbors((x, y))
            if terrain.get(tile) is not None
            and (tile not in occupied or tile == (carrier.x, carrier.y))
        )
        if drops:
            options.append(
                UnloadOption(
                    unit_id=identities[reference],
                    carrier_tile=Coordinate(x=x, y=y),
                    drop_tiles=drops,
                )
            )
    positions = {
        ((drop.x, drop.y), (option.carrier_tile.x, option.carrier_tile.y)): (
            option.carrier_tile,
            drop,
        )
        for option in options
        for drop in option.drop_tiles
    }
    threats = _enemy_threats(
        battle,
        cargo,
        positions.keys(),
        enemies,
        identities,
        allied_slots,
        occupied,
        blocker=carrier,
    )
    if threats is None:
        return tuple(options), None
    return tuple(options), tuple(
        UnloadThreat(carrier_tile=carrier_tile, drop_tile=drop, enemy_unit_ids=tuple(threats[key]))
        for key, (carrier_tile, drop) in positions.items()
        if threats[key]
    )


def _movement_costs(
    battle: BattleState, movement_type: MovementType, weather: Weather, context: RuleContext
) -> dict[TilePair, int | None]:
    return {
        (tile.x, tile.y): movement_cost(tile.terrain_class, movement_type, weather, context=context)
        for tile in battle.map.tiles
        if tile.terrain_class in TERRAIN_NAMES
    }


def _paths(
    start: TilePair,
    limit: int,
    terrain: dict[TilePair, int | None],
    occupied: dict[TilePair, UnitState],
    allied_slots: set[int],
    occupied_destinations: Collection[TilePair] = (),
) -> Iterator[tuple[TilePair, tuple[TilePair, ...]]]:
    best = {start: 0}
    queue: list[tuple[int, TilePair, tuple[TilePair, ...]]] = [(0, start, ())]
    while queue:
        cost, tile, path = heappop(queue)
        if cost != best[tile]:
            continue
        if tile not in occupied or tile == start or tile in occupied_destinations:
            yield tile, path
        for neighbor in _neighbors(tile):
            step_cost = terrain.get(neighbor)
            if step_cost is None:
                continue
            occupant = occupied.get(neighbor)
            if occupant is not None and occupant.army_slot not in allied_slots:
                continue
            new_cost = cost + step_cost
            if new_cost <= limit and new_cost < best.get(neighbor, limit + 1):
                best[neighbor] = new_cost
                heappush(queue, (new_cost, neighbor, (*path, neighbor)))


def _neighbors(tile: TilePair) -> tuple[TilePair, ...]:
    x, y = tile
    return (x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)


def _distance(origin: TilePair, target: TilePair) -> int:
    return abs(origin[0] - target[0]) + abs(origin[1] - target[1])


def _compare_attacks(
    battle: BattleState,
    ready: tuple[UnitState, ...],
    enemies: tuple[UnitState, ...],
    identities: dict[int, str],
    allied_slots: set[int],
    occupied: dict[TilePair, UnitState],
    forecast: CombatForecast,
) -> tuple[AttackComparison, ...]:
    shared_shots: dict[tuple[str, Coordinate], list[AttackTrade]] = {}
    for unit in ready:
        profile = UNIT_PROFILES[unit.unit_type]
        # Stationary attacks and occupied firing tiles cannot compete for an empty tile.
        if profile.indirect or not any(
            profile.available_weapons(enemy.unit_type, unit.ammo) for enemy in enemies
        ):
            continue
        routes = _reachable_tiles(battle, unit, occupied, allied_slots, {})
        if routes is None:
            continue
        reachable, _ = routes
        destinations = {(move.tile.x, move.tile.y): move.tile for move in reachable if move.path}
        for attack in (
            _attack_options(battle, unit, destinations, enemies, identities, forecast) or ()
        ):
            damage = attack.damage
            if damage is not None and damage.counterfire is not None:
                shared_shots.setdefault((attack.target_unit_id, attack.firing_tile), []).append(
                    AttackTrade(
                        unit_id=identities[unit.reference],
                        dealt=damage.dealt,
                        counterfire=damage.counterfire,
                    )
                )

    comparisons = []
    for (target, firing_tile), trades in shared_shots.items():
        best_gap = 0
        best = None
        for favored in trades:
            for alternative in trades:
                more_damage = favored.dealt[0] - alternative.dealt[0]
                less_counterfire = alternative.counterfire[1] - favored.counterfire[1]
                gap = more_damage + less_counterfire
                if more_damage >= 0 and less_counterfire >= 0 and gap > best_gap:
                    best_gap = gap
                    best = AttackComparison(
                        target_unit_id=target,
                        firing_tile=firing_tile,
                        favored=favored,
                        alternative=alternative,
                    )
        if best is not None:
            comparisons.append((best_gap, best))
    comparisons.sort(key=lambda entry: entry[0], reverse=True)
    return tuple(comparison for _, comparison in comparisons[:_ATTACK_COMPARISON_LIMIT])


def _tactics(
    battle: BattleState,
    unit: UnitState,
    reachable: tuple[ReachableTile, ...],
    enemies: tuple[UnitState, ...],
    identities: dict[int, str],
    allied_slots: set[int],
    occupied: dict[TilePair, UnitState],
    *,
    forecast: CombatForecast | None,
) -> tuple[tuple[AttackOption, ...] | None, tuple[EnemyReply, ...] | None]:
    start = unit.x, unit.y
    destinations = {start: Coordinate(x=unit.x, y=unit.y)}
    destinations.update({(move.tile.x, move.tile.y): move.tile for move in reachable})
    attacks = _attack_options(battle, unit, destinations, enemies, identities, forecast)
    if attacks is None:
        return None, None
    positions = tuple((tile, None) for tile in destinations)
    threats = _enemy_threats(battle, unit, positions, enemies, identities, allied_slots, occupied)
    if threats is None:
        return None, None
    return attacks, tuple(
        EnemyReply(destination=coordinate, enemy_unit_ids=tuple(threats[tile, None]))
        for tile, coordinate in destinations.items()
        if threats[tile, None]
    )


def _attack_options(
    battle: BattleState,
    unit: UnitState,
    destinations: dict[TilePair, Coordinate],
    enemies: tuple[UnitState, ...],
    identities: dict[int, str],
    forecast: CombatForecast | None,
) -> tuple[AttackOption, ...] | None:
    profile = UNIT_PROFILES[unit.unit_type]
    context = observed_rule_context(battle, unit.army_slot)
    assert context is not None
    start = unit.x, unit.y
    attacks = []
    maximum = context.unit_limits(unit.unit_type)[1]
    for enemy in enemies:
        enemy_profile = UNIT_PROFILES.get(enemy.unit_type)
        if enemy_profile is None:
            return None
        enemy_tile = enemy.x, enemy.y
        enemy_id = identities[enemy.reference]
        if profile.available_weapons(enemy.unit_type, unit.ammo):
            for tile, coordinate in destinations.items():
                if profile.indirect and tile != start:
                    continue
                distance = _distance(tile, enemy_tile)
                if profile.minimum_range <= distance <= maximum:
                    counterfire = (
                        distance == 1
                        and not enemy_profile.indirect
                        and bool(
                            enemy_profile.available_weapons(
                                25 if unit.submerged else unit.unit_type, enemy.ammo
                            )
                        )
                    )
                    exchange = (
                        forecast.exchange(unit, enemy, tile, counterfire=counterfire)
                        if forecast is not None
                        else None
                    )
                    attacks.append(
                        AttackOption(
                            target_unit_id=enemy_id,
                            target=Coordinate(x=enemy.x, y=enemy.y),
                            firing_tile=coordinate,
                            counterfire_possible=counterfire,
                            damage=DamageForecast(dealt=exchange[0], counterfire=exchange[1])
                            if exchange is not None
                            else None,
                        )
                    )

    return tuple(attacks)


def _enemy_threats(
    battle: BattleState,
    unit: UnitState,
    positions: Collection[ReplyPosition],
    enemies: tuple[UnitState, ...],
    identities: dict[int, str],
    allied_slots: set[int],
    occupied: dict[TilePair, UnitState],
    *,
    blocker: UnitState | None = None,
) -> dict[ReplyPosition, list[str]] | None:
    """Forecast attacks on the unit, optionally with a relocated friendly blocker."""
    threats: dict[ReplyPosition, list[str]] = {position: [] for position in positions}
    if not threats:
        return threats
    weather = battle.weather.value
    assert weather is not None
    enemy_teams = {
        player.slot: {ally.slot for ally in battle.players if ally.team_id == player.team_id}
        for player in battle.players
        if player.slot not in allied_slots
    }
    occupied = {
        tile: other
        for tile, other in occupied.items()
        if (other.army_slot in allied_slots or not other.submerged)
        and other.reference != unit.reference
        and (blocker is None or other.reference != blocker.reference)
    }
    for enemy in enemies:
        profile = UNIT_PROFILES.get(enemy.unit_type)
        context = observed_rule_context(battle, enemy.army_slot)
        if profile is None or context is None:
            return None
        if not profile.available_weapons(25 if unit.submerged else unit.unit_type, enemy.ammo):
            continue
        enemy_tile = enemy.x, enemy.y
        enemy_id = identities[enemy.reference]
        context = replace(context, active_power=0)
        movement, maximum = context.unit_limits(enemy.unit_type)
        limit = min(movement, enemy.fuel)
        terrain = None
        for position in positions:
            tile, blocker_tile = position
            distance = _distance(tile, enemy_tile)
            if profile.minimum_range <= distance <= maximum:
                threats[position].append(enemy_id)
                continue
            if profile.indirect or distance > limit + maximum:
                continue
            if terrain is None:
                terrain = _movement_costs(battle, profile.movement_type, weather, context)
            projected = {**occupied, tile: unit}
            if blocker is not None and blocker_tile is not None:
                projected[blocker_tile] = blocker
            paths = _paths(enemy_tile, limit, terrain, projected, enemy_teams[enemy.army_slot])
            if any(
                profile.minimum_range <= _distance(firing_tile, tile) <= maximum
                for firing_tile, _ in paths
            ):
                threats[position].append(enemy_id)
    return threats
