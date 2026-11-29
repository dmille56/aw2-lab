"""Property capture eligibility on the supported AW2 Versus maps."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aw2_lab.aw2_unit_profiles import RuleContext

CAPTURABLE_TERRAINS = frozenset({6, 8, 10, 11, 14})  # City, HQ, airport, seaport, base
CAPTURE_UNIT_TYPES = frozenset({1, 2})  # Infantry and Mech
CAPTURE_POINTS_REQUIRED = 20
SAMI_CO_ID = 4


def capture_finishes(
    *, points: int, hp: int, terrain_class: int, context: RuleContext | None
) -> bool | None:
    """Predict completion when the observed AW2 rules determine the result."""
    if context is None:
        return None
    remaining = CAPTURE_POINTS_REQUIRED - points
    if context.co_id != SAMI_CO_ID:
        return hp >= remaining

    if context.active_power == 2:
        # Victory March's instant capture is verified on cities.
        return True if terrain_class == 6 or 3 * hp >= 2 * remaining else None
    # Sami gains 1.5 points per HP. An unverified rounding boundary is unknown.
    lower, fraction = divmod(3 * hp, 2)
    if lower < remaining <= lower + fraction:
        return None
    return lower >= remaining
