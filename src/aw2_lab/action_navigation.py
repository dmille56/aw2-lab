"""Bounded controller navigation over the currently recognized battle UI."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from aw2_lab.bridge import MAX_CURSOR_BATCH_STEPS, MAX_CURSOR_HOLD_STEPS, LuaBridgeClient
from aw2_lab.lifecycle import LifecyclePhase
from aw2_lab.match_observation import MatchObservation, has_unsettled_map_cursor
from aw2_lab.state_model import BattleState, GameState, ValueStatus
from aw2_lab.state_validation import BattleMemorySnapshot, capture_lifecycle_phase
from aw2_lab.ui_state import CursorStatus, MenuFamily, MenuItem

_KEY_A = 1
_KEY_B = 2
_KEY_SELECT = 4
_KEY_RIGHT = 16
_KEY_LEFT = 32
_KEY_UP = 64
_KEY_DOWN = 128
_MAP_CURSOR_RELEASE_FRAMES = 8
_YIELD_PROMPT_SETTLE_FRAMES = 30
_TERMINAL_PHASES = frozenset(
    {
        LifecyclePhase.RESULT_SEQUENCE,
        LifecyclePhase.VICTORY_PRESENTATION,
        LifecyclePhase.DEFEAT_PRESENTATION,
        LifecyclePhase.RESULT_SUMMARY,
        LifecyclePhase.SAVE_PROGRESS_PROMPT,
    }
)

# The result-sequence script may still be updating the player records, and
# those partial records decode as unknown. A terminal boundary must not be
# published inside that window; the settled presentation phases record the
# final outcome, including matches whose records stay ambiguous.
_SETTLED_RESULT_PHASES = _TERMINAL_PHASES - {LifecyclePhase.RESULT_SEQUENCE}


@dataclass(frozen=True, slots=True)
class NavigationLimits:
    """Hard limits for one navigation operation, including input release frames.

    Map-cursor and movement-overlay steps use at least eight release frames to
    rearm directional input.
    """

    frame_budget: int = 180
    poll_frames: int = 10
    wall_timeout: float = 15.0
    input_frames: int = 1
    input_gap_frames: int = 2
    resolution_frame_budget: int = 6000
    resolution_wall_timeout: float = 60.0
    resolution_poll_frames: int = 30
    cpu_resolution_frame_budget: int = 36_000
    cpu_wall_timeout: float = 600.0

    def __post_init__(self) -> None:
        if not 1 <= self.frame_budget <= 36_000 or not 1 <= self.poll_frames <= 600:
            raise ValueError("frame budget must be 1..36000 and poll interval must be 1..600")
        if (
            not 1 <= self.input_frames <= 600
            or not 1 <= self.input_gap_frames <= 60
            or not 1 <= self.resolution_frame_budget <= 36_000
            or not 1 <= self.resolution_poll_frames <= 600
            or not 1 <= self.cpu_resolution_frame_budget <= 36_000
            or not math.isfinite(self.wall_timeout)
            or self.wall_timeout <= 0
            or not math.isfinite(self.resolution_wall_timeout)
            or self.resolution_wall_timeout <= 0
            or not math.isfinite(self.cpu_wall_timeout)
            or self.cpu_wall_timeout <= 0
        ):
            raise ValueError(
                "input frame count and finite wall timeout must be positive and bounded"
            )


@dataclass(frozen=True, slots=True)
class InputEvent:
    name: str
    keys: int
    frames: int
    start_frame: int
    end_frame: int


@dataclass(frozen=True, slots=True)
class NavigationFailureContext:
    operation: str
    phase: str
    frame: int
    input_sequence: tuple[InputEvent, ...]
    screenshot: str | None = None
    menu_family: str | None = None
    cursor_x: int | None = None
    cursor_y: int | None = None


class NavigationError(RuntimeError):
    """Navigation stopped because an observed precondition or bound failed."""

    def __init__(self, message: str, context: NavigationFailureContext) -> None:
        super().__init__(message)
        self.context = context


StateObserver = Callable[[], Awaitable[GameState]]
# Captures the decoded state and the raw RAM snapshot of the same frame in one
# bridge capture, so sampling never recaptures or drifts onto another frame.
SnapshotObserver = Callable[[], Awaitable[tuple[GameState, BattleMemorySnapshot]]]
ScreenshotWriter = Callable[[Path], Awaitable[Path]]
Postcondition = Callable[[GameState], bool]
# Offered every polled state together with the snapshot captured for that exact
# frame while a bounded resolution wait runs; the ledger decides which samples
# it can fold in without bound, and the result is ignored.
IdentitySampler = Callable[[GameState, BattleMemorySnapshot | None], Awaitable[bool]]


def validate_path(
    path: Sequence[tuple[int, int]], *, start: tuple[int, int], width: int, height: int
) -> tuple[tuple[int, int], ...]:
    """Validate route shape only; AW2 remains authoritative about terrain legality."""
    if width < 1 or height < 1:
        raise ValueError("map dimensions must be positive")
    if (
        not isinstance(start, (tuple, list))
        or len(start) != 2
        or any(isinstance(value, bool) or not isinstance(value, int) for value in start)
    ):
        raise ValueError("start coordinate must be an integer pair")
    if not 0 <= start[0] < width or not 0 <= start[1] < height:
        raise ValueError("start coordinate is outside the map")
    points = tuple(path)
    previous = start
    for point in points:
        if (
            not isinstance(point, (tuple, list))
            or len(point) != 2
            or any(isinstance(value, bool) or not isinstance(value, int) for value in point)
        ):
            raise ValueError("path coordinates must be integer pairs")
        x, y = point
        if not 0 <= x < width or not 0 <= y < height:
            raise ValueError("path coordinate is outside the map")
        if abs(x - previous[0]) + abs(y - previous[1]) != 1:
            raise ValueError("each path step must be adjacent to the previous coordinate")
        previous = point
    return points


def _is_map_input(state: GameState) -> bool:
    return (
        state.lifecycle.phase is LifecyclePhase.BATTLE_PLAYER_TURN
        and state.ui.menu.family is MenuFamily.MAP_INPUT
        and state.battle.status is ValueStatus.AVAILABLE
    )


def _map_input_cursor(state: GameState) -> tuple[int, int] | None:
    cursor = state.ui.map_cursor
    if (
        _is_map_input(state)
        and cursor.status is CursorStatus.AVAILABLE
        and cursor.x is not None
        and cursor.y is not None
    ):
        return cursor.x, cursor.y
    return None


async def settle_map_cursor(
    state: GameState,
    *,
    observe: StateObserver,
    set_keys: Callable[[int], Awaitable[int]],
    advance_frames: Callable[[int], Awaitable[int]],
    frame_budget: int = 8,
) -> GameState:
    """Wait for the cursor cache on the same board with all inputs released."""
    if not has_unsettled_map_cursor(state):
        return state
    if await set_keys(0) != 0:
        raise RuntimeError("Could not release inputs before recovering the map cursor")
    battle = state.battle
    for _ in range(frame_budget):
        frame = await advance_frames(1)
        if frame != (state.frame + 1) % (1 << 32):
            raise RuntimeError("Emulator did not advance one frame while settling the cursor")
        state = await observe()
        if state.frame != frame or state.battle != battle or not _is_map_input(state):
            raise RuntimeError("Battle state changed while settling the map cursor")
        if _map_input_cursor(state) is not None and state.ui.menu.actionable is not False:
            return state
        if not has_unsettled_map_cursor(state):
            break
    raise RuntimeError("The map cursor did not settle with inputs released")


def _same_map_turn(state: GameState, battle: BattleState) -> bool:
    live = state.battle.value
    return (
        _is_map_input(state)
        and live is not None
        and (live.map.width, live.map.height) == (battle.map.width, battle.map.height)
        and live.day == battle.day
        and live.active_player_slot == battle.active_player_slot
    )


@dataclass(slots=True)
class ActionNavigator:
    """Perform input-only navigation and verify each transition from GameState."""

    bridge: LuaBridgeClient
    observe: StateObserver
    limits: NavigationLimits = field(default_factory=NavigationLimits)
    snapshot_observer: SnapshotObserver | None = None
    screenshot_writer: ScreenshotWriter | None = None
    screenshot_directory: Path | None = None
    inputs: list[InputEvent] = field(default_factory=list, init=False)
    _frames_used: int = field(default=0, init=False)
    _last_state: GameState | None = field(default=None, init=False)
    _operation: str = field(default="navigation", init=False)

    async def move_cursor_to(self, x: int, y: int) -> GameState:
        """Move over map-input UI, verifying every directional step."""
        async with self._bounded_operation():
            self._begin("move_cursor")
            return await self._move_cursor(x, y)

    async def open_production_menu(self, x: int, y: int) -> GameState:
        """Open the production list at a supported facility coordinate."""
        async with self._bounded_operation(timeout=self.limits.resolution_wall_timeout):
            self._begin("open_production_menu")
            await self._move_cursor(x, y)
            await self._tap(
                "open-production-menu",
                _KEY_A,
                map_cursor=(x, y),
                settle_frames=self.limits.poll_frames,
            )
            return await self._wait_for(
                lambda value: value.ui.menu.family is MenuFamily.PRODUCTION_CHOICES,
                description="the recognized production list",
            )

    async def choose_purchase_unit(
        self, unit_type: int, *, opened_menu: GameState | None = None
    ) -> GameState:
        """Select a verified facility production row and await the settled map turn."""
        async with self._bounded_operation(timeout=self.limits.resolution_wall_timeout):
            self._begin("purchase_unit")
            state = (
                opened_menu
                if opened_menu is not None and opened_menu is self._last_state
                else await self._observe()
            )
            menu = state.ui.menu
            if (
                menu.family is not MenuFamily.PRODUCTION_CHOICES
                or menu.selected_production_index is None
                or unit_type not in menu.production_unit_types
            ):
                raise await self._fail("Purchase requires a recognized available unit row", state)
            choices = menu.production_unit_types
            target = choices.index(unit_type)

            def row_selected(value: GameState, row: int) -> bool:
                return (
                    value.ui.menu.family is MenuFamily.PRODUCTION_CHOICES
                    and value.ui.menu.production_unit_types == choices
                    and value.ui.menu.selected_production_index == row
                )

            while menu.selected_production_index != target:
                direction = 1 if target > menu.selected_production_index else -1
                key, name = (_KEY_DOWN, "down") if direction > 0 else (_KEY_UP, "up")
                expected = menu.selected_production_index + direction
                # Each directional tap begins from a verified row and observes its effect.
                await self._tap(f"purchase-menu-{name}", key, observe_release=False)

                def step_selected(value: GameState, row: int = expected) -> bool:
                    return row_selected(value, row)

                state = await self._wait_for(
                    step_selected,
                    description=f"purchase row {expected}",
                )
                menu = state.ui.menu
            await self._tap(
                "confirm-purchase",
                _KEY_A,
                precondition=lambda value: row_selected(value, target),
                settle_frames=self.limits.resolution_poll_frames,
            )
            return await self._wait_for(
                lambda value: (
                    value.lifecycle.phase is LifecyclePhase.BATTLE_PLAYER_TURN
                    and value.ui.menu.family is MenuFamily.MAP_INPUT
                ),
                description="the settled player turn after purchase",
                frame_budget=self.limits.resolution_frame_budget,
                poll_frames=self.limits.resolution_poll_frames,
            )

    async def open_command_menu(self, *, settle_first: bool = False) -> GameState:
        """Open the battle command menu with Select from recognized map input."""
        async with self._bounded_operation():
            self._begin("open_command_menu")
            state = await self._observe()
            if (
                state.lifecycle.phase is not LifecyclePhase.BATTLE_PLAYER_TURN
                or state.ui.menu.family is not MenuFamily.MAP_INPUT
            ):
                raise await self._fail("Command menu requires settled map input", state)
            await self._tap(
                "open-command-menu",
                _KEY_SELECT,
                settle_frames=self.limits.poll_frames if settle_first else 0,
            )
            return await self._wait_for(
                lambda value: (
                    value.lifecycle.phase is LifecyclePhase.BATTLE_ENGINE_UNRESOLVED
                    and value.ui.menu.family is MenuFamily.COMMAND
                    and value.ui.menu.selected_item is not None
                ),
                description="the recognized battle command menu",
            )

    async def confirm_end_turn(
        self,
        *,
        selected_menu: GameState | None = None,
        frame_budget: int | None = None,
        wall_timeout: float | None = None,
        identity_sampler: IdentitySampler | None = None,
    ) -> GameState:
        """Activate End and wait for the opponent turn or a terminal result.

        Computer seats resolve automatic AI turns before the next external
        dispatch boundary, so callers may raise the resolution budget. An
        ``identity_sampler`` receives every polled state together with the RAM
        snapshot captured for that exact frame, so the identity ledger can
        observe intermediate computer-turn snapshots without publishing or
        recapturing. Sampling requires a ``snapshot_observer``.
        """
        if identity_sampler is not None and self.snapshot_observer is None:
            raise ValueError("Identity sampling requires a snapshot observer")
        async with self._bounded_operation(
            timeout=self.limits.resolution_wall_timeout if wall_timeout is None else wall_timeout
        ):
            self._begin("end_turn")
            state = (
                selected_menu
                if selected_menu is not None and selected_menu is self._last_state
                else await self._observe()
            )

            def end_selected(value: GameState) -> bool:
                return (
                    value.lifecycle.phase is LifecyclePhase.BATTLE_ENGINE_UNRESOLVED
                    and value.ui.menu.family is MenuFamily.COMMAND
                    and value.ui.menu.selected_item is MenuItem.END
                    and value.ui.menu.actionable is True
                )

            if not end_selected(state):
                raise await self._fail("End Turn requires the actionable End command", state)
            await self._tap(
                "confirm-end-turn",
                _KEY_A,
                precondition=end_selected,
                settle_frames=self.limits.resolution_poll_frames,
            )
            return await self._wait_for(
                lambda value: (
                    (
                        value.lifecycle.phase is LifecyclePhase.BATTLE_PLAYER_TURN
                        and value.ui.menu.family is MenuFamily.MAP_INPUT
                        and value.battle.status is ValueStatus.AVAILABLE
                    )
                    or value.lifecycle.phase in _SETTLED_RESULT_PHASES
                ),
                description="the next player turn or a terminal match result",
                frame_budget=(
                    self.limits.resolution_frame_budget if frame_budget is None else frame_budget
                ),
                poll_frames=self.limits.resolution_poll_frames,
                candidate_phases=_TERMINAL_PHASES | {LifecyclePhase.BATTLE_PLAYER_TURN},
                sample=identity_sampler,
            )

    async def open_yield_confirmation(self) -> GameState:
        """Activate Yield and require its recognized Yes/No prompt."""
        async with self._bounded_operation():
            self._begin("open_yield_confirmation")
            state = await self._observe()
            if (
                state.lifecycle.phase is not LifecyclePhase.BATTLE_ENGINE_UNRESOLVED
                or state.ui.menu.family is not MenuFamily.OPTIONS
                or state.ui.menu.selected_item is not MenuItem.YIELD
                or state.ui.menu.actionable is not True
            ):
                raise await self._fail("Yield requires the actionable Options row", state)
            await self._tap("open-yield-confirmation", _KEY_A)
            return await self._wait_for(
                lambda value: (
                    value.ui.menu.family is MenuFamily.CONFIRMATION
                    and value.ui.menu.confirmation_kind == "yield"
                    and value.ui.menu.selected_item in (MenuItem.YES, MenuItem.NO)
                    and value.ui.menu.actionable is True
                ),
                description="the recognized Yield confirmation",
            )

    async def confirm_yield(
        self,
        *,
        frame_budget: int | None = None,
        wall_timeout: float | None = None,
        identity_sampler: IdentitySampler | None = None,
    ) -> GameState:
        """Choose Yes on the typed Yield prompt and wait for a result boundary.

        Computer seats resolve automatic AI turns after a yield before the next
        external dispatch boundary, so callers may raise the resolution budget.
        An ``identity_sampler`` receives every polled state together with the
        RAM snapshot captured for that exact frame, so the identity ledger can
        observe intermediate computer-turn snapshots without publishing or
        recapturing. Sampling requires a ``snapshot_observer``.
        The wait skips the still-updating result records of the
        result-sequence phase; a settled presentation phase ends the wait even
        when the recorded outcome stays ambiguous. A match is never rolled
        back merely because its result records are unreadable.
        If the yielding seat is the last external one and its team still has a
        computer member, no further external boundary occurs: the wait instead
        runs to a settled terminal result, and a computer-only match that
        outlasts the budget fails as recovery-required rather than resolving.
        """
        async with self._bounded_operation(
            timeout=self.limits.resolution_wall_timeout if wall_timeout is None else wall_timeout
        ):
            if identity_sampler is not None and self.snapshot_observer is None:
                raise ValueError("Identity sampling requires a snapshot observer")
            self._begin("confirm_yield")
            state = await self._observe()
            if (
                state.lifecycle.phase is not LifecyclePhase.BATTLE_ENGINE_UNRESOLVED
                or state.ui.menu.family is not MenuFamily.CONFIRMATION
                or state.ui.menu.confirmation_kind != "yield"
                or state.ui.menu.selected_item not in (MenuItem.YES, MenuItem.NO)
                or state.ui.menu.actionable is not True
            ):
                raise await self._fail(
                    "Surrender requires the recognized Yield confirmation", state
                )
            if state.ui.menu.selected_item is MenuItem.NO:
                # The typed prompt appears before its selector accepts direction input.
                end = await self.bridge.advance_frames(_YIELD_PROMPT_SETTLE_FRAMES)
                self._frames_used += _YIELD_PROMPT_SETTLE_FRAMES
                state = await self._observe()
                if state.frame != end:
                    raise await self._fail(
                        "Observed state frame does not match the settled Yield prompt", state
                    )
                # AW2 renders Yes and No side by side on this prompt.
                await self._tap("yield-select-yes", _KEY_LEFT)
                state = await self._wait_for(
                    lambda value: (
                        value.ui.menu.family is MenuFamily.CONFIRMATION
                        and value.ui.menu.confirmation_kind == "yield"
                        and value.ui.menu.selected_item is MenuItem.YES
                    ),
                    description="Yes selected on the Yield prompt",
                )
            await self._tap("confirm-yield", _KEY_A)
            return await self._wait_for(
                lambda value: (
                    (
                        value.lifecycle.phase in _SETTLED_RESULT_PHASES
                        and value.battle.status is not ValueStatus.AVAILABLE
                    )
                    or (
                        value.lifecycle.phase is LifecyclePhase.BATTLE_PLAYER_TURN
                        and value.ui.menu.family is MenuFamily.MAP_INPUT
                        and value.battle.status is ValueStatus.AVAILABLE
                    )
                ),
                description="the recognized terminal result after Yield",
                frame_budget=(
                    self.limits.resolution_frame_budget if frame_budget is None else frame_budget
                ),
                poll_frames=self.limits.resolution_poll_frames,
                sample=identity_sampler,
            )

    async def _move_cursor(self, x: int, y: int) -> GameState:
        state = await self._observe()
        position = _map_input_cursor(state)
        if position is None:
            raise await self._fail("Map cursor movement requires recognized map input", state)
        battle = state.battle.value
        if battle is None:
            raise await self._fail("Validated map dimensions are unavailable", state)
        if (
            isinstance(x, bool)
            or isinstance(y, bool)
            or not isinstance(x, int)
            or not isinstance(y, int)
        ):
            raise await self._fail("Destination must use integer coordinates", state)
        if not (0 <= x < battle.map.width and 0 <= y < battle.map.height):
            raise await self._fail("Destination is outside the validated map", state)

        gap = max(self.limits.input_gap_frames, _MAP_CURSOR_RELEASE_FRAMES)
        use_batch = (
            getattr(self.bridge, "supports_cursor_batch", False) is True
            and self.limits.input_frames == 1
        )
        probe_cursor = getattr(self.bridge, "supports_map_cursor_probe", False) is True
        can_hold = getattr(self.bridge, "supports_held_cursor", False) is True
        cursor_frame = state.frame
        while position != (x, y):
            dx, dy = x - position[0], y - position[1]
            if dx:
                name, sx, sy, key = (
                    ("right", 1, 0, _KEY_RIGHT) if dx > 0 else ("left", -1, 0, _KEY_LEFT)
                )
            else:
                name, sx, sy, key = ("down", 0, 1, _KEY_DOWN) if dy > 0 else ("up", 0, -1, _KEY_UP)
            remaining_frames = self.limits.frame_budget - self._frames_used
            distance = abs(dx or dy)
            held_steps = min(distance, MAX_CURSOR_HOLD_STEPS, (remaining_frames - gap - 3) // 4)
            # The initial repeat delay makes holding worthwhile from three steps on.
            hold = can_hold and held_steps >= 3
            steps = (
                held_steps
                if hold
                else min(distance, MAX_CURSOR_BATCH_STEPS, remaining_frames // (gap + 1))
            )
            if use_batch and steps >= 2:
                start_frame = cursor_frame
                if hold:
                    result = await self.bridge.move_map_cursor_batch(
                        key,
                        start_frame=start_frame,
                        start=position,
                        steps=steps,
                        gap=gap,
                        hold=True,
                    )
                else:
                    result = await self.bridge.move_map_cursor_batch(
                        key, start_frame=start_frame, start=position, steps=steps, gap=gap
                    )
                self._frames_used += (result.frame - start_frame) % (1 << 32)
                if hold:
                    if result.pressed_frames:
                        start = (start_frame + gap) % (1 << 32)
                        end = (start + result.pressed_frames) % (1 << 32)
                        self.inputs.append(InputEvent(name, key, result.pressed_frames, start, end))
                else:
                    for index in range(result.taps):
                        start = (start_frame + index * (gap + 1) + gap) % (1 << 32)
                        self.inputs.append(InputEvent(name, key, 1, start, (start + 1) % (1 << 32)))
                expected = (position[0] + sx * result.taps, position[1] + sy * result.taps)
                remaining = abs((x - expected[0]) or (y - expected[1]))
                if (
                    probe_cursor
                    and result.stop == "complete"
                    and remaining >= 2
                    and self.limits.frame_budget - self._frames_used >= 2 * (gap + 1)
                ):
                    if not await self.bridge.verify_map_cursor(
                        frame=result.frame,
                        position=expected,
                        width=battle.map.width,
                        height=battle.map.height,
                        player=battle.active_player_slot,
                        day=battle.day,
                    ):
                        state = await self._observe()
                        raise await self._fail(
                            "Could not verify map input between cursor batches", state
                        )
                    position, cursor_frame = expected, result.frame
                    continue

                state = await self._observe()
                if (
                    state.frame != result.frame
                    or result.stop == "phase"
                    or not _same_map_turn(state, battle)
                ):
                    raise await self._fail("Could not verify map input after cursor batch", state)

                position = _map_input_cursor(state)
                use_batch = result.stop == "complete"
                if result.stop == "cursor" and position is None:
                    # Camera scrolling can delay the cursor cache by a few frames.
                    state = await self._wait_for(
                        lambda value: _map_input_cursor(value) is not None,
                        description="map cursor to settle after batch",
                        guard=lambda value: _same_map_turn(value, battle),
                    )
                    position = _map_input_cursor(state)
                    use_batch = (
                        result.taps > 0
                        and position == expected
                        and (not hold or result.taps == steps)
                    )
                if position is None or (result.stop == "complete" and position != expected):
                    raise await self._fail("Could not verify map cursor after batch", state)
                cursor_frame = state.frame
                continue

            expected = (position[0] + sx, position[1] + sy)
            await self._tap(
                name,
                key,
                minimum_gap=gap,
                map_cursor=position,
            )

            def cursor_matches(value: GameState, target: tuple[int, int] = expected) -> bool:
                return _map_input_cursor(value) == target

            state = await self._wait_for(
                cursor_matches,
                description=f"cursor to reach {expected}",
                guard=lambda value: _same_map_turn(value, battle),
            )
            position, cursor_frame = expected, state.frame
        return state

    async def select_unit(self, unit_id: str, observation: MatchObservation) -> GameState:
        """Select an active, unused current-player unit by its lifetime identity."""
        async with self._bounded_operation(timeout=self.limits.resolution_wall_timeout):
            self._begin("select_unit")
            battle = observation.game_state.battle.value
            if battle is None or observation.identity_status.value != "available":
                state = await self._observe()
                raise await self._fail("Unit identity or battle state is unavailable", state)
            matches = [
                identity
                for identity in observation.unit_identities
                if identity.identity_id == unit_id
            ]
            if len(matches) != 1:
                state = await self._observe()
                raise await self._fail("Unit ID is not present in this observation", state)
            unit = next(
                (item for item in battle.units if item.reference == matches[0].reference), None
            )
            if unit is None or unit.army_slot != battle.active_player_slot or unit.used_this_turn:
                state = await self._observe()
                raise await self._fail(
                    "Unit is unavailable for selection on the active turn", state
                )
            state = await self._move_cursor(unit.x, unit.y)
            live_battle = state.battle.value
            live_unit = (
                next((item for item in live_battle.units if item.reference == unit.reference), None)
                if live_battle is not None
                else None
            )
            if (
                state.battle.status is not ValueStatus.AVAILABLE
                or live_battle is None
                or live_battle.active_player_slot != unit.army_slot
                or live_unit is None
                or live_unit.unit_type != unit.unit_type
                or live_unit.x != unit.x
                or live_unit.y != unit.y
                or live_unit.used_this_turn
            ):
                raise await self._fail(
                    "Selected unit changed since the committed observation", state
                )
            await self._tap(
                "select-unit",
                _KEY_A,
                map_cursor=(unit.x, unit.y),
            )
            state = await self._wait_for(
                lambda value: (
                    value.ui.menu.family is MenuFamily.UNIT_MOVEMENT
                    and value.ui.menu.selected_unit is not None
                    and (
                        value.ui.menu.selected_unit.army_slot,
                        value.ui.menu.selected_unit.unit_slot,
                        value.ui.menu.selected_unit.unit_type,
                        value.ui.menu.selected_unit.x,
                        value.ui.menu.selected_unit.y,
                    )
                    == (unit.army_slot, unit.unit_slot, unit.unit_type, unit.x, unit.y)
                ),
                description="the requested unit action menu",
            )
            return state

    async def move_selected_unit_along_path(
        self,
        path: Sequence[tuple[int, int]],
        *,
        unit: tuple[int, int, int, int],
        width: int,
        height: int,
    ) -> GameState:
        """Move a selected unit along an explicit adjacent route and open action choices."""
        async with self._bounded_operation(timeout=self.limits.resolution_wall_timeout):
            self._begin("move_unit")
            state = await self._observe()
            selected = state.ui.menu.selected_unit
            cursor = state.ui.map_cursor
            if (
                state.ui.menu.family is not MenuFamily.UNIT_MOVEMENT
                or selected is None
                or (
                    selected.army_slot,
                    selected.unit_slot,
                    selected.unit_type,
                    selected.record_address,
                )
                != unit
                or cursor.status is not CursorStatus.AVAILABLE
                or cursor.x is None
                or cursor.y is None
            ):
                raise await self._fail("Movement requires the requested selected unit", state)
            route = validate_path(
                path,
                start=(cursor.x, cursor.y),
                width=width,
                height=height,
            )
            for x, y in route:
                dx, dy = x - cursor.x, y - cursor.y
                name, key = (
                    ("right", _KEY_RIGHT)
                    if dx == 1
                    else ("left", _KEY_LEFT)
                    if dx == -1
                    else ("down", _KEY_DOWN)
                    if dy == 1
                    else ("up", _KEY_UP)
                )
                # The movement overlay can expose the new cursor before it will
                # sample another direction. Consecutive moves across properties
                # lost a one-frame edge with only two neutral frames in live AW2.
                await self._tap(f"move-{name}", key, minimum_gap=8)

                def moved(
                    value: GameState,
                    position: tuple[int, int] = (x, y),
                    expected_unit: tuple[int, int, int, int] = unit,
                ) -> bool:
                    current = value.ui.menu.selected_unit
                    return (
                        value.ui.menu.family is MenuFamily.UNIT_MOVEMENT
                        and value.ui.map_cursor.status is CursorStatus.AVAILABLE
                        and (value.ui.map_cursor.x, value.ui.map_cursor.y) == position
                        and current is not None
                        and (
                            current.army_slot,
                            current.unit_slot,
                            current.unit_type,
                            current.record_address,
                        )
                        == expected_unit
                    )

                state = await self._wait_for(
                    moved, description=f"movement cursor to reach {(x, y)}"
                )
                cursor = state.ui.map_cursor
            # Keep the unit in the movement overlay until every requested tile
            # has been accepted by AW2; its live movement map enforces terrain
            # compatibility and the unit's remaining movement points.
            await self._tap("accept-movement-destination", _KEY_A)
            return await self._wait_for(
                lambda value: (
                    value.ui.menu.family is MenuFamily.UNIT_ACTION_CHOICES
                    and value.ui.menu.selected_unit is not None
                    and (
                        value.ui.menu.selected_unit.army_slot,
                        value.ui.menu.selected_unit.unit_slot,
                        value.ui.menu.selected_unit.unit_type,
                        value.ui.menu.selected_unit.record_address,
                    )
                    == unit
                    and value.ui.menu.actionable is True
                ),
                description="the selected unit's recognized action choices",
                frame_budget=self.limits.resolution_frame_budget,
                poll_frames=self.limits.resolution_poll_frames,
            )

    async def _navigate_unit_action(self, item: MenuItem, state: GameState) -> GameState:
        """Verify every intermediate row in the observed unit-action selector."""
        menu = state.ui.menu
        rows = menu.items
        if menu.selected_item not in rows or item not in rows:
            raise await self._fail("Requested unit action is not in the current selector", state)
        current, target = rows.index(menu.selected_item), rows.index(item)
        step = 1 if target > current else -1
        key, name = (_KEY_DOWN, "down") if step > 0 else (_KEY_UP, "up")
        for index in range(current + step, target + step, step):
            expected = rows[index]
            await self._tap(f"{item.value}-menu-{name}", key)

            def selected(value: GameState, expected: MenuItem = expected) -> bool:
                return (
                    value.ui.menu.family is MenuFamily.UNIT_ACTION_CHOICES
                    and value.ui.menu.items == rows
                    and value.ui.menu.selected_item is expected
                    and value.ui.menu.selected_unit == menu.selected_unit
                )

            state = await self._wait_for(selected, description=f"unit action row {expected.value}")
        return state

    async def choose_wait(self) -> GameState:
        """Choose the explicitly recognized Wait row and require a settled player turn."""
        async with self._bounded_operation(timeout=self.limits.resolution_wall_timeout):
            self._begin("choose_wait")
            state = await self._observe()
            menu = state.ui.menu
            if (
                menu.family is not MenuFamily.UNIT_ACTION_CHOICES
                or menu.selected_item is None
                or MenuItem.WAIT not in menu.items
                or not menu.actionable
            ):
                raise await self._fail("Wait requires a recognized unit action selector", state)
            state = await self._navigate_unit_action(MenuItem.WAIT, state)
            await self._tap("confirm-wait", _KEY_A)
            return await self._wait_for(
                lambda value: (
                    value.lifecycle.phase is LifecyclePhase.BATTLE_PLAYER_TURN
                    and value.ui.menu.family is MenuFamily.MAP_INPUT
                    and value.battle.status is ValueStatus.AVAILABLE
                ),
                description="the settled player-turn boundary after Wait",
            )

    async def choose_join(self) -> GameState:
        """Choose Join on the target unit's tile and await the settled turn."""
        async with self._bounded_operation(timeout=self.limits.resolution_wall_timeout):
            self._begin("join_units")
            state = await self._observe()
            menu = state.ui.menu
            if (
                menu.family is not MenuFamily.UNIT_ACTION_CHOICES
                or menu.selected_item is None
                or MenuItem.JOIN not in menu.items
                or not menu.actionable
            ):
                raise await self._fail("Join requires a recognized Join selector", state)
            state = await self._navigate_unit_action(MenuItem.JOIN, state)
            await self._tap("confirm-join", _KEY_A)
            return await self._wait_for(
                lambda value: (
                    value.lifecycle.phase is LifecyclePhase.BATTLE_PLAYER_TURN
                    and value.ui.menu.family is MenuFamily.MAP_INPUT
                    and value.battle.status is ValueStatus.AVAILABLE
                ),
                description="the settled player turn after Join",
                frame_budget=self.limits.resolution_frame_budget,
                poll_frames=self.limits.resolution_poll_frames,
            )

    async def choose_supply(self) -> GameState:
        """Choose the APC Supply order and wait for the settled turn boundary."""
        async with self._bounded_operation():
            self._begin("supply_units")
            state = await self._observe()
            menu = state.ui.menu
            if (
                menu.family is not MenuFamily.UNIT_ACTION_CHOICES
                or menu.selected_item is None
                or MenuItem.SUPPLY not in menu.items
                or menu.selected_unit is None
                or menu.selected_unit.unit_type != 7
                or not menu.actionable
            ):
                raise await self._fail("Supply requires a recognized APC Supply order", state)
            state = await self._navigate_unit_action(MenuItem.SUPPLY, state)
            await self._tap("confirm-supply", _KEY_A)
            return await self._wait_for(
                lambda value: (
                    value.lifecycle.phase is LifecyclePhase.BATTLE_PLAYER_TURN
                    and value.ui.menu.family is MenuFamily.MAP_INPUT
                    and value.battle.status is ValueStatus.AVAILABLE
                ),
                description="the settled player turn after Supply",
                frame_budget=self.limits.resolution_frame_budget,
                poll_frames=self.limits.resolution_poll_frames,
            )

    async def choose_dive(self) -> GameState:
        """Choose the verified Dive row on a surfaced Sub."""
        return await self._choose_sub_action(MenuItem.DIVE)

    async def choose_rise(self) -> GameState:
        """Choose the verified Rise row on a submerged Sub."""
        return await self._choose_sub_action(MenuItem.RISE)

    async def choose_silo_launch(
        self,
        target: tuple[int, int],
        *,
        unit: tuple[int, int, int, int],
        width: int,
        height: int,
    ) -> GameState:
        """Choose Launch, acknowledge its first-use prompt, and verify the target cursor."""
        async with self._bounded_operation(timeout=self.limits.resolution_wall_timeout):
            self._begin("launch_silo")
            state = await self._observe()
            menu = state.ui.menu
            selected = menu.selected_unit
            if (
                menu.family is not MenuFamily.UNIT_ACTION_CHOICES
                or selected is None
                or (
                    selected.army_slot,
                    selected.unit_slot,
                    selected.unit_type,
                    selected.record_address,
                )
                != unit
                or selected.unit_type not in (1, 2)
                or menu.selected_item is None
                or MenuItem.LAUNCH not in menu.items
                or not menu.actionable
            ):
                raise await self._fail(
                    "Launch requires the selected unit's verified silo action", state
                )
            if not (0 <= target[0] < width and 0 <= target[1] < height):
                raise await self._fail("Missile target is outside the validated map", state)
            state = await self._navigate_unit_action(MenuItem.LAUNCH, state)
            await self._tap(
                "confirm-silo-launch",
                _KEY_A,
                minimum_gap=30,
                frame_budget=self.limits.resolution_frame_budget,
            )
            launch_frame = self._last_state.frame if self._last_state is not None else state.frame
            state = await self._wait_for(
                lambda value: (
                    value.frame >= launch_frame + 180
                    and value.ui.menu.family
                    in (MenuFamily.SILO_TUTORIAL, MenuFamily.SILO_TARGETING)
                ),
                description="the missile target prompt or cursor",
                frame_budget=self.limits.resolution_frame_budget,
                poll_frames=self.limits.resolution_poll_frames,
            )
            if state.ui.menu.family is MenuFamily.SILO_TUTORIAL:
                await self._tap(
                    "acknowledge-silo-target-prompt",
                    _KEY_A,
                    minimum_gap=30,
                    frame_budget=self.limits.resolution_frame_budget,
                )
                acknowledgement_frame = (
                    self._last_state.frame if self._last_state is not None else state.frame
                )
                state = await self._wait_for(
                    lambda value: (
                        value.frame >= acknowledgement_frame + 120
                        and value.ui.menu.family is MenuFamily.SILO_TARGETING
                    ),
                    description="the missile target cursor",
                    frame_budget=self.limits.resolution_frame_budget,
                    poll_frames=self.limits.resolution_poll_frames,
                )
            state = await self._move_silo_cursor(target, unit=unit, width=width, height=height)
            await self._tap(
                "confirm-silo-target",
                _KEY_A,
                minimum_gap=8,
                frame_budget=self.limits.resolution_frame_budget,
            )
            return await self._wait_for(
                lambda value: (
                    value.lifecycle.phase is LifecyclePhase.BATTLE_PLAYER_TURN
                    and value.ui.menu.family is MenuFamily.MAP_INPUT
                    and value.battle.status is ValueStatus.AVAILABLE
                ),
                description="the settled player turn after missile impact",
                frame_budget=self.limits.resolution_frame_budget,
                poll_frames=self.limits.resolution_poll_frames,
            )

    async def _move_silo_cursor(
        self,
        target: tuple[int, int],
        *,
        unit: tuple[int, int, int, int],
        width: int,
        height: int,
    ) -> GameState:
        state = await self._observe()
        cursor = state.ui.map_cursor
        if (
            state.ui.menu.family is not MenuFamily.SILO_TARGETING
            or cursor.status is not CursorStatus.AVAILABLE
            or cursor.x is None
            or cursor.y is None
        ):
            raise await self._fail(
                "Missile targeting requires the observed silo target cursor", state
            )
        if not (0 <= target[0] < width and 0 <= target[1] < height):
            raise await self._fail("Missile target is outside the validated map", state)
        while (cursor.x, cursor.y) != target:
            dx, dy = target[0] - cursor.x, target[1] - cursor.y
            if dx:
                name, sx, sy, key = (
                    ("right", 1, 0, _KEY_RIGHT) if dx > 0 else ("left", -1, 0, _KEY_LEFT)
                )
            else:
                name, sx, sy, key = ("down", 0, 1, _KEY_DOWN) if dy > 0 else ("up", 0, -1, _KEY_UP)
            expected = (cursor.x + sx, cursor.y + sy)
            await self._tap(
                f"silo-target-{name}",
                key,
                minimum_gap=8,
                frame_budget=self.limits.resolution_frame_budget,
            )

            def cursor_reached(
                value: GameState,
                expected_position: tuple[int, int] = expected,
            ) -> bool:
                return (
                    value.ui.menu.family is MenuFamily.SILO_TARGETING
                    and value.ui.menu.selected_unit is not None
                    and (
                        value.ui.menu.selected_unit.army_slot,
                        value.ui.menu.selected_unit.unit_slot,
                        value.ui.menu.selected_unit.unit_type,
                        value.ui.menu.selected_unit.record_address,
                    )
                    == unit
                    and value.ui.map_cursor.status is CursorStatus.AVAILABLE
                    and (value.ui.map_cursor.x, value.ui.map_cursor.y) == expected_position
                )

            state = await self._wait_for(
                cursor_reached,
                description=f"missile target cursor to reach {expected}",
            )
            cursor = state.ui.map_cursor
        return state

    async def _choose_sub_action(self, item: MenuItem) -> GameState:
        async with self._bounded_operation(timeout=self.limits.resolution_wall_timeout):
            self._begin(item.value)
            state = await self._observe()
            menu = state.ui.menu
            expected_submerged = item is MenuItem.RISE
            if (
                menu.family is not MenuFamily.UNIT_ACTION_CHOICES
                or menu.selected_item is None
                or item not in menu.items
                or menu.selected_unit is None
                or menu.selected_unit.unit_type != 24
                or menu.selected_unit.submerged != expected_submerged
                or not menu.actionable
            ):
                raise await self._fail(
                    f"{item.value.title()} requires the matching Sub action selector", state
                )
            state = await self._navigate_unit_action(item, state)
            await self._tap(f"confirm-{item.value}", _KEY_A)
            return await self._wait_for(
                lambda value: (
                    value.lifecycle.phase is LifecyclePhase.BATTLE_PLAYER_TURN
                    and value.ui.menu.family is MenuFamily.MAP_INPUT
                    and value.battle.status is ValueStatus.AVAILABLE
                ),
                description=f"the settled player turn after {item.value.title()}",
                frame_budget=self.limits.resolution_frame_budget,
                poll_frames=self.limits.resolution_poll_frames,
            )

    async def choose_load(self) -> GameState:
        """Choose Load and wait for the settled boundary after boarding."""
        async with self._bounded_operation():
            self._begin("choose_load")
            state = await self._observe()
            menu = state.ui.menu
            if (
                menu.family is not MenuFamily.UNIT_ACTION_CHOICES
                or menu.selected_item is None
                or MenuItem.LOAD not in menu.items
                or not menu.actionable
            ):
                raise await self._fail("Load requires a recognized transport action choice", state)
            state = await self._navigate_unit_action(MenuItem.LOAD, state)
            await self._tap("confirm-load", _KEY_A)
            return await self._wait_for(
                lambda value: (
                    value.lifecycle.phase is LifecyclePhase.BATTLE_PLAYER_TURN
                    and value.ui.menu.family is MenuFamily.MAP_INPUT
                    and value.battle.status is ValueStatus.AVAILABLE
                ),
                description="the settled player-turn boundary after Load",
            )

    async def choose_unload(
        self,
        destination: tuple[int, int],
        *,
        unit: tuple[int, int, int, int],
        width: int,
        height: int,
    ) -> GameState:
        """Choose Drop, move the observed drop cursor, and verify the action menu returns."""
        async with self._bounded_operation(timeout=self.limits.resolution_wall_timeout):
            self._begin("choose_unload")
            state = await self._observe()
            menu = state.ui.menu
            selected = menu.selected_unit
            if (
                menu.family is not MenuFamily.UNIT_ACTION_CHOICES
                or selected is None
                or (
                    selected.army_slot,
                    selected.unit_slot,
                    selected.unit_type,
                    selected.record_address,
                )
                != unit
                or menu.selected_item is None
                or MenuItem.UNLOAD not in menu.items
                or not menu.actionable
            ):
                raise await self._fail("Unload requires the requested carrier's Drop action", state)
            state = await self._navigate_unit_action(MenuItem.UNLOAD, state)
            # Drop can be the first already-selected row, so no directional
            # input gives the selector time to finish its opening animation.
            await self._tap("begin-unload", _KEY_A, minimum_gap=30)
            state = await self._wait_for(
                lambda value: (
                    value.ui.menu.family is MenuFamily.UNIT_DROP_TARGETING
                    and value.ui.menu.selected_unit is not None
                    and (
                        value.ui.menu.selected_unit.army_slot,
                        value.ui.menu.selected_unit.unit_slot,
                        value.ui.menu.selected_unit.unit_type,
                        value.ui.menu.selected_unit.record_address,
                    )
                    == unit
                    and value.ui.map_cursor.status is CursorStatus.AVAILABLE
                ),
                description="the carrier's observed Drop cursor",
            )
            x, y = destination
            if not (0 <= x < width and 0 <= y < height):
                raise await self._fail("Drop destination is outside the validated map", state)
            state = await self._move_drop_cursor(x, y, unit=unit, width=width, height=height)
            # Live Lander traces require two A taps separated by 20 neutral
            # frames before the game commits a Drop. Keep the same cadence for
            # the APC's single-cargo target confirmation.
            await self._tap("confirm-unload-drop", _KEY_A, minimum_gap=20)

            def drop_completed(value: GameState) -> bool:
                if value.ui.menu.family is MenuFamily.MAP_INPUT:
                    return (
                        value.battle.status is ValueStatus.AVAILABLE
                        and value.battle.value is not None
                    )
                selected = value.ui.menu.selected_unit
                return (
                    value.ui.menu.family is MenuFamily.UNIT_ACTION_CHOICES
                    and selected is not None
                    and (
                        selected.army_slot,
                        selected.unit_slot,
                        selected.unit_type,
                        selected.record_address,
                    )
                    == unit
                    and value.ui.menu.actionable is True
                )

            return await self._wait_for(
                drop_completed,
                description="the carrier action choices or settled map after Drop",
            )

    async def _move_drop_cursor(
        self,
        x: int,
        y: int,
        *,
        unit: tuple[int, int, int, int],
        width: int,
        height: int,
    ) -> GameState:
        state = await self._observe()
        cursor = state.ui.map_cursor
        if (
            state.ui.menu.family is not MenuFamily.UNIT_DROP_TARGETING
            or cursor.status is not CursorStatus.AVAILABLE
            or cursor.x is None
            or cursor.y is None
        ):
            raise await self._fail("Drop cursor movement requires verified targeting mode", state)
        if not (0 <= x < width and 0 <= y < height):
            raise await self._fail("Drop destination is outside the validated map", state)
        # Drop is a cyclic selector over legal adjacent tiles, not a free map
        # cursor. Its source coordinate updates after the selector first opens.
        opening_frame = state.frame
        state = await self._wait_for(
            lambda value: (
                value.frame >= opening_frame + 8
                and value.ui.menu.family is MenuFamily.UNIT_DROP_TARGETING
                and value.ui.map_cursor.status is CursorStatus.AVAILABLE
            ),
            description="the settled Drop target cursor",
        )
        cursor = state.ui.map_cursor
        visited: set[tuple[int | None, int | None]] = set()
        while (cursor.x, cursor.y) != (x, y):
            previous = (cursor.x, cursor.y)
            if previous in visited or len(visited) >= 4:
                raise await self._fail("Requested tile is not in the observed Drop targets", state)
            visited.add(previous)
            await self._tap("drop-next-target", _KEY_RIGHT, minimum_gap=8)

            def target_changed(
                value: GameState,
                previous_position: tuple[int | None, int | None] = previous,
            ) -> bool:
                selected = value.ui.menu.selected_unit
                return (
                    value.ui.menu.family is MenuFamily.UNIT_DROP_TARGETING
                    and selected is not None
                    and (
                        selected.army_slot,
                        selected.unit_slot,
                        selected.unit_type,
                        selected.record_address,
                    )
                    == unit
                    and value.ui.map_cursor.status is CursorStatus.AVAILABLE
                    and (value.ui.map_cursor.x, value.ui.map_cursor.y) != previous_position
                )

            state = await self._wait_for(
                target_changed,
                description="the next legal Drop target",
            )
            cursor = state.ui.map_cursor
        return state

    async def choose_capture(self) -> GameState:
        """Choose Capture and wait for the settled turn or a recognized battle result."""
        async with self._bounded_operation(timeout=self.limits.resolution_wall_timeout):
            self._begin("resolve_capture")
            state = await self._observe()
            menu = state.ui.menu
            if (
                menu.family is not MenuFamily.UNIT_ACTION_CHOICES
                or menu.selected_item is None
                or MenuItem.CAPTURE not in menu.items
                or not menu.actionable
            ):
                raise await self._fail("Capture requires a recognized unit action selector", state)
            state = await self._navigate_unit_action(MenuItem.CAPTURE, state)
            await self._tap("confirm-capture", _KEY_A)
            terminal_phases = {
                LifecyclePhase.RESULT_SEQUENCE,
                LifecyclePhase.VICTORY_PRESENTATION,
                LifecyclePhase.DEFEAT_PRESENTATION,
                LifecyclePhase.RESULT_SUMMARY,
                LifecyclePhase.SAVE_PROGRESS_PROMPT,
            }
            return await self._wait_for(
                lambda value: (
                    (
                        value.lifecycle.phase is LifecyclePhase.BATTLE_PLAYER_TURN
                        and value.ui.menu.family is MenuFamily.MAP_INPUT
                        and value.battle.status is ValueStatus.AVAILABLE
                    )
                    or value.lifecycle.phase in terminal_phases
                ),
                description="post-capture control or a recognized match result",
                frame_budget=self.limits.resolution_frame_budget,
                poll_frames=self.limits.resolution_poll_frames,
            )

    async def choose_fire(self) -> GameState:
        """Choose Fire from a recognized unit selector and require Fire target mode."""
        async with self._bounded_operation():
            self._begin("choose_fire")
            state = await self._observe()
            menu = state.ui.menu
            if (
                menu.family is not MenuFamily.UNIT_ACTION_CHOICES
                or menu.selected_item is None
                or MenuItem.FIRE not in menu.items
                or not menu.actionable
            ):
                raise await self._fail("Fire requires a recognized unit action selector", state)
            state = await self._navigate_unit_action(MenuItem.FIRE, state)
            await self._tap("confirm-fire", _KEY_A)
            return await self._wait_for(
                lambda value: (
                    value.ui.menu.family is MenuFamily.UNIT_TARGETING
                    and value.ui.menu.selected_unit == menu.selected_unit
                    and value.ui.map_cursor.status is CursorStatus.AVAILABLE
                ),
                description="the recognized Fire target cursor",
            )

    async def move_target_cursor_to(self, x: int, y: int, *, width: int, height: int) -> GameState:
        """Cycle AW2's eligible Fire targets until the requested tile is selected."""
        async with self._bounded_operation(timeout=self.limits.resolution_wall_timeout):
            self._begin("move_attack_target")
            state = await self._observe()
            cursor = state.ui.map_cursor
            if (
                state.ui.menu.family is not MenuFamily.UNIT_TARGETING
                or state.ui.menu.selected_unit is None
                or cursor.status is not CursorStatus.AVAILABLE
                or cursor.x is None
                or cursor.y is None
            ):
                raise await self._fail("Target movement requires recognized Fire targeting", state)
            if (
                isinstance(x, bool)
                or isinstance(y, bool)
                or not isinstance(x, int)
                or not isinstance(y, int)
                or not 0 <= x < width
                or not 0 <= y < height
            ):
                raise await self._fail("Attack target is outside the validated map", state)
            selected_unit = state.ui.menu.selected_unit
            visited: set[tuple[int | None, int | None]] = set()
            while (cursor.x, cursor.y) != (x, y):
                position = (cursor.x, cursor.y)
                if position in visited:
                    raise await self._fail("Requested tile is not an eligible Fire target", state)
                visited.add(position)
                await self._tap("target-next", _KEY_RIGHT)

                def target_cursor_ready(value: GameState) -> bool:
                    return (
                        value.ui.menu.family is MenuFamily.UNIT_TARGETING
                        and value.ui.menu.selected_unit == selected_unit
                        and value.ui.map_cursor.status is CursorStatus.AVAILABLE
                        and value.ui.map_cursor.x is not None
                        and value.ui.map_cursor.y is not None
                    )

                state = await self._wait_for(
                    target_cursor_ready,
                    description="the next eligible Fire target",
                )
                cursor = state.ui.map_cursor
            return state

    async def confirm_attack(self) -> GameState:
        """Confirm the selected tile and wait through combat to a stable outcome."""
        async with self._bounded_operation(timeout=self.limits.resolution_wall_timeout):
            self._begin("resolve_attack")
            state = await self._observe()
            if (
                state.ui.menu.family is not MenuFamily.UNIT_TARGETING
                or state.ui.menu.selected_unit is None
                or state.ui.map_cursor.status is not CursorStatus.AVAILABLE
            ):
                raise await self._fail("Attack confirmation requires a verified target tile", state)
            await self._tap("confirm-attack-target", _KEY_A)
            terminal_phases = {
                LifecyclePhase.RESULT_SEQUENCE,
                LifecyclePhase.VICTORY_PRESENTATION,
                LifecyclePhase.DEFEAT_PRESENTATION,
                LifecyclePhase.RESULT_SUMMARY,
                LifecyclePhase.SAVE_PROGRESS_PROMPT,
            }
            return await self._wait_for(
                lambda value: (
                    (
                        value.lifecycle.phase is LifecyclePhase.BATTLE_PLAYER_TURN
                        and value.ui.menu.family is MenuFamily.MAP_INPUT
                        and value.battle.status is ValueStatus.AVAILABLE
                    )
                    or value.lifecycle.phase in terminal_phases
                ),
                description="post-combat control or a recognized match result",
                frame_budget=self.limits.resolution_frame_budget,
                poll_frames=self.limits.resolution_poll_frames,
            )

    async def navigate_menu(
        self, item: MenuItem, *, opened_menu: GameState | None = None
    ) -> GameState:
        """Navigate the known battle-menu hierarchy to ``item`` from a recognized selector."""
        async with self._bounded_operation():
            self._begin("navigate_menu")
            state = (
                opened_menu
                if opened_menu is not None and opened_menu is self._last_state
                else await self._observe()
            )
            item_family = self._menu_family_for_item(item)
            if item_family is None:
                raise await self._fail(f"No recognized selector contains {item.value}", state)
            if (
                state.ui.menu.family
                not in (
                    MenuFamily.COMMAND,
                    MenuFamily.INTEL,
                    MenuFamily.OPTIONS,
                )
                or state.ui.menu.selected_item is None
            ):
                raise await self._fail(
                    "Menu navigation requires a recognized battle selector and current selection",
                    state,
                )

            if state.ui.menu.family is not item_family:
                if state.ui.menu.family is not MenuFamily.COMMAND:
                    await self._tap("menu-back-to-command", _KEY_B)
                    state = await self._wait_for(
                        lambda value: (
                            value.ui.menu.family is MenuFamily.COMMAND
                            and value.ui.menu.selected_item is not None
                        ),
                        description="the command selector after closing a submenu",
                    )

                if item_family is not MenuFamily.COMMAND:
                    parent = self._parent_item_for_family(item_family)
                    if parent is None:
                        raise await self._fail(
                            "No recognized parent menu opens this selector", state
                        )
                    state = await self._navigate_selector(parent, MenuFamily.COMMAND, state)
                    await self._tap(f"open-{item_family.value}-submenu", _KEY_A)
                    state = await self._wait_for(
                        lambda value: (
                            value.ui.menu.family is item_family
                            and value.ui.menu.selected_item is not None
                            and value.ui.menu.actionable is True
                        ),
                        description=f"the {item_family.value} submenu",
                    )

            return await self._navigate_selector(item, item_family, state)

    async def _navigate_selector(
        self, item: MenuItem, family: MenuFamily, state: GameState
    ) -> GameState:
        """Move within one currently observed selector without changing menus."""
        from aw2_lab.ui_state import _MENU_ITEMS

        rows = state.ui.menu.items or _MENU_ITEMS.get(family.value)
        selected = state.ui.menu.selected_item
        if rows is None or selected not in rows or item not in rows:
            raise await self._fail("Requested item is not in the current selector", state)
        delta = rows.index(item) - rows.index(selected)
        key, name = (_KEY_DOWN, "down") if delta > 0 else (_KEY_UP, "up")
        for _ in range(abs(delta)):
            current = state.ui.menu.selected_item
            if current not in rows:
                raise await self._fail("Selector changed during menu navigation", state)
            next_index = rows.index(current) + (1 if delta > 0 else -1)
            expected = rows[next_index]
            await self._tap(f"menu-{name}", key, observe_release=item is not MenuItem.END)

            def selection_matches(value: GameState, expected: MenuItem = expected) -> bool:
                return value.ui.menu.family is family and value.ui.menu.selected_item is expected

            state = await self._wait_for(
                selection_matches,
                description=f"menu selection {expected.value}",
            )
        return state

    @staticmethod
    def _menu_family_for_item(item: MenuItem) -> MenuFamily | None:
        from aw2_lab.ui_state import _MENU_ITEMS

        return next(
            (MenuFamily(family) for family, rows in _MENU_ITEMS.items() if item in rows), None
        )

    @staticmethod
    def _parent_item_for_family(family: MenuFamily) -> MenuItem | None:
        return {
            MenuFamily.INTEL: MenuItem.INTEL,
            MenuFamily.OPTIONS: MenuItem.OPTIONS,
        }.get(family)

    async def confirm(
        self,
        postcondition: Postcondition,
        *,
        label: str,
        frame_budget: int | None = None,
        poll_frames: int | None = None,
        wall_timeout: float | None = None,
    ) -> GameState:
        """Confirm an actionable menu choice and require its caller-defined result.

        The postcondition can recognize an opened submenu; callers then use
        ``navigate_menu`` with that submenu's observed family.
        """
        async with self._bounded_operation(timeout=wall_timeout):
            self._begin("confirm")
            state = await self._observe()
            if (
                state.ui.menu.family in (MenuFamily.UNRESOLVED, MenuFamily.MAP_INPUT)
                or not state.ui.menu.actionable
            ):
                raise await self._fail("Confirmation requires a recognized actionable menu", state)
            await self._tap(f"confirm-{label}", _KEY_A)
            return await self._wait_for(
                postcondition,
                description=f"postcondition {label}",
                frame_budget=frame_budget,
                poll_frames=poll_frames,
            )

    def _begin(self, operation: str) -> None:
        self._operation, self._frames_used = operation, 0
        self.inputs.clear()

    @asynccontextmanager
    async def _bounded_operation(self, *, timeout: float | None = None) -> AsyncIterator[None]:
        try:
            async with asyncio.timeout(timeout or self.limits.wall_timeout):
                yield
        except TimeoutError as error:
            state = self._last_state
            if state is None:
                state = await self._observe()
            raise await self._fail("Navigation wall-clock watchdog expired", state) from error

    async def _observe(self) -> GameState:
        state = await self.observe()
        self._last_state = state
        return state

    async def _tap(
        self,
        name: str,
        keys: int,
        *,
        minimum_gap: int = 0,
        frame_budget: int | None = None,
        map_cursor: tuple[int, int] | None = None,
        precondition: Postcondition | None = None,
        observe_release: bool = True,
        settle_frames: int = 0,
    ) -> None:
        count = self.limits.input_frames
        # Let cursor changes and new selectors settle before dispatching A.
        # Sampling release also makes consecutive button presses distinct.
        gap = max(self.limits.input_gap_frames, minimum_gap)
        budget = frame_budget or self.limits.frame_budget
        if self._frames_used + gap + count > budget:
            state = await self._observe()
            raise await self._fail("Navigation frame budget exhausted", state)
        before = self._last_state
        start = await self.bridge.advance_frames(gap)
        self._frames_used += gap
        if observe_release or map_cursor is not None or precondition is not None:
            state = await self._observe()
            if state.frame != start:
                raise await self._fail("Observed state frame does not match release gap", state)
            if map_cursor is not None:
                battle = before.battle.value if before is not None else None
                if (
                    battle is None
                    or not _same_map_turn(state, battle)
                    or _map_input_cursor(state) != map_cursor
                ):
                    raise await self._fail(f"Map input changed before {name}", state)
            if precondition is not None and not precondition(state):
                raise await self._fail(f"Menu input changed before {name}", state)
        elif before is None or start != (before.frame + gap) % (1 << 32):
            state = await self._observe()
            raise await self._fail("Bridge frame does not match release gap", state)
        end = await self.bridge.press_keys(keys, count)
        self.inputs.append(InputEvent(name, keys, count, start, end))
        self._frames_used += count
        if settle := min(settle_frames, budget - self._frames_used):
            self._frames_used += settle
            settled_frame = await self.bridge.advance_frames(settle)
            if settled_frame != (end + settle) % (1 << 32):
                state = await self._observe()
                raise await self._fail("Bridge frame does not match settling gap", state)
            end = settled_frame
        state = await self._observe()
        if state.frame != end:
            raise await self._fail("Observed state frame does not match input completion", state)

    async def _wait_for(
        self,
        predicate: Postcondition,
        *,
        description: str,
        frame_budget: int | None = None,
        poll_frames: int | None = None,
        guard: Postcondition | None = None,
        candidate_phases: frozenset[LifecyclePhase] | None = None,
        sample: IdentitySampler | None = None,
    ) -> GameState:
        budget = self.limits.frame_budget if frame_budget is None else frame_budget
        interval = self.limits.poll_frames if poll_frames is None else poll_frames
        state = self._last_state
        if state is None:
            state = await self._observe()
        while True:
            if guard is not None and not guard(state):
                raise await self._fail(f"Map input changed while waiting for {description}", state)
            if predicate(state):
                if not has_unsettled_map_cursor(state):
                    return state
                settled = await settle_map_cursor(
                    state,
                    observe=self._observe,
                    set_keys=self.bridge.set_keys,
                    advance_frames=self.bridge.advance_frames,
                    frame_budget=min(8, budget - self._frames_used),
                )
                self._frames_used += (settled.frame - state.frame) % (1 << 32)
                state = settled
                continue
            if self._frames_used + interval > budget:
                raise await self._fail(
                    f"Timed out waiting for {description} within frame budget", state
                )
            end = await self.bridge.advance_frames(interval)
            self._frames_used += interval
            # Always take a full snapshot at a candidate boundary or the last poll.
            if (
                candidate_phases is not None
                and guard is None
                and self._frames_used + interval <= budget
            ):
                frame, phase = await capture_lifecycle_phase(self.bridge)
                if frame != end:
                    state = await self._observe()
                    raise await self._fail("Lifecycle probe does not match polling frame", state)
                if phase not in candidate_phases:
                    # A sampler needs the settled unit table, so capture and offer
                    # the non-candidate poll instead of skipping it silently.
                    if sample is not None:
                        state, snapshot = await self._observe_with_snapshot()
                        if state.frame != end:
                            raise await self._fail(
                                "Observed state frame does not match polling frame", state
                            )
                        await sample(state, snapshot)
                    continue
            if sample is not None:
                state, snapshot = await self._observe_with_snapshot()
            else:
                state = await self._observe()
            if state.frame != end:
                raise await self._fail("Observed state frame does not match polling frame", state)
            if sample is not None:
                await sample(state, snapshot)

    async def _observe_with_snapshot(self) -> tuple[GameState, BattleMemorySnapshot]:
        """Capture the polled state and its raw RAM frame in one bridge capture."""
        observer = self.snapshot_observer
        if observer is None:
            raise RuntimeError("Identity sampling requires a snapshot observer")
        state, snapshot = await observer()
        # Keep the watchdog's failure context on the latest polled frame, exactly
        # as every other observation path does.
        self._last_state = state
        return state, snapshot

    async def _fail(self, message: str, state: GameState) -> NavigationError:
        screenshot: str | None = None
        if self.screenshot_writer is not None and self.screenshot_directory is not None:
            try:
                self.screenshot_directory.mkdir(parents=True, exist_ok=True)
                path = self.screenshot_directory / (
                    f"{self._operation}-frame-{state.frame}-{uuid4().hex}.png"
                )
                screenshot = str(await self.screenshot_writer(path))
            except OSError, RuntimeError, TimeoutError, ValueError:
                screenshot = None
        return NavigationError(
            message,
            NavigationFailureContext(
                self._operation,
                state.lifecycle.phase.value,
                state.frame,
                tuple(self.inputs),
                screenshot,
                state.ui.menu.family.value,
                state.ui.map_cursor.x,
                state.ui.map_cursor.y,
            ),
        )
