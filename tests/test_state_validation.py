"""Synthetic memory tests for unavailable/stale data and bounded table validation."""

import asyncio
from dataclasses import replace
from struct import pack_into

import pytest

from aw2_lab.bridge import BridgeError, LuaBridgeClient, MemorySnapshot
from aw2_lab.lifecycle import (
    ANIMATION_CALLBACKS,
    BATTLE_CALLBACKS,
    SCREEN_CALLBACKS,
    LifecyclePhase,
)
from aw2_lab.map_catalog import MAPS_BY_ID
from aw2_lab.match_contract import FixedMatchConfiguration, MatchRules
from aw2_lab.rom_profile import AW2_US_REVISION_0, UnsupportedRomError
from aw2_lab.state_decoder import decode_snapshot
from aw2_lab.state_model import PropertyState
from aw2_lab.state_validation import (
    BattleLayout,
    BattleMemorySnapshot,
    BattleStructure,
    ValidationStatus,
    capture_battle_snapshot,
    capture_lifecycle_phase,
    load_battle_layout,
    validate_battle_snapshot,
)
from aw2_lab.ui_state import (
    SILO_TARGETING_SCRIPT,
    UNIT_ACTION_MENU_SCRIPT,
    UNLOAD_TARGETING_SELECTOR,
    CursorStatus,
    MenuFamily,
    MenuItem,
    observe_map_cursor,
    observe_menu,
)


@pytest.fixture
def memory() -> tuple[BattleLayout, bytearray, bytearray]:
    lookup = bytearray(1024)
    lookup[1:6] = bytes([1, 6, 0x26, 0x46, 9])
    layout = BattleLayout(
        AW2_US_REVISION_0, 0x0201E450, 0x02022684, 0x02023284, bytes(lookup), (0,) * 256
    )
    ewram, iwram = bytearray(0x40000), bytearray(0x8000)
    pack_into("<HH", ewram, 0x1E450, 2, 2)
    pack_into("<HH", ewram, 0x225CA, 0, 2)
    pack_into("<4H", ewram, 0x1EE72, 3, 1, 1, 4)
    ewram[0x1F882:0x1F886] = bytes([0x26, 1, 1, 0x46])
    iwram[0x3150:0x315C] = bytes([0x26, 0, 0, 0xAA, 0x46, 1, 1, 0, 0xFF, 255, 255, 255])
    for slot in (1, 2):
        base = 0x23284 + slot * 60
        ewram[base + 0x1A] = slot
        ewram[base + 0x1B] = slot
        ewram[base + 0x1D] = slot
        ewram[base + 0x2A] = slot - 1
    ewram[0x22690:0x2269C] = bytes([1, 0, 0, 0, 100, 0, 99, 0, 0, 0, 0, 0])
    ewram[0x22990:0x2299C] = bytes([1, 0, 1, 1, 0xE4, 0, 99, 0, 0, 0, 0, 0])
    pack_into("<I", iwram, 0x3F3C, 1)
    pack_into("<H", iwram, 0x32D8, 13)
    pack_into("<H", iwram, 0x33EC, 1)
    pack_into("<H", iwram, 0x4080, 1)
    pack_into("<I", iwram, 0x40D0, BATTLE_CALLBACKS[0])
    pack_into("<I", iwram, 0x40EC, BATTLE_CALLBACKS[1])
    return layout, ewram, iwram


def snapshot(memory: tuple[BattleLayout, bytearray, bytearray]) -> BattleMemorySnapshot:
    layout, ewram, iwram = memory
    return BattleMemorySnapshot(123, layout, bytes(ewram), bytes(iwram))


def retiled(
    memory: tuple[BattleLayout, bytearray, bytearray],
    *,
    cell: int,
    graphical_id: int,
    terrain_class: int,
    weather: int | None = None,
) -> tuple[BattleLayout, bytearray, bytearray]:
    """Point one fixture map cell at a terrain class and optionally set the weather.

    Cell indices are row-major in the two-by-two fixture map; the buffers are indexed
    without their EWram and IWRam base addresses.
    """
    layout, ewram, iwram = memory
    lookup = bytearray(layout.terrain_by_tile)
    lookup[graphical_id] = terrain_class
    ewram[0x1E450 + 0x0A22 + 2 * cell] = graphical_id
    ewram[0x1E450 + 0x1432 + cell] = terrain_class
    if weather is not None:
        iwram[0x3FEC] = weather
    return replace(layout, terrain_by_tile=bytes(lookup)), ewram, iwram


def test_consistent_battle_allows_the_supported_live_fields(memory) -> None:
    report = validate_battle_snapshot(snapshot(memory))
    assert report.can_decode_live
    assert report.geometry.count == 4
    assert report.properties.count == 2
    assert report.players.count == 2
    assert report.units.count == 2
    report.require_live()


def test_map_cursor_observation_requires_live_phase_and_matching_bounded_coordinates(
    memory,
) -> None:
    _, _, iwram = memory
    pack_into("<HH", iwram, 0x33E4, 1, 1)
    iwram[0x3140:0x3142] = bytes((1, 1))
    current = snapshot(memory)
    report = validate_battle_snapshot(current)
    cursor = observe_map_cursor(current, report)
    assert cursor.status is CursorStatus.AVAILABLE
    assert (cursor.x, cursor.y) == (1, 1)

    iwram[0x3140:0x3142] = bytes((0, 1))
    current = snapshot(memory)
    cursor = observe_map_cursor(current, validate_battle_snapshot(current))
    assert cursor.status is CursorStatus.UNAVAILABLE
    assert cursor.x is None and cursor.y is None
    assert "do not agree" in cursor.reasons[0]

    pack_into("<HH", iwram, 0x33E4, 2, 1)
    iwram[0x3140:0x3142] = bytes((2, 1))
    current = snapshot(memory)
    cursor = observe_map_cursor(current, validate_battle_snapshot(current))
    assert cursor.status is CursorStatus.UNAVAILABLE
    assert "outside the validated map" in cursor.reasons[0]


@pytest.mark.parametrize("terrain_class", [6, 10, 11], ids=["city", "airport", "seaport"])
@pytest.mark.parametrize("unit_type", [1, 2], ids=["infantry", "mech"])
def test_capture_choices_use_the_reached_tile_and_capture_row_id(
    memory, terrain_class, unit_type
) -> None:
    _, ewram, iwram = memory
    pack_into("<I", ewram, 0xD610, 0x0849BE38)
    pack_into("<I", iwram, 0x1470, 0x0848A42C)
    pack_into("<I", iwram, 0x1490, 0x0849AE28)
    iwram[0x14A1:0x14A3] = bytes((3, 0x0A))
    iwram[0x14B1] = 2
    iwram[0x14B2] = 0
    pack_into("<I", iwram, 0x40D8, 0x02022690)
    pack_into("<HH", iwram, 0x33E4, 1, 1)
    pack_into("<H", iwram, 0x32D8, 13)
    iwram[0x30F0] = 1
    pack_into("<H", iwram, 0x3334, 4)
    ewram[0x1E450 + 0x51A] = 1
    ewram[0x1F885] = terrain_class
    ewram[0x22690] = unit_type

    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))

    assert menu.family is MenuFamily.UNIT_ACTION_CHOICES
    assert menu.items == (MenuItem.CAPTURE, MenuItem.WAIT)


def test_join_choice_requires_the_verified_single_row_and_same_type_ally(memory) -> None:
    _, ewram, iwram = memory
    pack_into("<I", ewram, 0xD610, UNIT_ACTION_MENU_SCRIPT)
    pack_into("<I", iwram, 0x1470 + 0x60, 0x0848A42C)
    pack_into("<I", iwram, 0x1490 + 0x60, 0x0849AE28)
    pack_into("<I", iwram, 0x40D8, 0x02022690)
    iwram[0x14A1 + 0x60] = 8
    iwram[0x14B1 + 0x60] = 1
    iwram[0x14B2 + 0x60] = 0
    pack_into("<HH", iwram, 0x33E4, 1, 0)
    pack_into("<H", iwram, 0x32D8, 13)
    iwram[0x30F0] = 1
    pack_into("<H", iwram, 0x3334, 4)
    ewram[0x226A8:0x226B4] = bytes((1, 0, 1, 0, 90, 0, 99, 0, 0, 0, 0, 0))
    ewram[0x1E450 + 0x51A] = 1
    ewram[0x1E450 + 0x51A + 1] = 3

    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))
    assert menu.family is MenuFamily.UNIT_ACTION_CHOICES
    assert menu.items == (MenuItem.JOIN,)
    assert menu.selected_item is MenuItem.JOIN
    assert menu.actionable

    # The cartridge allows used partners, but rejects all displayed-10 HP values.
    ewram[0x226A9] = 1
    current = snapshot(memory)
    assert observe_menu(current, validate_battle_snapshot(current)).items == (MenuItem.JOIN,)
    for health in (91, 100):
        ewram[0x226AC] = health
        current = snapshot(memory)
        assert not observe_menu(current, validate_battle_snapshot(current)).actionable
    ewram[0x226AC] = 90

    ewram[0x226A8] = 2  # Different unit type.
    current = snapshot(memory)
    assert (
        observe_menu(current, validate_battle_snapshot(current)).family
        is not MenuFamily.UNIT_ACTION_CHOICES
    )


