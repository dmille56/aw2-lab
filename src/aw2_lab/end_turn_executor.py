"""Execute End Turn and verify the next playable turn or match result."""

from __future__ import annotations

from dataclasses import dataclass

from aw2_lab.action_navigation import ActionNavigator
from aw2_lab.lifecycle import LifecyclePhase
from aw2_lab.match_contract import CommandRequest, EndTurnAction, ErrorCode, MatchLifecycle
from aw2_lab.match_controller import CommandRejected, MutationOutcome
from aw2_lab.match_observation import (
    ActionReadiness,
    IdentityStatus,
    MatchObservation,
    MatchObservationTracker,
    PowerActivationCollector,
    TurnIdentitySampler,
    TurnResolutionSampler,
)
from aw2_lab.state_model import ValueStatus
from aw2_lab.ui_state import MenuFamily, MenuItem

_TERMINAL_PHASES = frozenset(
    {
        LifecyclePhase.RESULT_SEQUENCE,
        LifecyclePhase.VICTORY_PRESENTATION,
        LifecyclePhase.DEFEAT_PRESENTATION,
        LifecyclePhase.RESULT_SUMMARY,
        LifecyclePhase.SAVE_PROGRESS_PROMPT,
    }
)


@dataclass(slots=True)
class EndTurnActionExecutor:
    """End the active player's turn, recording actual post-upkeep state."""

    navigator: ActionNavigator
    tracker: MatchObservationTracker

    async def execute(
        self, request: CommandRequest, observation: MatchObservation
    ) -> MutationOutcome:
        if not isinstance(request.action, EndTurnAction):
            raise CommandRejected(ErrorCode.UNSUPPORTED_FEATURE, "Only end_turn is supported")
        battle = observation.game_state.battle.value
        if (
            observation.action_readiness is not ActionReadiness.READY
            or observation.identity_status is not IdentityStatus.AVAILABLE
            or battle is None
            or observation.game_state.lifecycle.phase is not LifecyclePhase.BATTLE_PLAYER_TURN
        ):
            raise CommandRejected(
                ErrorCode.OBSERVATION_UNAVAILABLE,
                "End Turn requires a ready, identified player-turn observation",
            )

        opened = await self.navigator.open_command_menu(settle_first=True)
        selected = await self.navigator.navigate_menu(MenuItem.END, opened_menu=opened)
        powers = PowerActivationCollector()
        if any(player.control_type == 2 for player in battle.players):
            # Seed the baseline from the committed records so an activation
            # already present in the window's first sample is still announced.
            powers.seed(battle.players)
            # Computer seats resolve their AI turns automatically; animation-heavy
            # CPU turns need the extended resolution budget. Sampling intermediate
            # states and the raw unit table of their shared RAM frame inside
            # blocked combat phases keeps unit identities correct when a destroyed
            # slot is reused by a same-type rebuild inside the uncommitted window.
            # The same samples also watch the raw player records so a CO Power the
            # computer activates inside the window can be announced even though
            # publication never captures intermediate frames.
            final_state = await self.navigator.confirm_end_turn(
                selected_menu=selected,
                frame_budget=self.navigator.limits.cpu_resolution_frame_budget,
                wall_timeout=self.navigator.limits.cpu_wall_timeout,
                identity_sampler=TurnResolutionSampler(TurnIdentitySampler(self.tracker), powers),
            )
        else:
            final_state = await self.navigator.confirm_end_turn(selected_menu=selected)
        if final_state.lifecycle.phase in _TERMINAL_PHASES:
            committed = self.tracker.commit_terminal_boundary(final_state)
            return MutationOutcome(
                observation=committed,
                lifecycle=MatchLifecycle.FINISHED,
                power_activations=tuple(powers.activations),
            )

        next_battle = final_state.battle.value
        # Defeated armies may retain player records. Use the observed next army
        # and verify its circular day transition instead of assuming contiguous turns.
        expected_player = next_battle.active_player_slot if next_battle is not None else None
        expected_day = battle.day + int(
            expected_player is not None and expected_player <= battle.active_player_slot
        )
        if (
            final_state.lifecycle.phase is not LifecyclePhase.BATTLE_PLAYER_TURN
            or final_state.ui.menu.family is not MenuFamily.MAP_INPUT
            or final_state.battle.status is not ValueStatus.AVAILABLE
            or next_battle is None
            or (expected_player == battle.active_player_slot and next_battle.day == battle.day)
            or next_battle.day != expected_day
            or not any(player.slot == expected_player for player in next_battle.players)
        ):
            raise RuntimeError("End Turn did not reach the expected next player/day boundary")
        # AW2 retains the used flag on embarked passengers across upkeep. They
        # cannot act until unloaded, which marks them used as part of that action.
        if any(
            unit.used_this_turn
            for unit in next_battle.units
            if unit.army_slot == expected_player and not unit.embarked
        ):
            raise RuntimeError("Next player's units were not reset at turn start")

        committed = self.tracker.commit_boundary(final_state)
        return MutationOutcome(
            observation=committed,
            lifecycle=MatchLifecycle.PLAYABLE,
            power_activations=tuple(powers.activations),
        )
