"""ROM-independent validation for bounded action navigation."""

import asyncio
from dataclasses import replace
from typing import cast
from uuid import uuid4

import pytest
from test_state_validation import memory as memory  # noqa: PLC0414 -- re-export pytest fixture
from test_state_validation import snapshot

from aw2_lab.action_navigation import (
    ActionNavigator,
    NavigationError,
    NavigationLimits,
    validate_path,
)
from aw2_lab.bridge import CursorBatchResult, LuaBridgeClient
from aw2_lab.lifecycle import BattleDecodeSafety, LifecyclePhase
from aw2_lab.match_observation import MatchObservationTracker
from aw2_lab.production_rules import PRODUCTION_BY_TERRAIN
from aw2_lab.state_decoder import decode_snapshot
from aw2_lab.state_model import (
    GameState,
    ObservedValue,
    ValueStatus,
    VersusOutcome,
    VersusPlayerResult,
)
from aw2_lab.state_validation import BattleMemorySnapshot
from aw2_lab.ui_state import (
    CURSOR_CACHE_MISMATCH,
    CursorStatus,
    MenuFamily,
    MenuItem,
    MenuObservation,
    SelectedUnitObservation,
)


def test_validate_path_accepts_empty_and_adjacent_routes() -> None:
    assert validate_path((), start=(1, 1), width=3, height=3) == ()
    assert validate_path(((1, 2), (2, 2)), start=(1, 1), width=3, height=3) == (
        (1, 2),
        (2, 2),
    )