@pytest.mark.parametrize(
    ("script", "callbacks", "phase"),
    [
        (0x0849ECE0, SCREEN_CALLBACKS, LifecyclePhase.VERSUS_SETUP),
        (0x084892C4, BATTLE_CALLBACKS, LifecyclePhase.BATTLE_TRANSITION),
    ],
)
def test_map_cursor_is_unavailable_during_setup_and_battle_entry(
    memory, script, callbacks, phase
) -> None:
    _, ewram, iwram = memory
    pack_into("<HH", iwram, 0x33E4, 1, 1)
    iwram[0x3140:0x3142] = bytes((1, 1))
    pack_into("<I", ewram, 0xD610, script)
    for offset, callback in zip((0x40D0, 0x40EC), callbacks, strict=True):
        pack_into("<I", iwram, offset, callback)
    current = snapshot(memory)
    report = validate_battle_snapshot(current)
    cursor = observe_map_cursor(current, report)
    assert report.lifecycle.phase is phase
    assert cursor.status is CursorStatus.UNAVAILABLE
    assert cursor.x is None and cursor.y is None
    assert "not a player turn" in cursor.reasons[0]


def test_map_cursor_observation_rejects_cross_frame_validation(memory) -> None:
    current = snapshot(memory)
    report = replace(validate_battle_snapshot(current), frame=current.frame + 1)
    with pytest.raises(ValueError, match="same frame"):
        observe_map_cursor(current, report)


def test_unit_action_menu_resolves_selected_unit_against_table_and_map(memory) -> None:
    _, ewram, iwram = memory
    pack_into("<I", ewram, 0xD610, 0x0849BE38)
    pack_into("<I", iwram, 0x40D8, 0x02022690)
    pack_into("<H", iwram, 0x3334, 4)
    ewram[0x22690:0x2269C] = bytes((1, 6, 1, 1, 100, 0, 99, 0, 0, 0, 0, 0))
    iwram[0x3140:0x3142] = bytes((1, 1))
    ewram[0x1E450 + 0x51A + 3] = 1

    current = snapshot(memory)
    report = validate_battle_snapshot(current)
    menu = observe_menu(current, report)
    assert report.lifecycle.phase is LifecyclePhase.BATTLE_ENGINE_UNRESOLVED
    assert menu.family is MenuFamily.UNIT_ACTION
    assert menu.selected_unit is not None, menu.reasons
    assert menu.selected_unit.record_address == 0x02022690
    assert (menu.selected_unit.army_slot, menu.selected_unit.unit_slot) == (1, 1)
    assert menu.selected_unit.unit_type == 1
    assert (menu.selected_unit.x, menu.selected_unit.y) == (1, 1)


@pytest.mark.parametrize("row", range(11))
def test_base_production_menu_recognizes_verified_rows(memory, row: int) -> None:
    _, _, iwram = memory
    # A production menu moves the source cursor to local menu coordinates;
    # the cached coordinates continue to identify the map property.
    pack_into("<HH", iwram, 0x33E4, 1, 2)
    iwram[0x3140:0x3142] = bytes((0, 0))
    pack_into("<I", iwram, 0x1470, 0x0849AFE8)
    pack_into("<I", iwram, 0x1474, 0x0849B000)
    pack_into("<H", iwram, 0x1490, row)
    pack_into("<H", iwram, 0x32D8, 13)
    iwram[0x30F0] = 1
    pack_into("<H", iwram, 0x3334, 0)

    current = snapshot(memory)
    menu = observe_menu(
        current,
        validate_battle_snapshot(current),
        (PropertyState(0, 0, 14, 1),),
    )

    assert menu.family is MenuFamily.PRODUCTION_CHOICES
    assert menu.production_unit_types == (1, 2, 6, 5, 3, 8, 7, 10, 11, 14, 15)
    assert menu.selected_production_index == row


@pytest.mark.parametrize(
    ("terrain_class", "choices"),
    [(11, (21, 22, 23, 24)), (10, (16, 17, 19, 20))],
)
@pytest.mark.parametrize("row", range(4))
def test_other_production_facilities_use_their_own_rows(
    memory, terrain_class: int, choices: tuple[int, ...], row: int
) -> None:
    _, _, iwram = memory
    pack_into("<HH", iwram, 0x33E4, 1, 2)
    iwram[0x3140:0x3142] = bytes((0, 0))
    pack_into("<I", iwram, 0x1470, 0x0849AFE8)
    pack_into("<I", iwram, 0x1474, 0x0849B000)
    pack_into("<H", iwram, 0x1490, row)
    pack_into("<H", iwram, 0x32D8, 13)
    iwram[0x30F0] = 1
    pack_into("<H", iwram, 0x3334, 0)
    current = snapshot(memory)

    menu = observe_menu(
        current,
        validate_battle_snapshot(current),
        (PropertyState(0, 0, terrain_class, 1),),
    )

    assert menu.family is MenuFamily.PRODUCTION_CHOICES
    assert menu.production_unit_types == choices
    assert menu.selected_production_index == row


@pytest.mark.parametrize(("row", "selected"), [(0, MenuItem.YES), (1, MenuItem.NO)])
def test_yield_confirmation_resolves_yes_no_selection(memory, row, selected) -> None:
    _, _, iwram = memory
    pack_into("<I", iwram, 0x1470, 0x08489530)
    pack_into("<I", iwram, 0x1490, 0x08610196)
    pack_into("<H", iwram, 0x32D8, 13)
    pack_into("<H", iwram, 0x3334, 0)
    iwram[0x30F0] = 1
    iwram[0x14EE] = row

    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))

    assert menu.family is MenuFamily.CONFIRMATION
    assert menu.confirmation_kind == "yield"
    assert menu.selected_item is selected
    assert menu.items == (MenuItem.YES, MenuItem.NO)
    assert menu.actionable is True


def test_unit_action_menu_rejects_a_pointer_from_another_army(memory) -> None:
    _, ewram, iwram = memory
    pack_into("<I", ewram, 0xD610, 0x0849BE38)
    pack_into("<I", iwram, 0x40D8, 0x02022990)
    ewram[0x22990:0x2299C] = bytes((1, 6, 1, 1, 100, 0, 99, 0, 0, 0, 0, 0))
    iwram[0x3140:0x3142] = bytes((1, 1))
    ewram[0x1E450 + 0x51A + 3] = 65

    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))
    assert menu.family is MenuFamily.UNIT_ACTION
    assert menu.selected_unit is None
    assert "does not match the active player" in menu.reasons[0]


@pytest.mark.parametrize("selector_slot", range(4))
def test_unit_movement_overlay_exposes_verified_source_cursor(memory, selector_slot) -> None:
    _, ewram, iwram = memory
    pack_into("<I", ewram, 0xD610, 0x0849BE38)
    pack_into("<I", iwram, 0x40D8, 0x02022690)
    offset = selector_slot * 0x60
    pack_into("<I", iwram, 0x1470 + offset, 0x08499B4C)
    pack_into("<I", iwram, 0x1490 + offset, 8)
    iwram[0x14B1] = 6
    iwram[0x14B2] = 2
    iwram[0x30F0] = 0
    pack_into("<H", iwram, 0x3334, 1)
    ewram[0x22690:0x2269C] = bytes((1, 6, 1, 1, 100, 0, 99, 0, 0, 0, 0, 0))
    pack_into("<HH", iwram, 0x33E4, 0, 1)
    iwram[0x3140:0x3142] = bytes((1, 1))  # Cache lags while the range cursor moves.
    ewram[0x1E450 + 0x51A + 3] = 1

    current = snapshot(memory)
    report = validate_battle_snapshot(current)
    menu = observe_menu(current, report)
    cursor = observe_map_cursor(current, report)
    assert menu.family is MenuFamily.UNIT_MOVEMENT
    assert menu.selected_unit is not None, menu.reasons
    assert cursor.status is CursorStatus.AVAILABLE
    assert (cursor.x, cursor.y) == (0, 1)

    # Menu row bytes remain from the previous selector and do not gate movement.
    iwram[0x14B1] = 5
    iwram[0x14B2] = 4
    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))
    cursor = observe_map_cursor(current, validate_battle_snapshot(current))
    assert menu.family is MenuFamily.UNIT_MOVEMENT
    assert menu.selected_unit is not None, menu.reasons
    assert cursor.status is CursorStatus.AVAILABLE

    # An incomplete/invalid graphics loader or ambiguous active selectors must
    # not authorize movement or expose a usable movement cursor.
    for progress in (0, 7, 9):
        pack_into("<I", iwram, 0x1490 + offset, progress)
        current = snapshot(memory)
        report = validate_battle_snapshot(current)
        assert observe_menu(current, report).family is not MenuFamily.UNIT_MOVEMENT
        assert observe_map_cursor(current, report).status is CursorStatus.UNAVAILABLE
    pack_into("<I", iwram, 0x1490 + offset, 8)
    other_offset = ((selector_slot + 1) % 4) * 0x60
    pack_into("<I", iwram, 0x1470 + other_offset, 0x08499B4C)
    pack_into("<I", iwram, 0x1490 + other_offset, 8)
    current = snapshot(memory)
    report = validate_battle_snapshot(current)
    assert observe_menu(current, report).family is not MenuFamily.UNIT_MOVEMENT
    assert observe_map_cursor(current, report).status is CursorStatus.UNAVAILABLE


