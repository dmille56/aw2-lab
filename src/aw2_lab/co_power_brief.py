"""CO Power planning data for the supported US revision-0 ROM."""

from aw2_lab.aw2_rules_data import VERIFIED_CO_NAMES
from aw2_lab.match_contract import ContractModel
from aw2_lab.power_executor import (
    normal_power_activation_threshold,
    super_power_activation_threshold,
)
from aw2_lab.state_model import PlayerState, ValueStatus

# Star counts come from the verified ROM layout (including Sturm's zero normal
# stars). The effect summaries are gameplay reference text from AW2-CO-REFERENCE.org.
_NORMAL_STARS = (3, 3, 3, 3, 3, 3, 4, 3, 3, 4, 0, 3, 4, 2, 5, 3, 2, 3, 2)
_SUPER_STARS = (6, 6, 6, 7, 8, 6, 7, 5, 9, 7, 10, 6, 7, 5, 9, 5, 6, 6, 6)
_EFFECTS = {
    "Andy": (
        "Hyper Repair heals units by up to 2 HP.",
        "Hyper Upgrade heals units by up to 5 HP and boosts movement and attack.",
    ),
    "Max": (
        "Max Force boosts eligible direct units' attack and movement.",
        "Max Blast gives eligible direct units a larger attack and movement boost.",
    ),
    "Olaf": ("Blizzard brings snow.", "Winter Fury brings snow and damages enemy units."),
    "Sami": (
        "Double Time boosts Infantry and Mech attack and movement.",
        "Victory March boosts Infantry and Mech attack and movement and enables instant captures.",
    ),
    "Grit": (
        "Snipe Attack boosts indirect attack and range.",
        "Super Snipe boosts indirect attack and extends range further.",
    ),
    "Kanbei": (
        "Morale Boost boosts attack and defense.",
        "Samurai Spirit boosts attack, defense, and counterattack damage.",
    ),
    "Sonja": (
        "Enhanced Vision improves vision and reveals units in forests and reefs.",
        "Counter Break improves vision and lets eligible defenders counterattack first.",
    ),
    "Eagle": (
        "Lightning Drive boosts air combat.",
        "Lightning Strike lets eligible units that already acted act again and boosts air combat.",
    ),
    "Drake": (
        "Tsunami damages enemy units and halves their fuel.",
        "Typhoon deals more damage, halves enemy fuel, and brings rain.",
    ),
    "Sturm": (None, "Meteor Strike damages units in a selected area and boosts combat stats."),
    "Flak": (
        "Brute Force increases the variation in attack damage.",
        "Barbaric Blow increases attack damage variation further.",
    ),
    "Lash": (
        "Terrain Tactics lowers traversable terrain costs.",
        "Prime Tactics lowers terrain costs and doubles terrain bonuses.",
    ),
    "Adder": ("Sideslip gives units +1 movement.", "Sidewinder gives units +2 movement."),
    "Hawke": (
        "Black Wave damages enemies and heals Hawke's units by up to 1 HP.",
        "Black Storm damages enemies and heals Hawke's units by up to 2 HP.",
    ),
    "Hachi": (
        "Barter discounts units.",
        "Merchant Union discounts units and enables land-unit production from owned cities.",
    ),
    "Colin": ("Gold Rush increases funds.", "Power of Money boosts attack based on funds."),
    "Jess": (
        "Turbo Charge refills fuel and ammo and boosts land vehicles' attack and movement.",
        "Overdrive refills fuel and ammo and boosts land vehicles' attack and movement further.",
    ),
    "Sensei": (
        "Copter Command spawns Infantry in eligible owned cities and boosts Battle Copters.",
        "Airborne Assault spawns Mechs in eligible owned cities and boosts Battle Copters.",
    ),
}


class PowerOption(ContractModel):
    ready: bool
    threshold: int
    effect: str


class PowerBrief(ContractModel):
    meter: int
    active: int
    normal: PowerOption | None = None
    super: PowerOption


def build_power_brief(player: PlayerState) -> PowerBrief | None:
    """Use the same thresholds and supported use counts as command execution."""
    meter, counter = player.power_meter, player.power_use_counter
    effects = _EFFECTS.get(VERIFIED_CO_NAMES.get(player.co_id, ""))
    if (
        effects is None
        or meter.status is not ValueStatus.AVAILABLE
        or meter.value is None
        or meter.value < 0
        or counter.status is not ValueStatus.AVAILABLE
        or counter.value is None
        or player.active_power not in (0, 1, 2)
    ):
        return None
    normal_effect, super_effect = effects
    try:
        normal_threshold = (
            normal_power_activation_threshold(_NORMAL_STARS, player.co_id, counter.value)
            if normal_effect is not None
            else None
        )
        super_threshold = super_power_activation_threshold(
            _SUPER_STARS, player.co_id, counter.value
        )
    except ValueError:
        return None
    return PowerBrief(
        meter=meter.value,
        active=player.active_power,
        normal=PowerOption(
            ready=player.active_power == 0 and meter.value >= normal_threshold,
            threshold=normal_threshold,
            effect=normal_effect,
        )
        if normal_threshold is not None and normal_effect is not None
        else None,
        super=PowerOption(
            ready=player.active_power == 0 and meter.value >= super_threshold,
            threshold=super_threshold,
            effect=super_effect,
        ),
    )