@pytest.mark.parametrize(
    ("path", "start", "width", "height", "message"),
    [
        (((2, 1),), (0, 1), 3, 3, "adjacent"),
        (((3, 1),), (1, 1), 3, 3, "outside"),
        (((True, 1),), (0, 1), 3, 3, "integer pairs"),
        ((), (0, 0), 0, 3, "dimensions"),
    ],
)
def test_validate_path_rejects_invalid_shape(
    path, start, width: int, height: int, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        validate_path(path, start=start, width=width, height=height)


def test_navigation_limits_reject_unbounded_or_invalid_values() -> None:
    with pytest.raises(ValueError):
        NavigationLimits(frame_budget=0)
    with pytest.raises(ValueError):
        NavigationLimits(wall_timeout=0)


@pytest.mark.parametrize("row_changes_on_release", [False, True])
def test_artillery_purchase_checks_each_row_and_rechecks_before_confirming(
    memory, monkeypatch, row_changes_on_release
) -> None:
    limits = NavigationLimits(wall_timeout=15, resolution_wall_timeout=60)
    real_timeout = asyncio.timeout
    timeouts = []

    def record_timeout(delay):
        timeouts.append(delay)
        return real_timeout(delay)

    monkeypatch.setattr(asyncio, "timeout", record_timeout)
    initial = decode_snapshot(snapshot(memory))
    menu = MenuObservation(
        initial.frame,
        MenuFamily.PRODUCTION_CHOICES,
        production_unit_types=PRODUCTION_BY_TERRAIN[14].unit_types,
        selected_production_index=0,
    )

    class PurchaseBridge:
        frame = initial.frame
        row = 0
        confirmed = False
        observations = 0

        async def observe(self) -> GameState:
            self.observations += 1
            current_menu = (
                MenuObservation(self.frame, MenuFamily.MAP_INPUT)
                if self.confirmed
                else replace(menu, frame=self.frame, selected_production_index=self.row)
            )
            return replace(
                initial,
                frame=self.frame,
                validation=replace(initial.validation, frame=self.frame),
                ui=replace(
                    initial.ui,
                    frame=self.frame,
                    map_cursor=replace(initial.ui.map_cursor, frame=self.frame),
                    menu=current_menu,
                ),
            )

        async def advance_frames(self, frames: int) -> int:
            if row_changes_on_release and self.row == 7 and frames == limits.input_gap_frames:
                self.row = 6
            self.frame += frames
            return self.frame

        async def press_keys(self, keys: int, frames: int) -> int:
            if keys == 128:
                self.row += 1
            else:
                assert keys == 1
                assert menu.production_unit_types[self.row] == 10
                self.confirmed = True
            return await self.advance_frames(frames)

    bridge = PurchaseBridge()
    navigator = ActionNavigator(bridge, bridge.observe, limits=limits)

    if row_changes_on_release:
        with pytest.raises(NavigationError, match="Menu input changed before confirm-purchase"):
            asyncio.run(navigator.choose_purchase_unit(10))
        assert [event.name for event in navigator.inputs] == ["purchase-menu-down"] * 7
        assert not bridge.confirmed
        return

    result = asyncio.run(navigator.choose_purchase_unit(10))
    assert result.ui.menu.family is MenuFamily.MAP_INPUT
    assert [event.name for event in navigator.inputs] == ["purchase-menu-down"] * 7 + [
        "confirm-purchase"
    ]
    assert bridge.observations == 10
    assert timeouts == [limits.resolution_wall_timeout]


@pytest.mark.parametrize("scenario", ["playable", "terminal", "row", "drift", "cursor_unsettled"])
def test_end_turn_probes_transition_and_verifies_full_boundary(
    memory, monkeypatch, scenario
) -> None:
    initial = decode_snapshot(snapshot(memory))
    start = initial.frame
    boundary_frame = start + 93
    final_phase = (
        LifecyclePhase.VICTORY_PRESENTATION
        if scenario == "terminal"
        else LifecyclePhase.BATTLE_PLAYER_TURN
    )
    full_frames = []
    probe_frames = []

    class TurnBridge:
        frame = start
        pressed = False

        async def observe(self) -> GameState:
            full_frames.append(self.frame)
            ready = self.frame >= boundary_frame
            cursor = replace(initial.ui.map_cursor, frame=self.frame)
            if scenario == "cursor_unsettled" and self.frame == boundary_frame:
                cursor = replace(
                    cursor,
                    status=CursorStatus.UNAVAILABLE,
                    x=None,
                    y=None,
                    reasons=(CURSOR_CACHE_MISMATCH,),
                )
            menu = (
                MenuObservation(
                    self.frame,
                    MenuFamily.UNRESOLVED if scenario == "terminal" else MenuFamily.MAP_INPUT,
                )
                if ready
                else MenuObservation(
                    self.frame,
                    MenuFamily.COMMAND if not self.pressed else MenuFamily.UNRESOLVED,
                    selected_item=MenuItem.OPTIONS
                    if scenario == "row" and self.frame > start
                    else MenuItem.END,
                    actionable=not self.pressed,
                )
            )
            return replace(
                initial,
                frame=self.frame,
                validation=replace(
                    initial.validation,
                    frame=self.frame,
                    lifecycle=replace(
                        initial.lifecycle,
                        phase=final_phase if ready else LifecyclePhase.BATTLE_ENGINE_UNRESOLVED,
                    ),
                ),
                ui=replace(
                    initial.ui,
                    frame=self.frame,
                    map_cursor=cursor,
                    menu=menu,
                ),
            )

        async def advance_frames(self, frames: int) -> int:
            self.frame += frames
            return self.frame

        async def press_keys(self, keys: int, frames: int) -> int:
            assert keys == 1
            self.pressed = True
            return await self.advance_frames(frames)

        async def set_keys(self, keys: int) -> int:
            assert keys == 0 and scenario == "cursor_unsettled"
            return keys

    async def probe(bridge):
        probe_frames.append(bridge.frame)
        return (
            bridge.frame + int(scenario == "drift"),
            final_phase
            if bridge.frame == boundary_frame
            else LifecyclePhase.BATTLE_ENGINE_UNRESOLVED,
        )

    monkeypatch.setattr("aw2_lab.action_navigation.capture_lifecycle_phase", probe)
    bridge = TurnBridge()
    navigator = ActionNavigator(bridge, bridge.observe)
    if scenario == "row":
        with pytest.raises(NavigationError, match="Menu input changed before confirm-end-turn"):
            asyncio.run(navigator.confirm_end_turn())
        assert not bridge.pressed
        assert not probe_frames
    elif scenario == "drift":
        with pytest.raises(NavigationError, match="Lifecycle probe does not match polling frame"):
            asyncio.run(navigator.confirm_end_turn())
        assert probe_frames == [start + 63]
        assert full_frames[-1] == start + 63
    else:
        result = asyncio.run(navigator.confirm_end_turn())
        assert result.lifecycle.phase is final_phase
        assert probe_frames == [start + 63, boundary_frame]
        expected_frames = [start, start + 2, start + 33, boundary_frame]
        if scenario == "cursor_unsettled":
            expected_frames.append(boundary_frame + 1)
            assert result.ui.map_cursor.status is CursorStatus.AVAILABLE
        assert full_frames == expected_frames


def test_confirm_end_turn_offers_every_polled_state_to_identity_sampler(
    memory, monkeypatch
) -> None:
    initial = decode_snapshot(snapshot(memory))
    start = initial.frame
    boundary_frame = start + 93
    full_frames: list[int] = []

    class TurnBridge:
        frame = start
        pressed = False

        async def observe(self) -> GameState:
            full_frames.append(self.frame)
            ready = self.frame >= boundary_frame
            menu = (
                MenuObservation(self.frame, MenuFamily.MAP_INPUT)
                if ready
                else MenuObservation(
                    self.frame,
                    MenuFamily.COMMAND if not self.pressed else MenuFamily.UNRESOLVED,
                    selected_item=MenuItem.END,
                    actionable=not self.pressed,
                )
            )
            return replace(
                initial,
                frame=self.frame,
                validation=replace(
                    initial.validation,
                    frame=self.frame,
                    lifecycle=replace(
                        initial.lifecycle,
                        phase=LifecyclePhase.BATTLE_PLAYER_TURN
                        if ready
                        else LifecyclePhase.BATTLE_ENGINE_UNRESOLVED,
                    ),
                ),
                ui=replace(
                    initial.ui,
                    frame=self.frame,
                    map_cursor=replace(initial.ui.map_cursor, frame=self.frame),
                    menu=menu,
                ),
            )

        async def advance_frames(self, frames: int) -> int:
            self.frame += frames
            return self.frame

        async def press_keys(self, keys: int, frames: int) -> int:
            assert keys == 1
            self.pressed = True
            return await self.advance_frames(frames)

    async def probe(bridge):
        return (
            bridge.frame,
            LifecyclePhase.BATTLE_PLAYER_TURN
            if bridge.frame >= boundary_frame
            else LifecyclePhase.BATTLE_ENGINE_UNRESOLVED,
        )

    monkeypatch.setattr("aw2_lab.action_navigation.capture_lifecycle_phase", probe)
    bridge = TurnBridge()
    snapshot_sentinel = object()

    async def observe_snapshot():
        return await bridge.observe(), cast(BattleMemorySnapshot, snapshot_sentinel)

    navigator = ActionNavigator(bridge, bridge.observe, snapshot_observer=observe_snapshot)
    sampled: list[GameState] = []
    sampled_snapshots: list[object] = []

    async def sample(state: GameState, snapshot: BattleMemorySnapshot | None) -> bool:
        sampled.append(state)
        sampled_snapshots.append(snapshot)
        return True

    result = asyncio.run(navigator.confirm_end_turn(identity_sampler=sample))

    assert result.frame == boundary_frame
    # The pre-End observation is not offered; every polled snapshot inside the
    # resolution wait is, including the non-candidate lifecycle probe poll.
    assert [state.frame for state in sampled] == [start + 63, boundary_frame]
    # Every offered state carries the snapshot captured for its own frame.
    assert sampled_snapshots == [snapshot_sentinel, snapshot_sentinel]
    # Sampling polls keep the watchdog's cached failure context current.
    assert navigator._last_state is not None
    assert navigator._last_state.frame == boundary_frame
    assert full_frames == [start, start + 2, start + 33, start + 63, boundary_frame]


def test_identity_sampling_requires_a_snapshot_observer() -> None:
    async def observe() -> GameState:
        raise AssertionError("Navigation must not observe without a snapshot observer")

    async def sample(state: GameState, snapshot: BattleMemorySnapshot | None) -> bool:
        raise AssertionError("Sampling must not run without a snapshot observer")

    navigator = ActionNavigator(cast(LuaBridgeClient, None), observe)
    with pytest.raises(ValueError, match="snapshot observer"):
        asyncio.run(navigator.confirm_end_turn(identity_sampler=sample))
    with pytest.raises(ValueError, match="snapshot observer"):
        asyncio.run(navigator.confirm_yield(identity_sampler=sample))


def test_unit_selection_uses_resolution_timeout_for_cursor_travel(memory, monkeypatch) -> None:
    state = decode_snapshot(snapshot(memory))
    observation = MatchObservationTracker(uuid4()).commit_boundary(state)
    unit_id = observation.unit_identities[0].identity_id
    limits = NavigationLimits()
    real_timeout = asyncio.timeout
    timeouts = []

    def record_timeout(delay):
        timeouts.append(delay)
        return real_timeout(delay)

    async def observe() -> GameState:
        return state

    async def stalled_cursor(self, x, y):
        assert (x, y) == (0, 0)
        raise TimeoutError

    navigator = ActionNavigator(None, observe, limits=limits)
    monkeypatch.setattr(asyncio, "timeout", record_timeout)
    monkeypatch.setattr(ActionNavigator, "_move_cursor", stalled_cursor)

    with pytest.raises(NavigationError, match="wall-clock watchdog expired"):
        asyncio.run(navigator.select_unit(unit_id, observation))
    assert timeouts == [limits.resolution_wall_timeout]


@pytest.mark.parametrize("batch", [False, True], ids=["single-taps", "batches"])
@pytest.mark.parametrize(
    ("open_production", "target", "exhausted", "first_step", "probe_fault"),
    [
        pytest.param(False, (1, 1), False, 1, False, id="short-cursor"),
        pytest.param(False, (16, 2), False, 1, False, id="cursor-two-axes"),
        pytest.param(True, (16, 2), False, 1, True, id="cursor-probe-mismatch"),
        pytest.param(True, (4, 0), False, 0, False, id="missed-first-batch-tap"),
        pytest.param(True, (4, 0), False, 2, False, id="extra-first-batch-step"),
        pytest.param(True, (4, 0), False, None, False, id="delayed-cursor-cache"),
        pytest.param(True, (1, 1), False, 1, False, id="production"),
        pytest.param(True, (19, 0), False, 1, False, id="production-confirm-fits"),
        pytest.param(True, (20, 0), True, 1, False, id="production-confirm-exceeds-budget"),
        pytest.param(False, (21, 0), True, 1, False, id="cursor-exceeds-budget"),
    ],
)
def test_map_cursor_waits_for_directional_input_to_rearm(
    memory, monkeypatch, open_production, target, exhausted, first_step, probe_fault, batch
) -> None:
    real_timeout = asyncio.timeout
    timeouts = []

    def record_timeout(delay):
        timeouts.append(delay)
        return real_timeout(delay)

    monkeypatch.setattr(asyncio, "timeout", record_timeout)

    class RearmingBridge:
        supports_cursor_batch = batch
        supports_map_cursor_probe = batch and target in {(16, 2), (19, 0)}

        def __init__(self, state: GameState) -> None:
            self.state = state
            self.released_frames = 0
            self.release_gaps: list[int] = []
            self.batches: list[tuple[int, int]] = []
            self.probes: list[tuple[int, int]] = []
            self.full_frames: list[int] = []

        async def verify_map_cursor(self, *, frame, position, width, height, player, day):
            assert frame == self.state.frame
            assert position == (self.state.ui.map_cursor.x, self.state.ui.map_cursor.y)
            assert (width, height, player, day) == (22, 3, 1, 1)
            self.probes.append(position)
            return not probe_fault

        async def move_map_cursor_batch(self, keys, *, start_frame, start, steps, gap):
            assert start_frame == self.state.frame
            assert start == (self.state.ui.map_cursor.x, self.state.ui.map_cursor.y)
            self.batches.append((keys, steps))
            for index in range(steps):
                await self.advance_frames(gap)
                if len(self.batches) == 1 and index == 0 and first_step != 1:
                    self.release_gaps.append(self.released_frames)
                    self.released_frames = 0
                    if first_step is None:
                        self._update(
                            1,
                            cursor_position=(1, start[1]),
                            cursor_status=CursorStatus.UNAVAILABLE,
                        )
                    else:
                        self._update(1, cursor_position=(first_step, start[1]))
                    return CursorBatchResult(self.state.frame, 1, "cursor")
                await self.press_keys(keys, 1)
            return CursorBatchResult(self.state.frame, steps, "complete")

        async def observe(self) -> GameState:
            self.full_frames.append(self.state.frame)
            return self.state

        async def advance_frames(self, frames: int) -> int:
            self.released_frames += frames
            self._update(frames)
            return self.state.frame

        async def press_keys(self, keys: int, frames: int) -> int:
            cursor = self.state.ui.map_cursor
            x, y = cursor.x, cursor.y
            if keys in {16, 32, 64, 128}:
                self.release_gaps.append(self.released_frames)
                if self.released_frames >= 8:
                    x += 1 if keys == 16 else -1 if keys == 32 else 0
                    y += 1 if keys == 128 else -1 if keys == 64 else 0
                self.released_frames = 0
            self._update(frames, cursor_position=(x, y))
            if keys == 1:
                assert self.full_frames[-1] == self.state.frame - frames
                self.state = replace(
                    self.state,
                    ui=replace(
                        self.state.ui,
                        menu=MenuObservation(self.state.frame, MenuFamily.PRODUCTION_CHOICES),
                    ),
                )
            return self.state.frame

        def _update(
            self, frames: int, *, cursor_position=None, cursor_status=CursorStatus.AVAILABLE
        ) -> None:
            frame = self.state.frame + frames
            cursor = replace(
                self.state.ui.map_cursor,
                frame=frame,
                status=cursor_status,
                x=(
                    cursor_position[0]
                    if cursor_position is not None
                    else self.state.ui.map_cursor.x
                ),
                y=(
                    cursor_position[1]
                    if cursor_position is not None
                    else self.state.ui.map_cursor.y
                ),
            )
            self.state = replace(
                self.state,
                frame=frame,
                validation=replace(self.state.validation, frame=frame),
                ui=replace(
                    self.state.ui,
                    frame=frame,
                    map_cursor=cursor,
                    menu=replace(self.state.ui.menu, frame=frame),
                ),
            )

    async def run() -> None:
        initial = decode_snapshot(snapshot(memory))
        battle = initial.battle.value
        assert battle is not None
        initial = replace(
            initial,
            battle=replace(
                initial.battle,
                value=replace(battle, map=replace(battle.map, width=22, height=3)),
            ),
            ui=replace(
                initial.ui,
                menu=MenuObservation(initial.frame, MenuFamily.MAP_INPUT),
                map_cursor=replace(
                    initial.ui.map_cursor,
                    x=0,
                    y=0,
                    status=CursorStatus.AVAILABLE,
                ),
            ),
        )
        bridge = RearmingBridge(initial)
        navigator = ActionNavigator(bridge, bridge.observe)

        if probe_fault and batch:
            with pytest.raises(
                NavigationError, match="Could not verify map input between cursor batches"
            ):
                await navigator.open_production_menu(*target)
            assert bridge.batches == [(16, 8)]
            assert bridge.probes == [(8, 0)]
            assert bridge.full_frames == [initial.frame, initial.frame + 72]
            assert bridge.state.ui.menu.family is MenuFamily.MAP_INPUT
            return

        if exhausted:
            with pytest.raises(NavigationError, match="Navigation frame budget exhausted") as error:
                if open_production:
                    await navigator.open_production_menu(*target)
                else:
                    await navigator.move_cursor_to(*target)
            assert (error.value.context.cursor_x, error.value.context.cursor_y) == (20, 0)
            assert len(error.value.context.input_sequence) == 20
            assert bridge.release_gaps == [8] * 20
            assert bridge.batches == ([(16, 8), (16, 8), (16, 4)] if batch else [])
            return
        if open_production:
            result = await navigator.open_production_menu(*target)
            assert result.ui.menu.family is MenuFamily.PRODUCTION_CHOICES
            assert timeouts == [navigator.limits.resolution_wall_timeout]
        else:
            result = await navigator.move_cursor_to(*target)
            assert timeouts == [navigator.limits.wall_timeout]

        assert (result.ui.map_cursor.x, result.ui.map_cursor.y) == target
        if first_step is None and batch:
            assert bridge.batches == [(16, 4), (16, 3)]
            assert bridge.release_gaps == [8, 8 + navigator.limits.poll_frames, 8, 8]
        else:
            taps = sum(target)
            if first_step != 1 and batch:
                assert bridge.batches == [(16, 4)]
                taps += 1 - first_step
            assert bridge.release_gaps == [8] * taps
        if target == (16, 2) and not probe_fault:
            if batch:
                assert bridge.probes == [(8, 0), (16, 0)]
                assert bridge.full_frames == [initial.frame, result.frame]
            assert bridge.batches == ([(16, 8), (16, 8), (128, 2)] if batch else [])
            assert [event.end_frame - event.start_frame for event in navigator.inputs] == [1] * 18

    asyncio.run(run())


def test_incomplete_hold_resumes_with_verified_single_taps(memory) -> None:
    initial = decode_snapshot(snapshot(memory))
    battle = initial.battle.value
    assert battle is not None
    initial = replace(
        initial,
        battle=replace(
            initial.battle,
            value=replace(battle, map=replace(battle.map, width=4)),
        ),
    )

    class HoldingBridge:
        supports_cursor_batch = True
        supports_held_cursor = True

        def __init__(self) -> None:
            self.state = initial
            self.single_taps = 0

        def update(self, frames, x):
            frame = self.state.frame + frames
            ui = self.state.ui
            self.state = replace(
                self.state,
                frame=frame,
                validation=replace(self.state.validation, frame=frame),
                ui=replace(
                    ui,
                    frame=frame,
                    map_cursor=replace(ui.map_cursor, frame=frame, x=x),
                    menu=replace(ui.menu, frame=frame),
                ),
            )
            return frame

        async def observe(self):
            return self.state

        async def move_map_cursor_batch(self, keys, *, start_frame, start, steps, gap, hold=False):
            assert self.state is initial
            assert (hold, start_frame, start, keys, steps, gap) == (
                True,
                initial.frame,
                (0, 0),
                16,
                3,
                8,
            )
            return CursorBatchResult(self.update(23, 1), 1, "cursor", pressed_frames=15)

        async def advance_frames(self, frames):
            assert frames == 8
            return self.update(frames, self.state.ui.map_cursor.x)

        async def press_keys(self, keys, frames):
            assert (keys, frames) == (16, 1)
            self.single_taps += 1
            return self.update(frames, self.state.ui.map_cursor.x + 1)

    bridge = HoldingBridge()
    navigator = ActionNavigator(bridge, bridge.observe)
    result = asyncio.run(navigator.move_cursor_to(3, 0))
    assert result.ui.map_cursor.x == 3
    assert bridge.single_taps == 2
    assert [event.frames for event in navigator.inputs] == [15, 1, 1]


def test_navigate_menu_tracks_each_verified_command_row(memory) -> None:
    class FakeBridge:
        def __init__(self, state: GameState) -> None:
            self.state = state
            self.keys: list[int] = []
            self.timeline: list[tuple[str, int]] = []

        async def observe(self) -> GameState:
            return self.state

        async def press_keys(self, keys: int, frames: int) -> int:
            self.keys.append(keys)
            self.timeline.append(("press", keys))
            if keys == 1:
                if self.state.ui.menu.selected_item is MenuItem.INTEL:
                    self._update(frames, MenuItem.STATUS, family=MenuFamily.INTEL)
                else:
                    self._update(frames, MenuItem.DELETE, family=MenuFamily.OPTIONS)
            elif keys == 2:
                self._update(frames, MenuItem.INTEL, family=MenuFamily.COMMAND)
            else:
                rows = {
                    MenuFamily.COMMAND: (
                        MenuItem.CO,
                        MenuItem.INTEL,
                        MenuItem.POWER,
                        MenuItem.SUPER_POWER,
                        MenuItem.OPTIONS,
                        MenuItem.SAVE,
                        MenuItem.END,
                    ),
                    MenuFamily.INTEL: (MenuItem.STATUS, MenuItem.UNIT, MenuItem.RULES),
                    MenuFamily.OPTIONS: (
                        MenuItem.DELETE,
                        MenuItem.YIELD,
                        MenuItem.MUSIC,
                        MenuItem.VISUAL_MODE,
                        MenuItem.EXIT_MAP,
                    ),
                }[self.state.ui.menu.family]
                index = rows.index(self.state.ui.menu.selected_item) + (1 if keys == 128 else -1)
                self._update(frames, rows[index])
            return self.state.frame

        async def advance_frames(self, frames: int) -> int:
            self._update(frames, self.state.ui.menu.selected_item)
            return self.state.frame

        def _update(self, frames: int, item: MenuItem, *, family: MenuFamily | None = None) -> None:
            frame = self.state.frame + frames
            menu = replace(
                self.state.ui.menu,
                frame=frame,
                family=family or self.state.ui.menu.family,
                selected_item=item,
                actionable=True,
            )
            cursor = replace(self.state.ui.map_cursor, frame=frame)
            ui = replace(self.state.ui, frame=frame, map_cursor=cursor, menu=menu)
            validation = replace(self.state.validation, frame=frame)
            self.state = replace(self.state, frame=frame, validation=validation, ui=ui)

    async def run() -> None:
        initial = decode_snapshot(snapshot(memory))
        command_menu = MenuObservation(
            initial.frame,
            MenuFamily.COMMAND,
            selected_item=MenuItem.CO,
            actionable=True,
        )
        initial = replace(initial, ui=replace(initial.ui, menu=command_menu))
        bridge = FakeBridge(initial)
        navigator = ActionNavigator(bridge, bridge.observe)

        result = await navigator.navigate_menu(MenuItem.RULES)

        assert result.ui.menu.family is MenuFamily.INTEL
        assert result.ui.menu.selected_item is MenuItem.RULES
        assert bridge.keys == [128, 1, 128, 128]
        assert [event.name for event in navigator.inputs] == [
            "menu-down",
            "open-intel-submenu",
            "menu-down",
            "menu-down",
        ]

        result = await navigator.navigate_menu(MenuItem.VISUAL_MODE)

        assert result.ui.menu.family is MenuFamily.OPTIONS
        assert result.ui.menu.selected_item is MenuItem.VISUAL_MODE
        assert bridge.keys == [128, 1, 128, 128, 2, 128, 128, 128, 1, 128, 128, 128]
        assert [event.name for event in navigator.inputs] == [
            "menu-back-to-command",
            "menu-down",
            "menu-down",
            "menu-down",
            "open-options-submenu",
            "menu-down",
            "menu-down",
            "menu-down",
        ]

    asyncio.run(run())


@pytest.mark.parametrize("available", [True, False])
def test_choose_unload_tracks_drop_target_cursor_before_confirmation(memory, available) -> None:
    class FakeBridge:
        def __init__(self, state: GameState) -> None:
            self.state = state
            self.keys: list[int] = []
            self.gaps: list[int] = []

        async def observe(self) -> GameState:
            await asyncio.sleep(0.01)
            return self.state

        async def advance_frames(self, frames: int) -> int:
            self.gaps.append(frames)
            self._update(frames)
            return self.state.frame

        async def press_keys(self, keys: int, frames: int) -> int:
            self.keys.append(keys)
            menu = self.state.ui.menu
            if menu.family is MenuFamily.UNIT_ACTION_CHOICES and keys == 64:
                menu = replace(menu, selected_item=MenuItem.UNLOAD)
            elif menu.family is MenuFamily.UNIT_ACTION_CHOICES and keys == 1:
                menu = MenuObservation(
                    menu.frame,
                    MenuFamily.UNIT_DROP_TARGETING,
                    selected_unit=menu.selected_unit,
                    actionable=True,
                )
            elif menu.family is MenuFamily.UNIT_DROP_TARGETING and keys == 1:
                menu = MenuObservation(
                    menu.frame,
                    MenuFamily.UNIT_ACTION_CHOICES,
                    selected_unit=menu.selected_unit,
                    selected_item=MenuItem.WAIT,
                    actionable=True,
                    items=(MenuItem.WAIT,),
                )
            cursor = self.state.ui.map_cursor
            x, y = cursor.x, cursor.y
            if menu.family is MenuFamily.UNIT_DROP_TARGETING:
                targets = ((1, 0), (2, 1), (1, 2), (0, 1))
                if keys == 1:
                    x, y = targets[0]
                elif keys == 16:
                    x, y = targets[(targets.index((x, y)) + 1) % len(targets)]
            self._update(frames, menu=menu, cursor_position=(x, y))
            return self.state.frame

        def _update(self, frames: int, *, menu=None, cursor_position=None) -> None:
            frame = self.state.frame + frames
            next_menu = replace(menu or self.state.ui.menu, frame=frame)
            cursor = replace(
                self.state.ui.map_cursor,
                frame=frame,
                x=cursor_position[0] if cursor_position is not None else self.state.ui.map_cursor.x,
                y=cursor_position[1] if cursor_position is not None else self.state.ui.map_cursor.y,
                status=CursorStatus.AVAILABLE,
            )
            self.state = replace(
                self.state,
                frame=frame,
                validation=replace(self.state.validation, frame=frame),
                ui=replace(
                    self.state.ui,
                    frame=frame,
                    menu=next_menu,
                    map_cursor=cursor,
                ),
            )

    async def run() -> None:
        initial = decode_snapshot(snapshot(memory))
        selected = SelectedUnitObservation(0x02022690, 1, 1, 23, 1, 1)
        menu = MenuObservation(
            initial.frame,
            MenuFamily.UNIT_ACTION_CHOICES,
            selected_unit=selected,
            selected_item=MenuItem.WAIT,
            actionable=True,
            items=(MenuItem.UNLOAD, MenuItem.WAIT),
        )
        cursor = replace(
            initial.ui.map_cursor,
            status=CursorStatus.AVAILABLE,
            x=0,
            y=0,
        )
        initial = replace(initial, ui=replace(initial.ui, menu=menu, map_cursor=cursor))
        bridge = FakeBridge(initial)
        navigator = ActionNavigator(
            bridge,
            bridge.observe,
            NavigationLimits(
                frame_budget=100,
                poll_frames=1,
                wall_timeout=0.05,
                resolution_wall_timeout=3,
            ),
        )

        if not available:
            with pytest.raises(NavigationError, match="not in the observed Drop targets"):
                await navigator.choose_unload(
                    (3, 3), unit=(1, 1, 23, 0x02022690), width=4, height=4
                )
            assert bridge.keys.count(1) == 1  # Never confirm an unavailable tile.
            return
        result = await navigator.choose_unload(
            (0, 1), unit=(1, 1, 23, 0x02022690), width=4, height=4
        )
        assert result.ui.menu.family is MenuFamily.UNIT_ACTION_CHOICES
        assert (result.ui.map_cursor.x, result.ui.map_cursor.y) == (0, 1)
        assert bridge.keys == [64, 1, 16, 16, 16, 1]
        assert bridge.gaps[-1] == 20
        assert [event.name for event in navigator.inputs] == [
            "unload-menu-up",
            "begin-unload",
            "drop-next-target",
            "drop-next-target",
            "drop-next-target",
            "confirm-unload-drop",
        ]

    asyncio.run(run())


def test_confirm_yield_moves_left_from_no_to_yes(memory) -> None:
    class FakeBridge:
        def __init__(self, state: GameState) -> None:
            lifecycle = replace(state.lifecycle, phase=LifecyclePhase.BATTLE_ENGINE_UNRESOLVED)
            state = replace(
                state,
                validation=replace(state.validation, lifecycle=lifecycle),
            )
            self.state = replace(
                state,
                ui=replace(
                    state.ui,
                    menu=MenuObservation(
                        state.frame,
                        MenuFamily.CONFIRMATION,
                        selected_item=MenuItem.NO,
                        actionable=True,
                        items=(MenuItem.YES, MenuItem.NO),
                        confirmation_kind="yield",
                    ),
                ),
            )
            self.result_slots = tuple(player.slot for player in state.battle.value.players)
            self.keys: list[int] = []
            self.neutral_frames = 0

        def _result(self, settled: bool) -> tuple[VersusPlayerResult, ...]:
            return tuple(
                VersusPlayerResult(
                    slot,
                    VersusOutcome.UNKNOWN
                    if not settled
                    else (VersusOutcome.LOSS if index == 0 else VersusOutcome.WIN),
                )
                for index, slot in enumerate(self.result_slots)
            )

        async def observe(self) -> GameState:
            return self.state

        async def press_keys(self, keys: int, frames: int) -> int:
            self.keys.append(keys)
            selected = self.state.ui.menu.selected_item
            if keys == 32:
                selected = MenuItem.YES
            terminal = keys == 1 and selected is MenuItem.YES
            return self._advance(frames, selected, terminal=terminal)

        async def advance_frames(self, frames: int) -> int:
            self.neutral_frames += frames
            settled = self.state.lifecycle.phase is LifecyclePhase.RESULT_SEQUENCE
            return self._advance(
                frames,
                self.state.ui.menu.selected_item,
                terminal=settled
                or self.state.lifecycle.phase
                in {
                    LifecyclePhase.VICTORY_PRESENTATION,
                    LifecyclePhase.DEFEAT_PRESENTATION,
                    LifecyclePhase.RESULT_SUMMARY,
                    LifecyclePhase.SAVE_PROGRESS_PROMPT,
                },
                settled=settled,
            )

        def _advance(
            self,
            frames: int,
            selected: MenuItem | None,
            *,
            terminal: bool = False,
            settled: bool = False,
        ) -> int:
            frame = self.state.frame + frames
            menu = replace(self.state.ui.menu, frame=frame, selected_item=selected)
            lifecycle = self.state.lifecycle
            battle = self.state.battle
            versus_result = self.state.versus_result
            if terminal:
                lifecycle = replace(
                    lifecycle,
                    phase=(
                        LifecyclePhase.VICTORY_PRESENTATION
                        if settled
                        else LifecyclePhase.RESULT_SEQUENCE
                    ),
                    battle_decode_safety=BattleDecodeSafety.BLOCKED,
                )
                battle = ObservedValue(ValueStatus.UNAVAILABLE, None, ("Terminal result",))
                versus_result = self._result(settled)
            validation = replace(self.state.validation, frame=frame, lifecycle=lifecycle)
            ui = replace(
                self.state.ui,
                frame=frame,
                menu=menu,
                map_cursor=replace(self.state.ui.map_cursor, frame=frame),
            )
            self.state = replace(
                self.state,
                frame=frame,
                validation=validation,
                ui=ui,
                battle=battle,
                versus_result=versus_result,
            )
            return frame

    async def run() -> None:
        state = decode_snapshot(snapshot(memory))
        bridge = FakeBridge(state)
        navigator = ActionNavigator(bridge, bridge.observe)

        terminal = await navigator.confirm_yield()

        assert bridge.keys == [32, 1]
        assert bridge.neutral_frames >= 30
        # The still-updating result records of the result-sequence phase are
        # not a result: the wait runs on to the settled presentation phase.
        assert terminal.lifecycle.phase is LifecyclePhase.VICTORY_PRESENTATION
        assert terminal.battle.status is ValueStatus.UNAVAILABLE
        assert terminal.versus_result is not None
        assert all(result.outcome is not VersusOutcome.UNKNOWN for result in terminal.versus_result)

    asyncio.run(run())


def test_confirm_yield_accepts_an_ambiguous_terminal_result(memory) -> None:
    """A settled presentation phase ends the wait even when the records stay unknown.

    Finished matches with unreadable or ambiguous result records must stay
    finished instead of exhausting the frame budget and rolling back.
    """

    class FakeBridge:
        def __init__(self, state: GameState) -> None:
            lifecycle = replace(state.lifecycle, phase=LifecyclePhase.BATTLE_ENGINE_UNRESOLVED)
            state = replace(
                state,
                validation=replace(state.validation, lifecycle=lifecycle),
            )
            self.state = replace(
                state,
                ui=replace(
                    state.ui,
                    menu=MenuObservation(
                        state.frame,
                        MenuFamily.CONFIRMATION,
                        selected_item=MenuItem.YES,
                        actionable=True,
                        items=(MenuItem.YES, MenuItem.NO),
                        confirmation_kind="yield",
                    ),
                ),
            )
            self.keys: list[int] = []

        async def observe(self) -> GameState:
            return self.state

        async def press_keys(self, keys: int, frames: int) -> int:
            assert keys == 1
            self.keys.append(keys)
            frame = self.state.frame + frames
            lifecycle = replace(
                self.state.lifecycle,
                phase=LifecyclePhase.RESULT_SUMMARY,
                battle_decode_safety=BattleDecodeSafety.BLOCKED,
            )
            self.state = replace(
                self.state,
                frame=frame,
                validation=replace(self.state.validation, frame=frame, lifecycle=lifecycle),
                ui=replace(
                    self.state.ui,
                    frame=frame,
                    menu=replace(self.state.ui.menu, frame=frame),
                    map_cursor=replace(self.state.ui.map_cursor, frame=frame),
                ),
                battle=ObservedValue(ValueStatus.UNAVAILABLE, None, ("Terminal result",)),
                versus_result=None,
            )
            return frame

        async def advance_frames(self, frames: int) -> int:
            return self.state.frame

    async def run() -> None:
        state = decode_snapshot(snapshot(memory))
        bridge = FakeBridge(state)
        navigator = ActionNavigator(bridge, bridge.observe)

        terminal = await navigator.confirm_yield()

        assert bridge.keys == [1]
        assert terminal.lifecycle.phase is LifecyclePhase.RESULT_SUMMARY
        assert terminal.battle.status is ValueStatus.UNAVAILABLE
        assert terminal.versus_result is None

    asyncio.run(run())


@pytest.mark.parametrize(
    ("targets", "requested", "steps", "available"),
    [
        (((0, 0), (2, 0), (1, 1)), (0, 0), 0, True),
        (((0, 0), (2, 0), (1, 1)), (2, 0), 1, True),
        (((0, 0), (2, 0), (1, 1)), (1, 1), 2, True),
        (((0, 0), (2, 0), (1, 1)), (2, 1), 3, False),
        (((0, 0),), (2, 1), 1, False),
    ],
)
def test_fire_target_navigation_cycles_targets_and_checks_combat_return(
    memory, targets, requested, steps, available
) -> None:
    class FakeBridge:
        def __init__(self, state: GameState) -> None:
            self.state = state
            self.keys: list[int] = []
            self.timeline: list[tuple[str, int]] = []
            self.held: int | None = None
            self.target_index = 0
            self.target_observation_delay = 0
            self.combat_remaining: int | None = None

        async def observe(self) -> GameState:
            if self.state.ui.menu.family is MenuFamily.UNIT_TARGETING:
                await asyncio.sleep(self.target_observation_delay)
            return self.state

        async def press_keys(self, keys: int, frames: int) -> int:
            self.keys.append(keys)
            self.timeline.append(("press", keys))
            if self.held == keys:
                self._update(frames)
                return self.state.frame
            self.held = keys
            family = self.state.ui.menu.family
            if keys == 1 and family is MenuFamily.UNIT_ACTION_CHOICES:
                self._update(frames, family=MenuFamily.UNIT_TARGETING, cursor_position=targets[0])
            elif keys == 1 and family is MenuFamily.UNIT_TARGETING:
                self.combat_remaining = 75
                self._update(frames, family=MenuFamily.UNRESOLVED)
            elif family is MenuFamily.UNIT_ACTION_CHOICES:
                self._update(frames, selected=MenuItem.FIRE)
            else:
                assert keys == 16
                self.target_index = (self.target_index + 1) % len(targets)
                self._update(
                    frames,
                    cursor_position=targets[self.target_index],
                )
            return self.state.frame

        async def advance_frames(self, frames: int) -> int:
            self.timeline.append(("neutral", frames))
            self.held = None
            if self.combat_remaining is not None:
                self.combat_remaining -= frames
                family = (
                    MenuFamily.MAP_INPUT if self.combat_remaining <= 0 else MenuFamily.UNRESOLVED
                )
                self._update(frames, family=family)
            else:
                self._update(frames)
            return self.state.frame

        def _update(
            self,
            frames: int,
            *,
            family: MenuFamily | None = None,
            selected: MenuItem | None = None,
            cursor_position: tuple[int | None, int | None] | None = None,
        ) -> None:
            frame = self.state.frame + frames
            menu = replace(
                self.state.ui.menu,
                frame=frame,
                family=family or self.state.ui.menu.family,
                selected_item=selected or self.state.ui.menu.selected_item,
            )
            cursor = replace(
                self.state.ui.map_cursor,
                frame=frame,
                x=cursor_position[0] if cursor_position is not None else self.state.ui.map_cursor.x,
                y=cursor_position[1] if cursor_position is not None else self.state.ui.map_cursor.y,
                status=CursorStatus.AVAILABLE,
            )
            self.state = replace(
                self.state,
                frame=frame,
                validation=replace(self.state.validation, frame=frame),
                ui=replace(self.state.ui, frame=frame, menu=menu, map_cursor=cursor),
            )

    async def run() -> None:
        initial = decode_snapshot(snapshot(memory))
        selected_unit = SelectedUnitObservation(0x02022690, 1, 1, 1, 1, 1)
        action_menu = MenuObservation(
            initial.frame,
            MenuFamily.UNIT_ACTION_CHOICES,
            selected_unit=selected_unit,
            selected_item=MenuItem.WAIT,
            actionable=True,
            items=(MenuItem.FIRE, MenuItem.WAIT),
        )
        initial = replace(initial, ui=replace(initial.ui, menu=action_menu))
        bridge = FakeBridge(initial)
        navigator = ActionNavigator(
            bridge,
            bridge.observe,
            NavigationLimits(
                frame_budget=40,
                poll_frames=1,
                wall_timeout=0.1,
                resolution_frame_budget=100,
                resolution_wall_timeout=3,
            ),
        )

        state = await navigator.choose_fire()
        assert state.ui.menu.family is MenuFamily.UNIT_TARGETING
        assert [event.name for event in navigator.inputs] == ["fire-menu-up", "confirm-fire"]
        # Two target steps take five observations, exceeding the short watchdog.
        bridge.target_observation_delay = 0.03
        if not available:
            with pytest.raises(NavigationError, match="not an eligible Fire target"):
                await navigator.move_target_cursor_to(*requested, width=3, height=2)
            assert bridge.keys == [64, 1] + [16] * steps
            assert bridge.state.frame < initial.frame + 40
            return
        state = await navigator.move_target_cursor_to(*requested, width=3, height=2)
        assert (state.ui.map_cursor.x, state.ui.map_cursor.y) == requested
        assert [event.name for event in navigator.inputs] == ["target-next"] * steps
        if steps > 1:
            assert bridge.timeline[4:8] == [
                ("neutral", 2),
                ("press", 16),
                ("neutral", 2),
                ("press", 16),
            ]
        state = await navigator.confirm_attack()
        assert state.ui.menu.family is MenuFamily.MAP_INPUT
        assert bridge.keys == [64, 1] + [16] * steps + [1]
        assert bridge.timeline[-3:] == [("neutral", 30)] * 3
        assert [event.name for event in navigator.inputs] == ["confirm-attack-target"]

    asyncio.run(run())


@pytest.mark.parametrize("action", [MenuItem.CAPTURE, MenuItem.WAIT])
def test_unit_action_navigation_returns_to_settled_player_turn(memory, action) -> None:
    async def run() -> None:
        initial = decode_snapshot(snapshot(memory))
        selected = SelectedUnitObservation(0x02022690, 1, 1, 1, 1, 1)
        rows = (MenuItem.FIRE, MenuItem.CAPTURE, MenuItem.WAIT)
        start_item = MenuItem.FIRE if action is MenuItem.WAIT else MenuItem.WAIT
        initial = replace(
            initial,
            ui=replace(
                initial.ui,
                menu=MenuObservation(
                    initial.frame,
                    MenuFamily.UNIT_ACTION_CHOICES,
                    selected_unit=selected,
                    selected_item=start_item,
                    actionable=True,
                    items=rows,
                ),
            ),
        )

        class FakeBridge:
            def __init__(self) -> None:
                self.state = initial
                self.held: int | None = None
                self.keys: list[int] = []

            async def observe(self) -> GameState:
                await asyncio.sleep(0.01)
                return self.state

            async def press_keys(self, keys: int, frames: int) -> int:
                self.keys.append(keys)
                self.held = keys
                selected_item = self.state.ui.menu.selected_item
                if keys == 1:
                    assert selected_item is action
                    family, item = MenuFamily.MAP_INPUT, None
                else:
                    assert keys in (64, 128)
                    index = rows.index(selected_item) + (1 if keys == 128 else -1)
                    family, item = MenuFamily.UNIT_ACTION_CHOICES, rows[index]
                self._update(frames, family=family, selected=item)
                return self.state.frame

            async def advance_frames(self, frames: int) -> int:
                self.held = None
                self._update(frames)
                return self.state.frame

            def _update(self, frames: int, *, family=None, selected=None) -> None:
                frame = self.state.frame + frames
                menu = replace(
                    self.state.ui.menu,
                    frame=frame,
                    family=family or self.state.ui.menu.family,
                    selected_item=selected or self.state.ui.menu.selected_item,
                )
                self.state = replace(
                    self.state,
                    frame=frame,
                    validation=replace(self.state.validation, frame=frame),
                    ui=replace(
                        self.state.ui,
                        frame=frame,
                        map_cursor=replace(self.state.ui.map_cursor, frame=frame),
                        menu=menu,
                    ),
                )

        bridge = FakeBridge()
        navigator = ActionNavigator(
            bridge,
            bridge.observe,
            NavigationLimits(
                frame_budget=40,
                poll_frames=1,
                wall_timeout=0.05,
                resolution_frame_budget=100,
                resolution_wall_timeout=3,
                resolution_poll_frames=10,
            ),
        )
        if action is MenuItem.WAIT:
            result = await navigator.choose_wait()
            assert bridge.keys == [128, 128, 1]
            expected_inputs = ["wait-menu-down", "wait-menu-down", "confirm-wait"]
        else:
            result = await navigator.choose_capture()
            assert bridge.keys == [64, 1]
            expected_inputs = ["capture-menu-up", "confirm-capture"]
        assert result.ui.menu.family is MenuFamily.MAP_INPUT
        assert [event.name for event in navigator.inputs] == expected_inputs

    asyncio.run(run())


@pytest.mark.parametrize(
    ("movement_tile_allowed", "steps"),
    [
        pytest.param(True, 2, id="movement-accepted"),
        pytest.param(False, 2, id="movement-blocked"),
        pytest.param(True, 19, id="backtracking-confirm-fits"),
        pytest.param(True, 20, id="backtracking-confirm-exceeds-budget"),
    ],
)
def test_movement_overlay_checks_route_tiles_before_confirming(
    memory, movement_tile_allowed, steps
) -> None:
    async def run() -> None:
        initial = decode_snapshot(snapshot(memory))
        selected = SelectedUnitObservation(0x02022690, 1, 1, 1, 0, 0)
        cursor = replace(
            initial.ui.map_cursor,
            status=CursorStatus.AVAILABLE,
            x=0,
            y=0,
        )
        initial = replace(
            initial,
            ui=replace(
                initial.ui,
                map_cursor=cursor,
                menu=MenuObservation(
                    initial.frame,
                    MenuFamily.UNIT_MOVEMENT,
                    selected_unit=selected,
                ),
            ),
        )

        class FakeBridge:
            def __init__(self) -> None:
                self.state = initial
                self.keys: list[int] = []
                self.neutral_since_input = 8
                self.animation_remaining = None

            async def observe(self) -> GameState:
                return self.state

            async def press_keys(self, keys: int, frames: int) -> int:
                self.keys.append(keys)
                if keys == 16 and movement_tile_allowed and self.neutral_since_input >= 8:
                    self._update(frames, cursor=(1, 0))
                elif keys == 32 and movement_tile_allowed and self.neutral_since_input >= 8:
                    self._update(frames, cursor=(0, 0))
                elif keys == 128 and movement_tile_allowed and self.neutral_since_input >= 8:
                    self._update(frames, cursor=(1, 1))
                elif keys == 1:
                    # The accepted route animates beyond both ordinary input
                    # limits; it must use the separate resolution allowance.
                    await asyncio.sleep(0.02)
                    self.animation_remaining = 50
                    self._update(frames, menu=MenuFamily.UNIT_ACTION)
                else:
                    self._update(frames)
                self.neutral_since_input = 0
                return self.state.frame

            async def advance_frames(self, frames: int) -> int:
                self.neutral_since_input += frames
                menu = None
                if self.animation_remaining is not None:
                    self.animation_remaining -= frames
                    if self.animation_remaining <= 0:
                        menu = MenuFamily.UNIT_ACTION_CHOICES
                self._update(frames, menu=menu)
                return self.state.frame

            def _update(self, frames: int, *, cursor=None, menu=None) -> None:
                frame = self.state.frame + frames
                current_cursor = replace(
                    self.state.ui.map_cursor,
                    frame=frame,
                    x=cursor[0] if cursor is not None else self.state.ui.map_cursor.x,
                    y=cursor[1] if cursor is not None else self.state.ui.map_cursor.y,
                )
                current_menu = replace(
                    self.state.ui.menu,
                    frame=frame,
                    family=menu or self.state.ui.menu.family,
                    selected_unit=selected,
                    actionable=True if menu is not None else self.state.ui.menu.actionable,
                )
                self.state = replace(
                    self.state,
                    frame=frame,
                    validation=replace(self.state.validation, frame=frame),
                    ui=replace(
                        self.state.ui,
                        frame=frame,
                        map_cursor=current_cursor,
                        menu=current_menu,
                    ),
                )

        bridge = FakeBridge()
        navigator = ActionNavigator(
            bridge,
            bridge.observe,
            NavigationLimits(
                frame_budget=32 if steps == 2 else 180,
                poll_frames=1,
                wall_timeout=0.01,
                resolution_frame_budget=6000,
                resolution_poll_frames=1,
                resolution_wall_timeout=1,
            ),
        )
        unit_identity = (1, 1, 1, selected.record_address)
        route = ((1, 0), (1, 1)) if steps == 2 else tuple((1 - i % 2, 0) for i in range(steps))
        if steps == 20:
            with pytest.raises(NavigationError, match="Navigation frame budget exhausted") as error:
                await navigator.move_selected_unit_along_path(
                    route, unit=unit_identity, width=2, height=2
                )
            assert len(error.value.context.input_sequence) == steps
            assert 1 not in bridge.keys
            return
        if movement_tile_allowed:
            result = await navigator.move_selected_unit_along_path(
                route, unit=unit_identity, width=2, height=2
            )
            assert result.ui.menu.family is MenuFamily.UNIT_ACTION_CHOICES
            assert bridge.keys == ([16, 128, 1] if steps == 2 else [16, 32] * 9 + [16, 1])
        else:
            with pytest.raises(NavigationError, match="Timed out waiting"):
                await navigator.move_selected_unit_along_path(
                    ((1, 0), (1, 1)), unit=unit_identity, width=2, height=2
                )
            assert 1 not in bridge.keys

    asyncio.run(run())


@pytest.mark.parametrize(
    ("action", "initial_row", "expected_keys"),
    [
        (MenuItem.WAIT, 0, [128, 128, 1]),
        (MenuItem.FIRE, 2, [64, 64, 1]),
        (MenuItem.CAPTURE, 0, [128, 1]),
    ],
)
def test_three_row_unit_actions_verify_intermediate_selection(
    memory, action, initial_row, expected_keys
):
    async def check():
        state = decode_snapshot(snapshot(memory))
        selected = SelectedUnitObservation(0x02022690, 1, 1, 1, 1, 1)
        rows = (MenuItem.FIRE, MenuItem.CAPTURE, MenuItem.WAIT)
        state = replace(
            state,
            ui=replace(
                state.ui,
                menu=MenuObservation(
                    state.frame,
                    MenuFamily.UNIT_ACTION_CHOICES,
                    selected,
                    selected_item=rows[initial_row],
                    actionable=True,
                    items=rows,
                ),
            ),
        )
        keys_seen = []

        class Bridge:
            async def advance_frames(self, frames):
                nonlocal state
                frame = state.frame + frames
                state = replace(
                    state,
                    frame=frame,
                    validation=replace(state.validation, frame=frame),
                    ui=replace(
                        state.ui,
                        frame=frame,
                        menu=replace(state.ui.menu, frame=frame),
                        map_cursor=replace(state.ui.map_cursor, frame=frame),
                    ),
                )
                return frame

            async def press_keys(self, keys, frames):
                nonlocal state
                keys_seen.append(keys)
                menu = state.ui.menu
                if keys == 1:
                    assert menu.selected_item is action
                    family = (
                        MenuFamily.UNIT_TARGETING
                        if action is MenuItem.FIRE
                        else MenuFamily.MAP_INPUT
                    )
                    menu = MenuObservation(
                        state.frame, family, selected if action is MenuItem.FIRE else None
                    )
                else:
                    index = rows.index(menu.selected_item) + (1 if keys == 128 else -1)
                    menu = replace(menu, selected_item=rows[index])
                state = replace(state, ui=replace(state.ui, menu=menu))
                return await self.advance_frames(frames)

        async def observe():
            return state

        navigator = ActionNavigator(Bridge(), observe)
        await {
            MenuItem.WAIT: navigator.choose_wait,
            MenuItem.FIRE: navigator.choose_fire,
            MenuItem.CAPTURE: navigator.choose_capture,
        }[action]()
        assert keys_seen == expected_keys

    asyncio.run(check())