@pytest.mark.parametrize("selector_slot", range(4))
@pytest.mark.parametrize(
    ("action_ids", "selected_item"),
    [
        ((0, 0x0A), MenuItem.FIRE),
        ((2, 0x0A), MenuItem.CAPTURE),
        ((0, 2, 0x0A), MenuItem.FIRE),
        ((4, 0x0A), MenuItem.OTHER_UNIT_ACTION),
        ((5, 0x0A), MenuItem.LOAD),
        ((5,), MenuItem.LOAD),
        ((6, 0x0A), MenuItem.UNLOAD),
        ((0, 6, 0x0A), MenuItem.FIRE),
        ((0, 6, 7, 0x0A), MenuItem.FIRE),
        ((9, 0x0A), MenuItem.SUPPLY),
        ((6, 9, 0x0A), MenuItem.UNLOAD),
        ((0x0A, 0x0B), MenuItem.WAIT),
        ((0x0A, 0x0C), MenuItem.WAIT),
        ((0x0A,), MenuItem.WAIT),
    ],
)
def test_unit_action_choices_resolve_wait_from_verified_row_ids(
    memory, action_ids: tuple[int, ...], selected_item: MenuItem, selector_slot: int
) -> None:
    _, ewram, iwram = memory
    pack_into("<I", ewram, 0xD610, 0x0849BE38)
    pack_into("<I", iwram, 0x40D8, 0x02022690)
    pack_into("<H", iwram, 0x3334, 4)
    offset = selector_slot * 0x60
    pack_into("<I", iwram, 0x1470 + offset, 0x0848A42C)
    pack_into("<I", iwram, 0x1490 + offset, 0x0849AE28)
    iwram[0x14B1 + offset] = len(action_ids)
    iwram[0x14B2 + offset] = 0
    iwram[0x14A1 + offset : 0x14A1 + offset + len(action_ids)] = bytes(action_ids)
    iwram[0x30F0] = 1
    ewram[0x22690:0x2269C] = bytes((1, 6, 1, 1, 100, 0, 99, 0, 0, 0, 0, 0))
    if 0x0B in action_ids or 0x0C in action_ids:
        ewram[0x22690] = 24
        ewram[0x22691] = 0x26 if 0x0C in action_ids else 0x06
    iwram[0x3140:0x3142] = bytes((1, 1))
    ewram[0x1E450 + 0x51A + 3] = 1
    if 5 in action_ids:
        pack_into("<HH", iwram, 0x33E4, 1, 1)
        ewram[0x226A8:0x226B4] = bytes((7, 0, 1, 1, 100, 0, 99, 0, 0, 0, 0, 0))
    if 6 in action_ids:
        ewram[0x22690] = 22 if 0 in action_ids else 7
        ewram[0x22697] = 2
        if len(action_ids) == 4:
            ewram[0x22698] = 3
    if 9 in action_ids:
        ewram[0x22690] = 7
        ewram[0x226A8:0x226B4] = bytes((1, 0, 2, 1, 100, 0, 99, 0, 0, 0, 0, 0))
        pack_into("<HH", iwram, 0x33E4, 1, 1)

    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))
    assert menu.family is MenuFamily.UNIT_ACTION_CHOICES
    assert menu.items == tuple(
        MenuItem.WAIT
        if item_id == 0x0A
        else MenuItem.FIRE
        if item_id == 0
        else MenuItem.CAPTURE
        if item_id == 2
        else MenuItem.LOAD
        if item_id == 5
        else MenuItem.UNLOAD
        if item_id == 6
        else MenuItem.SUPPLY
        if item_id == 9
        else MenuItem.DIVE
        if item_id == 0x0B
        else MenuItem.RISE
        if item_id == 0x0C
        else MenuItem.OTHER_UNIT_ACTION
        for item_id in action_ids
    )
    assert menu.selected_item is selected_item
    if 0x0B in action_ids or 0x0C in action_ids:
        iwram[0x14B2 + offset] = 1
        current = snapshot(memory)
        sub_menu = observe_menu(current, validate_battle_snapshot(current))
        assert sub_menu.selected_item is (MenuItem.DIVE if 0x0B in action_ids else MenuItem.RISE)
        iwram[0x14B2 + offset] = 0

    # Stale rows in an inactive slot must not create another action menu.
    inactive = ((selector_slot + 1) % 3) * 0x60
    iwram[0x14B1 + inactive] = 1
    iwram[0x14B2 + inactive] = 0
    iwram[0x14A1 + inactive] = 0x0A
    current = snapshot(memory)
    assert observe_menu(current, validate_battle_snapshot(current)).items == menu.items

    # Two matching selectors are ambiguous, so dispatch must stay unavailable.
    pack_into("<I", iwram, 0x1470 + inactive, 0x0848A42C)
    pack_into("<I", iwram, 0x1490 + inactive, 0x0849AE28)
    current = snapshot(memory)
    assert not observe_menu(current, validate_battle_snapshot(current)).actionable
    pack_into("<I", iwram, 0x1470 + inactive, 0)

    current = snapshot(memory)
    assert observe_menu(current, validate_battle_snapshot(current)).actionable

    # A matching object still needs its table signature and a valid selected row.
    pack_into("<I", iwram, 0x1490 + offset, 0)
    current = snapshot(memory)
    assert not observe_menu(current, validate_battle_snapshot(current)).actionable
    pack_into("<I", iwram, 0x1490 + offset, 0x0849AE28)
    iwram[0x14B2 + offset] = len(action_ids)
    current = snapshot(memory)
    assert not observe_menu(current, validate_battle_snapshot(current)).actionable
    iwram[0x14B2 + offset] = 0

    # The byte is a map ID, not an eight-value menu mode.
    iwram[0x3FC2] = 0x53
    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))
    assert menu.family is MenuFamily.UNIT_ACTION_CHOICES
    assert menu.selected_item is selected_item

    if action_ids == (5,):
        ewram[0x226A8] = 0  # No compatible carrier occupies the reached tile.
        current = snapshot(memory)
        assert (
            observe_menu(current, validate_battle_snapshot(current)).family
            is not MenuFamily.UNIT_ACTION_CHOICES
        )

    if 9 in action_ids:
        if 6 in action_ids:
            ewram[0x22697] = 0  # Drop requires cargo.
            current = snapshot(memory)
            assert not observe_menu(current, validate_battle_snapshot(current)).actionable
            ewram[0x22697] = 2
            ewram[0x226A8] = 0  # Supply requires an adjacent ally.
            current = snapshot(memory)
            assert not observe_menu(current, validate_battle_snapshot(current)).actionable
            ewram[0x226A8] = 1
        ewram[0x22690] = 1  # A non-APC must not expose Supply.
        current = snapshot(memory)
        assert MenuItem.SUPPLY not in observe_menu(current, validate_battle_snapshot(current)).items

    layout, _, _ = memory
    rules = list(layout.menu_rules_by_map)
    rules[0x53] = 0x08000000
    current = snapshot((replace(layout, menu_rules_by_map=tuple(rules)), ewram, iwram))
    assert (
        observe_menu(current, validate_battle_snapshot(current)).family
        is not MenuFamily.UNIT_ACTION_CHOICES
    )


def test_missile_silo_launch_row_requires_a_ready_silo_and_capture_unit(memory) -> None:
    _, ewram, iwram = memory
    pack_into("<I", ewram, 0xD610, UNIT_ACTION_MENU_SCRIPT)
    pack_into("<I", iwram, 0x40D8, 0x02022690)
    pack_into("<H", iwram, 0x3334, 4)
    pack_into("<I", iwram, 0x1470, 0x0848A42C)
    pack_into("<I", iwram, 0x1490, 0x0849AE28)
    iwram[0x14B1] = 2
    iwram[0x14B2] = 0
    iwram[0x14A1:0x14A3] = bytes((4, 0x0A))
    iwram[0x30F0] = 1
    pack_into("<HH", iwram, 0x33E4, 1, 1)
    iwram[0x3140:0x3142] = bytes((1, 1))
    ewram[0x22690:0x2269C] = bytes((1, 6, 1, 1, 100, 0, 99, 0, 0, 0, 0, 0))
    ewram[0x1E450 + 0x1432 + 3] = 17
    ewram[0x1E450 + 0x051A + 3] = 1

    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))
    assert menu.family is MenuFamily.UNIT_ACTION_CHOICES
    assert menu.items == (MenuItem.LAUNCH, MenuItem.WAIT)
    assert menu.selected_item is MenuItem.LAUNCH

    iwram[0x14B2] = 1
    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))
    assert menu.selected_item is MenuItem.WAIT

    # Spent silos and non-capture units must not expose Launch.
    ewram[0x1E450 + 0x1432 + 3] = 18
    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))
    assert MenuItem.LAUNCH not in menu.items
    ewram[0x1E450 + 0x1432 + 3] = 17
    ewram[0x22690] = 3
    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))
    assert MenuItem.LAUNCH not in menu.items


