"""Player-specific planning data from one committed match observation."""

from collections.abc import Iterator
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
from aw2_lab.match_contract import ContractModel, Coordinate, MatchLifecycle, PlayerSlot, Revision
from aw2_lab.match_observation import ActionReadiness, IdentityStatus, has_unsettled_map_cursor
from aw2_lab.production_rules import PRODUCTION_BY_TERRAIN
from aw2_lab.rom_profile import AW2_US_REVISION_0
from aw2_lab.state_model import BattleState, UnitState, ValueStatus, Weather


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


class AttackOption(ContractModel):
    target_unit_id: str
    target: Coordinate
    firing_tile: Coordinate
    counterfire_possible: bool


class EnemyReply(ContractModel):
    destination: Coordinate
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
    movement_unit_id: str | None = None
    reachable_tiles: tuple[ReachableTile, ...] | None = None
    attack_options: tuple[AttackOption, ...] | None = None
    enemy_replies: tuple[EnemyReply, ...] | None = None


BriefFormat = Literal["standard", "compact"]
TilePair = tuple[int, int]
UnitRow = tuple[str, str, TilePair, int]
PurchaseRow = tuple[str, int]
MovementRow = tuple[TilePair, tuple[TilePair, ...], bool]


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
    movement_unit_id: str | None = None
    reachable_tiles: tuple[MovementRow, ...] | None = None
    capture_in_progress: tuple[CaptureProgress, ...] | None = None
    attack_options: tuple[tuple[str, TilePair, TilePair, bool], ...] | None = None
    enemy_replies: tuple[tuple[TilePair, tuple[str, ...]], ...] | None = None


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

    facilities: dict[tuple[str, tuple[PurchaseRow, ...]], list[TilePair]] = {}
    for facility in brief.empty_facilities:
        menu = tuple((unit.unit_type, unit.cost) for unit in facility.affordable_units)
        facilities.setdefault((facility.facility, menu), []).append(tile_pair(facility.tile))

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
        empty_facilities=tuple(
            FacilityGroup(facility=facility, tiles=tuple(tiles), affordable_units=menu)
            for (facility, menu), tiles in facilities.items()
        ),
        movement_unit_id=brief.movement_unit_id,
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
        enemy_replies=(
            tuple(
                (tile_pair(reply.destination), reply.enemy_unit_ids)
                for reply in brief.enemy_replies
            )
            if brief.enemy_replies is not None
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
            hp=(unit.internal_health + 9) // 10,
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
    reachable = (
        _reachable_tiles(battle, selected, occupied, allied_slots)
        if selected is not None and clear_visibility
        else None
    )
    attacks = replies = None
    if selected is not None and reachable is not None:
        attacks, replies = _tactics(battle, selected, reachable, enemies, identities, allied_slots)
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
            "reachable_tiles": reachable,
            "attack_options": attacks,
            "enemy_replies": replies,
        }
    )


def _reachable_tiles(
    battle: BattleState,
    unit: UnitState,
    occupied: dict[tuple[int, int], UnitState],
    allied_slots: set[int],
) -> tuple[ReachableTile, ...] | None:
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
    return tuple(
        ReachableTile(
            tile=Coordinate(x=tile[0], y=tile[1]),
            path=tuple(Coordinate(x=x, y=y) for x, y in path),
            can_capture=tile in capture_tiles,
        )
        for tile, path in _paths(start, limit, terrain, occupied, allied_slots)
        if tile != start or tile in capture_tiles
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
) -> Iterator[tuple[TilePair, tuple[TilePair, ...]]]:
    best = {start: 0}
    queue: list[tuple[int, TilePair, tuple[TilePair, ...]]] = [(0, start, ())]
    while queue:
        cost, tile, path = heappop(queue)
        if cost != best[tile]:
            continue
        if tile not in occupied or tile == start:
            yield tile, path
        x, y = tile
        for neighbor in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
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


def _distance(origin: TilePair, target: TilePair) -> int:
    return abs(origin[0] - target[0]) + abs(origin[1] - target[1])


def _tactics(
    battle: BattleState,
    unit: UnitState,
    reachable: tuple[ReachableTile, ...],
    enemies: tuple[UnitState, ...],
    identities: dict[int, str],
    allied_slots: set[int],
) -> tuple[tuple[AttackOption, ...] | None, tuple[EnemyReply, ...] | None]:
    profile = UNIT_PROFILES[unit.unit_type]
    context = observed_rule_context(battle, unit.army_slot)
    weather = battle.weather.value
    assert context is not None and weather is not None
    start = unit.x, unit.y
    destinations = {start: Coordinate(x=unit.x, y=unit.y)}
    destinations.update({(move.tile.x, move.tile.y): move.tile for move in reachable})
    enemy_teams = {
        player.slot: {ally.slot for ally in battle.players if ally.team_id == player.team_id}
        for player in battle.players
        if player.slot not in allied_slots
    }
    # Forecast from visible occupancy and move the selected unit before checking reply routes.
    occupied = {
        (other.x, other.y): other
        for other in battle.units
        if not other.embarked
        and (other.army_slot in allied_slots or not other.submerged)
        and other.reference != unit.reference
    }
    attacks = []
    threats: dict[TilePair, list[str]] = {tile: [] for tile in destinations}
    maximum = context.unit_limits(unit.unit_type)[1]
    for enemy in enemies:
        enemy_profile = UNIT_PROFILES.get(enemy.unit_type)
        enemy_context = observed_rule_context(battle, enemy.army_slot)
        if enemy_profile is None or enemy_context is None:
            return None, None
        enemy_tile = enemy.x, enemy.y
        enemy_id = identities[enemy.reference]
        if profile.available_weapons(enemy.unit_type, unit.ammo):
            for tile, coordinate in destinations.items():
                if profile.indirect and tile != start:
                    continue
                distance = _distance(tile, enemy_tile)
                if profile.minimum_range <= distance <= maximum:
                    attacks.append(
                        AttackOption(
                            target_unit_id=enemy_id,
                            target=Coordinate(x=enemy.x, y=enemy.y),
                            firing_tile=coordinate,
                            counterfire_possible=(
                                distance == 1
                                and not enemy_profile.indirect
                                and bool(
                                    enemy_profile.available_weapons(
                                        25 if unit.submerged else unit.unit_type, enemy.ammo
                                    )
                                )
                            ),
                        )
                    )

        if not enemy_profile.available_weapons(
            25 if unit.submerged else unit.unit_type, enemy.ammo
        ):
            continue
        next_context = replace(enemy_context, active_power=0)
        movement, enemy_range = next_context.unit_limits(enemy.unit_type)
        limit = min(movement, enemy.fuel)
        terrain = None
        for tile in destinations:
            distance = _distance(tile, enemy_tile)
            if enemy_profile.minimum_range <= distance <= enemy_range:
                threats[tile].append(enemy_id)
                continue
            if enemy_profile.indirect or distance > limit + enemy_range:
                continue
            if terrain is None:
                terrain = _movement_costs(
                    battle, enemy_profile.movement_type, weather, next_context
                )
            paths = _paths(
                enemy_tile, limit, terrain, {**occupied, tile: unit}, enemy_teams[enemy.army_slot]
            )
            if any(
                enemy_profile.minimum_range <= _distance(firing_tile, tile) <= enemy_range
                for firing_tile, _ in paths
            ):
                threats[tile].append(enemy_id)
    return tuple(attacks), tuple(
        EnemyReply(destination=coordinate, enemy_unit_ids=tuple(threats[tile]))
        for tile, coordinate in destinations.items()
        if threats[tile]
    )
