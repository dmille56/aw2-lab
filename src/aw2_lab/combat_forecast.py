"""Damage ranges for verified attack options on the US rev-0 cartridge."""

from dataclasses import replace

from aw2_lab.aw2_combat_data import BASE_DAMAGE, CO_COMBAT, TERRAIN_STARS, combat_bonuses
from aw2_lab.aw2_unit_profiles import UNIT_PROFILES, MovementType
from aw2_lab.state_model import BattleState, PlayerState, UnitState, ValueStatus

DamageRange = tuple[int, int]
Tile = tuple[int, int]


def displayed_hp(internal_health: int) -> int:
    return (internal_health + 9) // 10


class CombatForecast:
    """Use the observed bonuses and native rounding from docs/DAMAGE-PREVIEW.md."""

    def __init__(self, battle: BattleState) -> None:
        self._players = {player.slot: player for player in battle.players}
        self._terrain = {(tile.x, tile.y): tile.terrain_class for tile in battle.map.tiles}
        enabled = battle.co_effects_enabled
        self._enabled = enabled.value if enabled.status is ValueStatus.AVAILABLE else None

    def exchange(
        self, attacker: UnitState, defender: UnitState, firing_tile: Tile, *, counterfire: bool
    ) -> tuple[DamageRange, DamageRange | None] | None:
        """Estimate applied damage and any immediate counter at the defender's remaining HP."""
        if self._enabled is None:
            return None
        owner, opponent = self._players[attacker.army_slot], self._players[defender.army_slot]
        if counterfire and self._profile(opponent)[2] & 4:  # Sonja's counter-first power
            return None
        moved = replace(attacker, x=firing_tile[0], y=firing_tile[1])
        outgoing = self._damage(moved, defender, owner, opponent)
        if outgoing is None:
            return None
        if not counterfire:
            return outgoing, (0, 0)
        remaining_min = defender.internal_health - outgoing[1]
        remaining_max = defender.internal_health - outgoing[0]
        if remaining_max == 0:
            return outgoing, (0, 0)
        maximum = self._damage(
            replace(defender, internal_health=remaining_max), moved, opponent, owner
        )
        minimum = (
            self._damage(replace(defender, internal_health=remaining_min), moved, opponent, owner)
            if remaining_min
            else (0, 0)
        )
        return outgoing, (minimum[0], maximum[1]) if minimum and maximum else None

    def _profile(self, player: PlayerState) -> tuple[int, int, int]:
        return CO_COMBAT[f"{player.co_id}:{player.active_power}"] if self._enabled else (10, 0, 0)

    def _stars(self, unit: UnitState, flags: int) -> int | None:
        if UNIT_PROFILES[unit.unit_type].movement_type is MovementType.AIR:
            return 0
        terrain = self._terrain.get((unit.x, unit.y))
        if terrain is None or not 0 <= terrain < len(TERRAIN_STARS):
            return None
        return TERRAIN_STARS[terrain] * (2 if flags & 0x20 else 1)

    def _damage(
        self, attacker: UnitState, defender: UnitState, owner: PlayerState, opponent: PlayerState
    ) -> DamageRange | None:
        attack_bonus, defense_bonus = owner.attack_bonus, opponent.defense_bonus
        if (
            attack_bonus.status is not ValueStatus.AVAILABLE
            or defense_bonus.status is not ValueStatus.AVAILABLE
            or attack_bonus.value is None
            or defense_bonus.value is None
        ):
            return None
        good_luck, bad_luck, attack_flags = self._profile(owner)
        _, _, defense_flags = self._profile(opponent)
        attack_stars = self._stars(attacker, attack_flags)
        defense_stars = self._stars(defender, defense_flags)
        if attack_stars is None or defense_stars is None:
            return None
        target_type = 25 if defender.submerged else defender.unit_type
        chart = BASE_DAMAGE.get(attacker.unit_type, {})
        primary = chart.get("primary", {}).get(target_type, 0) if attacker.ammo else 0
        secondary = chart.get("secondary", {}).get(target_type, 0)
        base = max(primary, secondary)
        if not base:
            return None
        class_attack, class_defense = 0, 0
        if self._enabled:
            class_attack, _ = combat_bonuses(owner.co_id, owner.active_power, attacker.unit_type)
            _, class_defense = combat_bonuses(
                opponent.co_id, opponent.active_power, defender.unit_type
            )
        firepower = max(1, base * (100 + class_attack) // 100)
        terrain_bonus = attack_stars * 10 if attack_flags & 0x40 else 0
        firepower = firepower * (100 + attack_bonus.value + terrain_bonus) // 100
        defense = (
            100
            + class_defense
            + defense_bonus.value
            + defense_stars * displayed_hp(defender.internal_health)
        )
        if not (0 <= firepower <= 32000 and 0 <= defense <= 200):
            return None
        hp = displayed_hp(attacker.internal_health)

        def applied_damage(luck: int) -> int:
            scaled = max(0, firepower + luck) * hp // 10
            return min(defender.internal_health, scaled * (200 - defense) // 100)

        return applied_damage(-max(0, bad_luck - 1)), applied_damage(max(0, good_luck - 1))