@pytest.mark.parametrize(
    ("selector_object", "expected_family", "cursor_available"),
    [
        (0, MenuFamily.SILO_TARGETING, True),
        (0x08489530, MenuFamily.SILO_TUTORIAL, False),
    ],
)
def test_silo_target_prompt_and_cursor_are_observed_only_in_verified_process(
    memory, selector_object, expected_family, cursor_available
) -> None:
    _, ewram, iwram = memory
    pack_into("<I", ewram, 0xD610, SILO_TARGETING_SCRIPT)
    pack_into("<I", ewram, 0xD610 + 0x6C, UNIT_ACTION_MENU_SCRIPT)
    pack_into("<I", iwram, 0x1470, selector_object)
    pack_into("<I", iwram, 0x40D8, 0x02022690)
    pack_into("<H", iwram, 0x3334, 4)
    pack_into("<HH", iwram, 0x33E4, 1, 1)
    iwram[0x30F0] = 1
    iwram[0x3140:0x3142] = bytes((0, 0))
    ewram[0x1E450 + 0x051A] = 1

    current = snapshot(memory)
    report = validate_battle_snapshot(current)
    menu = observe_menu(current, report)
    cursor = observe_map_cursor(current, report)

    assert menu.family is expected_family
    assert menu.selected_unit is not None
    assert cursor.status is (
        CursorStatus.AVAILABLE if cursor_available else CursorStatus.UNAVAILABLE
    )
    if cursor_available:
        assert (cursor.x, cursor.y) == (1, 1)


@pytest.mark.parametrize(("carrier", "cargo"), [(23, 5), (22, 19), (22, 20)])
def test_carrier_load_choice_accepts_compatible_cargo(memory, carrier, cargo) -> None:
    _, ewram, iwram = memory
    pack_into("<I", ewram, 0xD610, UNIT_ACTION_MENU_SCRIPT)
    pack_into("<I", iwram, 0x40D8, 0x02022690)
    pack_into("<H", iwram, 0x3334, 4)
    pack_into("<HH", iwram, 0x33E4, 1, 1)
    pack_into("<I", iwram, 0x1470, 0x0848A42C)
    pack_into("<I", iwram, 0x1490, 0x0849AE28)
    iwram[0x14B1] = 1
    iwram[0x14B2] = 0
    iwram[0x14A1] = 5
    iwram[0x30F0] = 1
    iwram[0x3140:0x3142] = bytes((1, 1))
    ewram[0x22690:0x2269C] = bytes((cargo, 6, 1, 1, 100, 0, 99, 0, 0, 0, 0, 0))
    ewram[0x226A8:0x226B4] = bytes((carrier, 0, 1, 1, 100, 0, 99, 0, 0, 0, 0, 0))
    ewram[0x1E450 + 0x51A + 3] = 1

    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))

    assert menu.family is MenuFamily.UNIT_ACTION_CHOICES
    assert menu.items == (MenuItem.LOAD,)
    assert menu.selected_unit is not None and menu.selected_unit.unit_type == cargo


def test_unload_cursor_uses_observed_source_during_drop_targeting(memory) -> None:
    _, ewram, iwram = memory
    pack_into("<I", ewram, 0xD610, UNIT_ACTION_MENU_SCRIPT)
    pack_into("<I", iwram, 0x40D8, 0x02022690)
    pack_into("<H", iwram, 0x3334, 5)
    pack_into("<HH", iwram, 0x33E4, 1, 1)
    iwram[0x3140:0x3142] = bytes((0, 0))  # The map cursor cache is stale in this mode.
    ewram[0x22690:0x2269C] = bytes((23, 0x16, 1, 1, 100, 0, 99, 2, 0, 0, 0, 4))
    offset = 0x60
    pack_into("<I", iwram, 0x1470 + offset, UNLOAD_TARGETING_SELECTOR)
    pack_into("<I", iwram, 0x1490 + offset, 1)
    iwram[0x14B1 + offset] = 3
    iwram[0x14B2 + offset] = 0
    iwram[0x30F0] = 1
    pack_into("<H", iwram, 0x32D8, 13)
    pack_into("<H", iwram, 0x33EC, 1)
    ewram[0x1E450 + 0x51A + 3] = 1

    current = snapshot(memory)
    report = validate_battle_snapshot(current)
    menu = observe_menu(current, report)
    cursor = observe_map_cursor(current, report)
    assert menu.family is MenuFamily.UNIT_DROP_TARGETING
    assert menu.selected_unit is not None and menu.selected_unit.unit_type == 23
    assert cursor.status is CursorStatus.AVAILABLE
    assert (cursor.x, cursor.y) == (1, 1)


@pytest.mark.parametrize(
    ("carrier_type", "selector_table"),
    [(carrier, target) for carrier in (7, 20, 22, 23) for target in range(4)],
)
@pytest.mark.parametrize("cargo_rows", [0, 1, 3, 5, 255])
@pytest.mark.parametrize("input_state", [4, 5])
@pytest.mark.parametrize("cursor_slot", [2, 3])
def test_single_tile_drop_cursor_uses_live_source_during_cursor_mode(
    memory, carrier_type, selector_table, cargo_rows, input_state, cursor_slot
) -> None:
    _, ewram, iwram = memory
    pack_into("<I", ewram, 0xD610, UNIT_ACTION_MENU_SCRIPT)
    pack_into("<I", iwram, 0x40D8, 0x02022690)
    pack_into("<H", iwram, 0x3334, input_state)
    pack_into("<HH", iwram, 0x33E4, 1, 1)
    iwram[0x3140:0x3142] = bytes((0, 0))  # The cached cursor is stale here too.
    ewram[0x22690:0x2269C] = bytes((carrier_type, 0x16, 1, 1, 100, 0, 99, 2, 0, 0, 0, 4))
    offset = cursor_slot * 0x60
    pack_into("<I", iwram, 0x1470 + offset, UNLOAD_TARGETING_SELECTOR)
    pack_into("<I", iwram, 0x1490 + offset, selector_table)
    iwram[0x14B1 + offset] = cargo_rows
    iwram[0x14A1 + offset : 0x14A4 + offset] = bytes((0, 6, 10))
    iwram[0x14B2 + offset] = 4 if cargo_rows == 5 else 0
    iwram[0x30F0] = 1
    pack_into("<H", iwram, 0x32D8, 13)
    pack_into("<H", iwram, 0x33EC, 1)
    ewram[0x1E450 + 0x51A + 3] = 1

    current = snapshot(memory)
    report = validate_battle_snapshot(current)
    menu = observe_menu(current, report)
    cursor = observe_map_cursor(current, report)
    recognized = (
        input_state == 4 or carrier_type in (22, 23) or cargo_rows == 3 and selector_table == 1
    )
    if not recognized:
        assert menu.family is not MenuFamily.UNIT_DROP_TARGETING
        return
    assert menu.family is MenuFamily.UNIT_DROP_TARGETING
    assert menu.selected_unit is not None and menu.selected_unit.unit_type == carrier_type
    assert cursor.status is CursorStatus.AVAILABLE
    assert (cursor.x, cursor.y) == (1, 1)


@pytest.mark.parametrize("progress", range(9))
@pytest.mark.parametrize("stale_rows", [(6, 2), (2, 0), (255, 255)])
@pytest.mark.parametrize("cursor_slot", [0, 1, 2])
def test_fire_target_mode_requires_initialized_cursor(
    memory, progress, stale_rows, cursor_slot
) -> None:
    _, ewram, iwram = memory
    offset = cursor_slot * 0x60
    pack_into("<I", ewram, 0xD610, 0x0849A9F8)
    pack_into("<I", iwram, 0x40D8, 0x02022690)
    pack_into("<I", iwram, 0x1470 + offset, 0x08499B4C)
    pack_into("<I", iwram, 0x1490 + offset, progress)
    iwram[0x14B1 + offset], iwram[0x14B2 + offset] = stale_rows
    iwram[0x30F0] = 1
    pack_into("<H", iwram, 0x3334, 4)
    pack_into("<HH", iwram, 0x33E4, 0, 1)
    iwram[0x3140:0x3142] = bytes((1, 1))
    ewram[0x22690:0x2269C] = bytes((1, 6, 1, 1, 100, 0, 99, 0, 0, 0, 0, 0))
    ewram[0x1E450 + 0x51A + 3] = 1

    current = snapshot(memory)
    report = validate_battle_snapshot(current)
    menu = observe_menu(current, report)
    cursor = observe_map_cursor(current, report)
    assert report.lifecycle.phase is LifecyclePhase.BATTLE_ENGINE_UNRESOLVED
    if progress < 8:
        assert menu.family is not MenuFamily.UNIT_TARGETING
        assert cursor.status is CursorStatus.UNAVAILABLE
        return
    assert menu.family is MenuFamily.UNIT_TARGETING
    assert menu.selected_unit is not None
    assert cursor.status is CursorStatus.AVAILABLE
    assert (cursor.x, cursor.y) == (0, 1)


def test_fire_target_mode_requires_the_fire_parent(memory) -> None:
    _, _, iwram = memory
    pack_into("<I", iwram, 0x1470, 0x08499B4C)
    pack_into("<I", iwram, 0x1490, 8)
    iwram[0x14B1] = 6
    iwram[0x14B2] = 2
    iwram[0x30F0] = 1
    pack_into("<H", iwram, 0x3334, 4)
    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))
    assert menu.family is MenuFamily.UNRESOLVED


def test_general_command_menu_stays_unresolved_and_does_not_publish_stale_pointer(memory) -> None:
    _, _, iwram = memory
    pack_into("<I", iwram, 0x40D8, 0x02022690)
    iwram[0x30F0] = 1
    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))
    assert menu.family is MenuFamily.UNRESOLVED
    assert menu.selected_unit is None


@pytest.mark.parametrize("map_id", [0, 0x53, 255])
@pytest.mark.parametrize("rule_pointer", [0, 0x08000000])
def test_command_menu_dispatch_uses_rom_rules_for_the_current_map(
    memory, map_id: int, rule_pointer: int
) -> None:
    layout, ewram, iwram = memory
    pack_into("<I", iwram, 0x1470, 0x0848A42C)
    pack_into("<I", iwram, 0x1490, 0x0849AAC0)
    iwram[0x14B1] = 7
    iwram[0x14B2] = 0
    iwram[0x14A1:0x14A8] = bytes((0, 1, 2, 3, 4, 5, 6))
    iwram[0x30F0] = 1
    iwram[0x3FC2] = map_id
    rules = list(layout.menu_rules_by_map)
    rules[map_id] = rule_pointer
    current = snapshot((replace(layout, menu_rules_by_map=tuple(rules)), ewram, iwram))
    menu = observe_menu(current, validate_battle_snapshot(current))
    assert menu.actionable is (True if rule_pointer == 0 else None)
    assert menu.family is (MenuFamily.COMMAND if rule_pointer == 0 else MenuFamily.UNRESOLVED)
    if rule_pointer == 0:
        assert menu.items == (
            MenuItem.CO,
            MenuItem.INTEL,
            MenuItem.POWER,
            MenuItem.SUPER_POWER,
            MenuItem.OPTIONS,
            MenuItem.SAVE,
            MenuItem.END,
        )


@pytest.mark.parametrize("visual_item_id", [4, 7])
def test_options_menu_accepts_live_selector_variants(memory, visual_item_id: int) -> None:
    _, _, iwram = memory
    pack_into("<I", iwram, 0x1470, 0x0848A42C)
    pack_into("<I", iwram, 0x1490, 0x0849AC60)
    iwram[0x14B1] = 5
    iwram[0x14B2] = 1
    iwram[0x14A1:0x14A6] = bytes((0, 1, 2, visual_item_id, 8))
    iwram[0x30F0] = 1
    current = snapshot(memory)

    menu = observe_menu(current, validate_battle_snapshot(current))

    assert menu.family is MenuFamily.OPTIONS
    assert menu.selected_item is MenuItem.YIELD
    assert menu.actionable is True


def test_command_menu_is_found_in_nonfirst_ui_selector_slot(memory) -> None:
    _, _, iwram = memory
    offset = 0x60
    pack_into("<I", iwram, 0x1470 + offset, 0x0848A42C)
    pack_into("<I", iwram, 0x1490 + offset, 0x0849AAC0)
    iwram[0x14B1 + offset] = 7
    iwram[0x14B2 + offset] = 0
    iwram[0x14A1 + offset : 0x14A8 + offset] = bytes((0, 1, 2, 3, 4, 5, 6))
    iwram[0x30F0] = 1
    current = snapshot(memory)

    menu = observe_menu(current, validate_battle_snapshot(current))

    assert menu.family is MenuFamily.COMMAND
    assert menu.selected_item is MenuItem.CO
    assert menu.actionable is True


@pytest.mark.parametrize(
    ("ids", "row", "selected", "expected_items"),
    [
        (
            (0, 1, 4, 5, 6),
            2,
            MenuItem.OPTIONS,
            (MenuItem.CO, MenuItem.INTEL, MenuItem.OPTIONS, MenuItem.SAVE, MenuItem.END),
        ),
        (
            (0, 1, 2, 4, 5, 6),
            2,
            MenuItem.POWER,
            (
                MenuItem.CO,
                MenuItem.INTEL,
                MenuItem.POWER,
                MenuItem.OPTIONS,
                MenuItem.SAVE,
                MenuItem.END,
            ),
        ),
        (
            (0, 1, 2, 3, 4, 5, 6),
            2,
            MenuItem.POWER,
            (
                MenuItem.CO,
                MenuItem.INTEL,
                MenuItem.POWER,
                MenuItem.SUPER_POWER,
                MenuItem.OPTIONS,
                MenuItem.SAVE,
                MenuItem.END,
            ),
        ),
        (
            (0, 1, 2, 3, 4, 5, 6),
            3,
            MenuItem.SUPER_POWER,
            (
                MenuItem.CO,
                MenuItem.INTEL,
                MenuItem.POWER,
                MenuItem.SUPER_POWER,
                MenuItem.OPTIONS,
                MenuItem.SAVE,
                MenuItem.END,
            ),
        ),
    ],
)
def test_live_command_menu_decodes_available_power_rows(
    memory, ids, row, selected, expected_items
) -> None:
    _, _, iwram = memory
    pack_into("<I", iwram, 0x1470, 0x0848A42C)
    pack_into("<I", iwram, 0x1490, 0x0849AAC0)
    iwram[0x14B1] = len(ids)
    iwram[0x14B2] = row
    iwram[0x14A1 : 0x14A1 + len(ids)] = bytes(ids)
    iwram[0x30F0] = 1
    current = snapshot(memory)

    menu = observe_menu(current, validate_battle_snapshot(current))

    assert menu.family is MenuFamily.COMMAND
    assert menu.selected_item is selected
    assert menu.items == expected_items
    assert menu.actionable is True


@pytest.mark.parametrize(
    ("count", "row", "ids"),
    [
        (6, 2, (0, 1, 2, 3, 4, 5)),
        (7, 7, (0, 1, 2, 3, 4, 5, 6)),
        (7, 2, (0, 1, 3, 2, 4, 5, 6)),
    ],
)
def test_power_menu_rejects_unverified_selector_signatures(memory, count, row, ids) -> None:
    _, _, iwram = memory
    pack_into("<I", iwram, 0x1470, 0x0848A42C)
    pack_into("<I", iwram, 0x1490, 0x0849AAC0)
    iwram[0x14B1] = count
    iwram[0x14B2] = row
    iwram[0x14A1 : 0x14A1 + len(ids)] = bytes(ids)
    iwram[0x30F0] = 1
    current = snapshot(memory)

    menu = observe_menu(current, validate_battle_snapshot(current))

    assert menu.family is MenuFamily.UNRESOLVED
    assert menu.selected_item is None
    assert menu.actionable is None


def test_power_menu_rejects_ambiguous_active_selector_objects(memory) -> None:
    _, _, iwram = memory
    for offset in (0, 0x60):
        pack_into("<I", iwram, 0x1470 + offset, 0x0848A42C)
        pack_into("<I", iwram, 0x1490 + offset, 0x0849AAC0)
        iwram[0x14B1 + offset] = 7
        iwram[0x14B2 + offset] = 2
        iwram[0x14A1 + offset : 0x14A8 + offset] = bytes((0, 1, 2, 3, 4, 5, 6))
    iwram[0x30F0] = 1
    current = snapshot(memory)

    menu = observe_menu(current, validate_battle_snapshot(current))

    assert menu.family is MenuFamily.UNRESOLVED
    assert menu.selected_item is None
    assert menu.actionable is None


def test_map_input_menu_does_not_treat_current_pointer_as_selection(memory) -> None:
    pack_into("<I", memory[2], 0x40D8, 0x02022690)
    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))
    assert menu.family is MenuFamily.MAP_INPUT
    assert menu.selected_unit is None


def test_menu_observation_rejects_cross_frame_validation(memory) -> None:
    current = snapshot(memory)
    report = replace(validate_battle_snapshot(current), frame=current.frame + 1)
    with pytest.raises(ValueError, match="same frame"):
        observe_menu(current, report)


@pytest.mark.parametrize(
    "script", [0x08616C54, 0x0849ECE0, 0x08615CB0, 0x084C327C, 0x08615FB4, 0x0849F330]
)
def test_consistent_retained_data_is_unavailable_in_menus_and_results(memory, script) -> None:
    _, ewram, iwram = memory
    pack_into("<I", ewram, 0xD610, script)
    for offset, value in zip((0x40D0, 0x40EC), SCREEN_CALLBACKS, strict=True):
        pack_into("<I", iwram, offset, value)
    report = validate_battle_snapshot(snapshot(memory))
    assert all(
        getattr(report, name).status is ValidationStatus.VALID
        for name in ("geometry", "properties", "players", "units")
    )
    assert not any(report.available(name) for name in BattleStructure)
    with pytest.raises(ValueError, match="Lifecycle phase"):
        report.require_live()


@pytest.mark.parametrize(
    ("script", "markers", "teams", "day_limit", "expected", "controls"),
    [
        (0x08615CB0, (0, 5), (0, 1), None, ("win", "loss"), (1, 1)),
        (0x08615CB0, (5, 0), (0, 1), None, ("loss", "win"), (1, 1)),
        (0x084C327C, (0, 0, 5, 5), (0, 1, 2, 3), 5, ("win", "win", "loss", "loss"), (1,) * 4),
        (0x08615CB0, (0, 0, 5, 5), (0, 0, 1, 1), None, ("win", "win", "loss", "loss"), (1,) * 4),
        (0x084C327C, (0, 0), (0, 1), 5, ("draw", "draw"), (1, 1)),
        (0x084C327C, (0, 0), (0, 1), None, ("unknown", "unknown"), (1, 1)),
        (0x08615CB0, (0, 0), (0, 1), 5, ("unknown", "unknown"), (1, 1)),
        (0x0849D56C, (0, 5), (0, 1), 5, ("unknown", "unknown"), (1, 1)),
        (0x08615CB0, (0, 6), (0, 1), 5, ("unknown", "unknown"), (1, 1)),
        (0x08615CB0, (5, 5), (0, 1), 5, ("unknown", "unknown"), (1, 1)),
        # A computer seat keeps its computer control byte on the result screen.
        (0x08615CB0, (0, 5), (0, 1), None, ("win", "loss"), (1, 2)),
        (0x08615CB0, (5, 0), (0, 1), None, ("loss", "win"), (2, 1)),
    ],
)
def test_versus_result_uses_terminal_records(
    memory, script, markers, teams, day_limit, expected, controls
):
    _, ewram, iwram = memory
    config = FixedMatchConfiguration(
        map_id="four_corners" if len(teams) == 4 else "bean_island",
        player_3_co="andy" if len(teams) == 4 else None,
        player_4_co="max" if len(teams) == 4 else None,
        player_2_team="a" if teams[1] == 0 else "b",
        player_3_team="b" if len(teams) == 4 and teams[2] == 1 else "c",
        player_4_team="b" if len(teams) == 4 and teams[3] == 1 else "d",
        rules=MatchRules(day_limit=day_limit),
    )
    iwram[0x3FC1:0x3FC3] = bytes((3, MAPS_BY_ID[config.map_id].rom_id))
    iwram[0x3FF0] = day_limit or 0
    pack_into("<H", iwram, 0x4080, 5)
    for slot, (marker, team, control) in enumerate(zip(markers, teams, controls, strict=True), 1):
        base = 0x23284 + slot * 60
        pack_into("<H", ewram, base + 0x14, marker)
        ewram[base + 0x1A] = slot
        ewram[base + 0x1B] = control
        ewram[base + 0x2A] = team
    live_state = decode_snapshot(snapshot(memory), versus=config)
    assert live_state.versus_result is None
    assert live_state.versus_final_day is None
    pack_into("<I", ewram, 0xD610, script)
    for offset, value in zip((0x40D0, 0x40EC), SCREEN_CALLBACKS, strict=True):
        pack_into("<I", iwram, offset, value)
    current = snapshot(memory)
    assert decode_snapshot(current).versus_result is None
    state = decode_snapshot(current, versus=config)
    assert state.battle.value is None
    assert state.versus_result is not None
    assert tuple(entry.slot for entry in state.versus_result) == config.player_slots
    assert tuple(entry.outcome for entry in state.versus_result) == expected
    invalid_markers = all(markers) or any(marker > 5 for marker in markers)
    assert state.versus_final_day == (None if script == 0x0849D56C or invalid_markers else 5)

    # An otherwise recognizable result cannot be mapped onto a different team roster.
    ewram[0x23284 + 60 + 0x2A] = 3
    mismatched_state = decode_snapshot(snapshot(memory), versus=config)
    result = mismatched_state.versus_result
    assert result is not None and all(entry.outcome == "unknown" for entry in result)
    assert mismatched_state.versus_final_day is None


def test_live_versus_stats_use_owned_income_properties_and_include_cargo_value(memory):
    _, ewram, iwram = memory
    ewram[0x22690] = 7
    ewram[0x22697] = 2
    ewram[0x2269C:0x226A8] = bytes([1, 8, 0, 0, 100, 0, 99, 0, 0, 0, 0, 0])
    pack_into("<I", ewram, 0x23284 + 60, 7500)
    config = FixedMatchConfiguration(rules=MatchRules(starting_funds=1500))
    stats = decode_snapshot(snapshot(memory), versus=config).versus_stats
    assert stats is not None
    red, blue = stats
    assert (red.unit_count, red.unit_value) == (1, 6000)
    assert (red.property_count, red.income, red.funds) == (1, 1500, 7500)
    assert (blue.unit_count, blue.unit_value, blue.funds) == (1, 1000, 0)
    for fog_byte in (1, 255):
        iwram[0x3FCD] = fog_byte
        assert decode_snapshot(snapshot(memory), versus=config).versus_stats is None


def test_terminal_versus_stats_leave_unvalidated_unit_totals_unavailable(memory):
    _, ewram, iwram = memory
    config = FixedMatchConfiguration()
    iwram[0x3FC1:0x3FC3] = bytes((3, MAPS_BY_ID[config.map_id].rom_id))
    ewram[0x23284 + 120 + 0x1B] = 1
    pack_into("<H", ewram, 0x23284 + 120 + 0x14, 1)
    pack_into("<I", ewram, 0xD610, 0x08615CB0)
    for offset, value in zip((0x40D0, 0x40EC), SCREEN_CALLBACKS, strict=True):
        pack_into("<I", iwram, offset, value)
    ewram[0x22690] = 255
    terminal = decode_snapshot(snapshot(memory), versus=config)
    assert terminal.battle.value is None
    assert terminal.versus_stats is not None
    assert all(
        stat.unit_count is None and stat.unit_value is None for stat in terminal.versus_stats
    )
    assert all(stat.property_count == 1 and stat.income == 1000 for stat in terminal.versus_stats)
    iwram[0x3FCD] = 1
    assert decode_snapshot(snapshot(memory), versus=config).versus_stats is None


@pytest.mark.parametrize("state", [5, 9, 12, 14])
def test_consistent_arrays_do_not_make_entry_gaps_or_computer_turns_live(memory, state) -> None:
    pack_into("<H", memory[2], 0x32D8, state)
    assert not validate_battle_snapshot(snapshot(memory)).can_decode_live


def test_valid_structures_stay_unavailable_through_combat_and_cleanup(memory) -> None:
    _, ewram, iwram = memory
    assert validate_battle_snapshot(snapshot(memory)).can_decode_live
    for callbacks in (BATTLE_CALLBACKS, ANIMATION_CALLBACKS, BATTLE_CALLBACKS):
        for offset, value in zip((0x40D0, 0x40EC), callbacks, strict=True):
            pack_into("<I", iwram, offset, value)
        pack_into("<I", ewram, 0xD610, 0x0849A9F8)
        pack_into("<I", ewram, 0xD67C, 0x0849FEF8)
        report = validate_battle_snapshot(snapshot(memory))
        assert report.lifecycle.phase is LifecyclePhase.BATTLE_COMBAT
        assert all(
            getattr(report, field.value).status is ValidationStatus.VALID
            for field in BattleStructure
        )
        assert not any(report.available(field) for field in BattleStructure)
        with pytest.raises(ValueError, match="battle_combat"):
            report.require_live()

    pack_into("<I", ewram, 0xD610, 0)
    pack_into("<I", ewram, 0xD67C, 0)
    pack_into("<H", iwram, 0x3334, 4)
    for state in (16, 13):
        pack_into("<H", iwram, 0x32D8, state)
        assert not validate_battle_snapshot(snapshot(memory)).can_decode_live
    pack_into("<H", iwram, 0x3334, 0)
    report = validate_battle_snapshot(snapshot(memory))
    assert report.can_decode_live
    report.require_live()


@pytest.mark.parametrize("script", [0x0849FEF8, 0x0849FFB0])
def test_computer_combat_is_unavailable_even_without_a_fire_parent(memory, script) -> None:
    pack_into("<I", memory[1], 0xD610, script)
    pack_into("<H", memory[2], 0x32D8, 14)
    report = validate_battle_snapshot(snapshot(memory))
    assert report.lifecycle.phase is LifecyclePhase.BATTLE_COMBAT
    assert not report.can_decode_live


@pytest.mark.parametrize("active_power", [1, 2])
def test_power_sequence_blocks_valid_arrays_but_active_power_does_not(memory, active_power) -> None:
    _, ewram, _ = memory
    ewram[0x23284 + 60 + 0x1E] = active_power
    pack_into("<I", ewram, 0xD610, 0x0849D77C)
    report = validate_battle_snapshot(snapshot(memory))
    assert report.lifecycle.phase is LifecyclePhase.BATTLE_POWER
    assert all(
        getattr(report, field.value).status is ValidationStatus.VALID for field in BattleStructure
    )
    assert not report.can_decode_live
    pack_into("<I", ewram, 0xD610, 0)
    assert validate_battle_snapshot(snapshot(memory)).can_decode_live


def test_resume_and_process_free_dialogues_require_the_normal_controller(memory) -> None:
    # Resumed battle arrays can be valid before state 12 advances to state 13.
    for state, lock_count in ((12, 1), (12, 0), (13, 1)):
        pack_into("<H", memory[2], 0x32D8, state)
        memory[2][0x30F0] = lock_count
        report = validate_battle_snapshot(snapshot(memory))
        assert all(
            getattr(report, field.value).status is ValidationStatus.VALID
            for field in BattleStructure
        )
        assert not report.can_decode_live
    memory[2][0x30F0] = 0
    assert validate_battle_snapshot(snapshot(memory)).can_decode_live


@pytest.mark.parametrize("width,height", [(0, 0), (49, 15), (48, 39), (65535, 65535)])
def test_unsupported_dimensions_stop_dependent_reads(memory, width, height) -> None:
    pack_into("<HH", memory[1], 0x1E450, width, height)
    report = validate_battle_snapshot(snapshot(memory))
    assert not report.available(BattleStructure.GEOMETRY)
    assert report.properties.status is ValidationStatus.UNKNOWN
    assert report.units.status is ValidationStatus.UNKNOWN


def test_bad_row_offset_never_gets_followed(memory) -> None:
    pack_into("<H", memory[1], 0x225CC, 65535)
    report = validate_battle_snapshot(snapshot(memory))
    assert report.geometry.status is ValidationStatus.INVALID
    assert not report.can_decode_live


@pytest.mark.parametrize("tile", [4, 1024, 65535])
def test_tile_lookup_bounds_and_terrain_mismatch(memory, tile) -> None:
    pack_into("<H", memory[1], 0x1EE72, tile)
    assert validate_battle_snapshot(snapshot(memory)).geometry.status is ValidationStatus.INVALID


def test_deferred_campaign_terrain_remains_unknown(memory) -> None:
    pack_into("<H", memory[1], 0x1EE72, 5)
    memory[1][0x1F882] = 9
    assert validate_battle_snapshot(snapshot(memory)).geometry.status is ValidationStatus.UNKNOWN


def test_missing_sentinel_is_bounded(memory) -> None:
    memory[2][0x3158:0x32C0] = bytes(0x168)
    report = validate_battle_snapshot(snapshot(memory))
    assert report.properties.status is ValidationStatus.INVALID
    assert any("92-slot" in reason for reason in report.properties.reasons)


def test_inactive_property_holes_and_trailing_stale_records_are_ignored(memory) -> None:
    table = memory[2]
    table[0x3154:0x3164] = bytes(
        [0, 255, 255, 255, 0x46, 1, 1, 255, 0xFF, 255, 255, 255, 0x26, 255, 255, 0]
    )
    assert validate_battle_snapshot(snapshot(memory)).properties.status is ValidationStatus.VALID


@pytest.mark.parametrize(
    "record", [bytes([0x46, 0, 0, 0]), bytes([0x26, 0, 0, 0]), bytes([0x46, 2, 1, 0]), bytes(4)]
)
def test_property_ownership_duplicates_coordinates_and_coverage(memory, record) -> None:
    memory[2][0x3154:0x3158] = record
    assert validate_battle_snapshot(snapshot(memory)).properties.status is ValidationStatus.INVALID


@pytest.mark.parametrize("offset,value", [(0x1A, 4), (0x1E, 3), (0x2A, 4)])
def test_player_slot_power_and_team_checks(memory, offset, value) -> None:
    memory[1][0x232C0 + offset] = value
    assert validate_battle_snapshot(snapshot(memory)).players.status is ValidationStatus.INVALID


def test_inactive_player_bytes_are_ignored_but_owners_cannot_reference_them(memory) -> None:
    record = 0x23284 + 4 * 60
    memory[1][record : record + 60] = bytes([255]) * 60
    memory[1][record + 0x1B] = 0
    assert validate_battle_snapshot(snapshot(memory)).players.status is ValidationStatus.VALID
    memory[1][0x23284 + 2 * 60 + 0x1B] = 0
    report = validate_battle_snapshot(snapshot(memory))
    assert report.properties.status is ValidationStatus.INVALID
    assert report.units.status is ValidationStatus.INVALID


def test_corrupt_turn_pointer_is_not_followed(memory) -> None:
    pack_into("<H", memory[2], 0x33EC, 65535)
    report = validate_battle_snapshot(snapshot(memory))
    assert not report.can_decode_live
    with pytest.raises(ValueError, match="bounded player table"):
        report.require_live()


def test_defeated_current_player_cannot_be_used_as_a_live_turn(memory) -> None:
    pack_into("<H", memory[1], 0x232C0 + 0x14, 1)
    assert not validate_battle_snapshot(snapshot(memory)).can_decode_live


@pytest.mark.parametrize("offset,value", [(2, 2), (4, 0), (4, 127), (5, 160)])
def test_bad_unit_coordinates_health_and_capture_progress(memory, offset, value) -> None:
    memory[1][0x22690 + offset] = value
    assert validate_battle_snapshot(snapshot(memory)).units.status is ValidationStatus.INVALID


def test_empty_units_ignore_stale_bytes_and_unknown_types_fail_closed(memory) -> None:
    memory[1][0x2269C:0x226A8] = bytes([0] + [255] * 11)
    assert validate_battle_snapshot(snapshot(memory)).units.status is ValidationStatus.VALID
    memory[1][0x22690] = 255
    assert validate_battle_snapshot(snapshot(memory)).units.status is ValidationStatus.UNKNOWN


def test_blue_cargo_is_a_global_index_and_need_not_share_current_coordinates(memory) -> None:
    raw = memory[1]
    raw[0x22990] = 7
    raw[0x22997] = 66
    raw[0x2299C:0x229A8] = bytes([1, 0, 0, 0, 100, 0, 99, 0, 0, 0, 0, 0])
    assert validate_battle_snapshot(snapshot(memory)).units.status is ValidationStatus.VALID


@pytest.mark.parametrize("ref", [1, 64, 65, 66, 115, 255])
def test_bad_cargo_foreign_reserved_empty_self_and_out_of_range_references(memory, ref) -> None:
    memory[1][0x22990] = 7
    memory[1][0x22997] = ref
    assert validate_battle_snapshot(snapshot(memory)).units.status is ValidationStatus.INVALID


def test_cargo_cycles_are_rejected(memory) -> None:
    raw = memory[1]
    raw[0x22690] = 7
    raw[0x22697] = 2
    raw[0x2269C:0x226A8] = bytes([7, 0, 0, 0, 100, 0, 99, 1, 0, 0, 0, 0])
    assert any("cycle" in r for r in validate_battle_snapshot(snapshot(memory)).units.reasons)


def test_duplicate_passenger_references_are_rejected(memory) -> None:
    raw = memory[1]
    raw[0x22690] = 23
    raw[0x22697:0x22699] = bytes([2, 2])
    raw[0x2269C:0x226A8] = bytes([1, 0, 0, 0, 100, 0, 99, 0, 0, 0, 0, 0])
    report = validate_battle_snapshot(snapshot(memory))
    assert any("more than once" in reason for reason in report.units.reasons)


@pytest.mark.parametrize("slot", [0, 51, 63])
def test_units_in_reserved_slots_are_unavailable(memory, slot) -> None:
    offset = 0x22684 + slot * 12
    memory[1][offset : offset + 12] = memory[1][0x22690:0x2269C]
    assert validate_battle_snapshot(snapshot(memory)).units.status is ValidationStatus.UNKNOWN


def test_largest_observed_retail_area_fits_the_bounded_arrays(memory) -> None:
    raw = memory[1]
    pack_into("<HH", raw, 0x1E450, 46, 28)
    pack_into("<28H", raw, 0x225CA, *(y * 46 for y in range(28)))
    pack_into("<1288H", raw, 0x1EE72, *([1] * 1288))
    raw[0x1F882:0x1FD8A] = bytes([1]) * 1288
    memory[2][0x3150] = 255
    report = validate_battle_snapshot(snapshot(memory))
    assert report.can_decode_live
    assert report.geometry.count == 1288


def test_eighty_eight_observed_properties_fit_below_the_reader_bound(memory) -> None:
    raw, control = memory[1], memory[2]
    pack_into("<HH", raw, 0x1E450, 11, 8)
    pack_into("<8H", raw, 0x225CA, *(y * 11 for y in range(8)))
    pack_into("<88H", raw, 0x1EE72, *([2] * 88))
    raw[0x1F882:0x1F8DA] = bytes([6]) * 88
    for index in range(88):
        offset = 0x3150 + index * 4
        control[offset : offset + 4] = bytes([6, index % 11, index // 11, 0])
    control[0x3150 + 88 * 4] = 255
    report = validate_battle_snapshot(snapshot(memory))
    assert report.can_decode_live
    assert report.properties.count == 88


def test_unknown_rom_pointers_and_truncated_snapshots_are_rejected(memory, tmp_path) -> None:
    layout = memory[0]
    with pytest.raises(ValueError, match="pointers"):
        replace(layout, unit_base=layout.unit_base + 4)
    with pytest.raises(UnsupportedRomError):
        replace(layout, profile=replace(layout.profile, sha256="0" * 64))
    with pytest.raises(ValueError, match="complete"):
        replace(snapshot(memory), iwram=b"")
    rom = tmp_path / "unknown.gba"
    rom.write_bytes(b"not a supported ROM")
    with pytest.raises(UnsupportedRomError):
        load_battle_layout(rom)


class SnapshotBridge(LuaBridgeClient):
    def __init__(self, source: BattleMemorySnapshot, *, drift: bool, truncate: bool) -> None:
        super().__init__()
        self.source = source
        self.drift = drift
        self.truncate = truncate
        self.reads = 0
        self.final_drift = False

    async def advance_frames(self, frames: int) -> int:
        return self.source.frame + int(self.final_drift and self.reads > 0)

    async def read_memory_snapshot(self, ranges: list[tuple[int, int]]) -> MemorySnapshot:
        self.reads += 1
        values = tuple(self.source.read(address, size) for address, size in ranges)
        if self.truncate:
            values = tuple(value[:-1] for value in values)
        return MemorySnapshot(self.source.frame + int(self.drift), values)


@pytest.mark.parametrize("drift,truncate", [(True, False), (False, True)])
def test_capture_rejects_frame_drift_and_incomplete_reads(memory, drift, truncate) -> None:
    bridge = SnapshotBridge(snapshot(memory), drift=drift, truncate=truncate)
    with pytest.raises(BridgeError):
        asyncio.run(capture_battle_snapshot(bridge, memory[0]))


def test_capture_round_trip(memory) -> None:
    original = snapshot(memory)
    bridge = SnapshotBridge(original, drift=False, truncate=False)
    captured = asyncio.run(capture_battle_snapshot(bridge, memory[0]))
    assert captured == original


@pytest.mark.parametrize("locked", [False, True])
def test_compact_lifecycle_probe_matches_full_snapshot(memory, locked) -> None:
    memory[2][0x30F0] = int(locked)
    original = snapshot(memory)
    bridge = SnapshotBridge(original, drift=False, truncate=False)
    frame, phase = asyncio.run(capture_lifecycle_phase(bridge))
    assert bridge.reads == 1
    assert frame == original.frame
    assert phase is validate_battle_snapshot(original).lifecycle.phase


def test_capture_uses_one_request_on_bridges_with_battle_ram(memory) -> None:
    original = snapshot(memory)

    class BulkBridge(SnapshotBridge):
        async def read_battle_ram(self) -> MemorySnapshot:
            self.reads += 1
            return MemorySnapshot(self.source.frame, (self.source.ewram, self.source.iwram))

        async def advance_frames(self, frames: int) -> int:
            pytest.fail("The bulk snapshot already supplies the paused frame")

    bridge = BulkBridge(original, drift=False, truncate=False)
    bridge.supports_battle_ram = True
    assert asyncio.run(capture_battle_snapshot(bridge, memory[0])) == original
    assert bridge.reads == 1


def test_capture_checks_frame_again_after_the_last_read(memory) -> None:
    bridge = SnapshotBridge(snapshot(memory), drift=False, truncate=False)
    bridge.final_drift = True
    with pytest.raises(BridgeError, match="changed frames"):
        asyncio.run(capture_battle_snapshot(bridge, memory[0]))


def test_fire_target_mode_rejects_ambiguous_initialized_cursor_slots(memory):
    _, ewram, iwram = memory
    pack_into("<I", ewram, 0xD610, 0x0849A9F8)
    pack_into("<I", iwram, 0x1470, 0x08499B4C)
    pack_into("<H", iwram, 0x1490, 8)
    iwram[0x30F0] = 1
    pack_into("<H", iwram, 0x3334, 4)
    current = snapshot(memory)
    assert (
        observe_menu(current, validate_battle_snapshot(current)).family is MenuFamily.UNIT_TARGETING
    )
    pack_into("<I", iwram, 0x1470 + 0x60, 0x08499B4C)
    pack_into("<H", iwram, 0x1490 + 0x60, 8)
    current = snapshot(memory)
    assert (
        observe_menu(current, validate_battle_snapshot(current)).family
        is not MenuFamily.UNIT_TARGETING
    )


@pytest.mark.parametrize("tile,terrain", [(471, 0x8A), (472, 0x8B)])
def test_yellow_airport_and_port_tiles_are_supported(memory, tile, terrain):
    from dataclasses import replace

    table = bytearray(memory[0].terrain_by_tile)
    table[tile] = terrain
    layout = replace(memory[0], terrain_by_tile=bytes(table))
    pack_into("<H", memory[1], 0x1EE72, tile)
    memory[1][0x1F882] = terrain
    updated = (layout, memory[1], memory[2])
    assert validate_battle_snapshot(snapshot(updated)).geometry.status is ValidationStatus.VALID


def test_cruiser_cargo_links_decode_both_copter_types(memory) -> None:
    raw = memory[1]
    raw[0x22690] = 22
    raw[0x22697:0x22699] = bytes((2, 3))
    for reference, kind in ((2, 19), (3, 20)):
        address = 0x22684 + reference * 12
        raw[address : address + 12] = bytes((kind, 8, 0, 0, 100, 0, 99, 0, 0, 0, 0, 0))
    decoded = decode_snapshot(snapshot(memory))
    assert decoded.battle.value is not None, decoded.battle.reasons
    cruiser = next(unit for unit in decoded.battle.value.units if unit.reference == 1)
    assert cruiser.cargo_references == (2, 3)


@pytest.mark.parametrize("action_ids", [(6, 10), (10,)])
@pytest.mark.parametrize("carrier_type", [22, 23], ids=["cruiser", "lander"])
def test_post_drop_continuation_menu(memory, action_ids, carrier_type) -> None:
    _, ewram, iwram = memory
    pack_into("<I", ewram, 0xD610, UNIT_ACTION_MENU_SCRIPT)
    pack_into("<I", iwram, 0x40D8, 0x02022690)
    pack_into("<H", iwram, 0x3334, 5)
    offset = 0x60
    pack_into("<I", iwram, 0x1470 + offset, 0x0848A42C)
    pack_into("<I", iwram, 0x1490 + offset, 0x0849AE28)
    iwram[0x14B1 + offset] = len(action_ids)
    iwram[0x14B2 + offset] = 0
    iwram[0x14A1 + offset : 0x14A1 + offset + len(action_ids)] = bytes(action_ids)
    iwram[0x30F0] = 1
    ewram[0x22690:0x2269C] = bytes(
        (carrier_type, 6, 1, 1, 100, 0, 99, 2 if 6 in action_ids else 0, 0, 0, 0, 0)
    )
    ewram[0x1E450 + 0x51A + 3] = 1
    current = snapshot(memory)
    menu = observe_menu(current, validate_battle_snapshot(current))
    assert menu.family is MenuFamily.UNIT_ACTION_CHOICES
    assert menu.items == ((MenuItem.UNLOAD, MenuItem.WAIT) if 6 in action_ids else (MenuItem.WAIT,))
    ewram[0x22690] = 1
    assert (
        observe_menu(snapshot(memory), validate_battle_snapshot(snapshot(memory))).family
        is not MenuFamily.UNIT_ACTION_CHOICES
    )
