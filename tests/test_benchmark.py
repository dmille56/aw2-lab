"""ROM-independent checks for the tactical benchmark's controls and reports."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import SecretStr
from test_checkpoint_store import make_checkpoint
from test_state_validation import memory as memory  # noqa: PLC0414
from test_state_validation import snapshot

from aw2_lab.api_contract import StateResponse, summary_from_controller
from aw2_lab.authorization import AuthorizationService
from aw2_lab.benchmark import Scenario, prepare_trial, run_reply, variants
from aw2_lab.benchmark_cases import (
    CASES,
    REFERENCE_MATCH,
    BenchmarkError,
    board_metrics,
    command_metrics,
    recorded_reply,
)
from aw2_lab.checkpoint_store import CheckpointStore
from aw2_lab.command_journal import JournalEvent, new_journal_entry
from aw2_lab.match_contract import (
    CommandStatus,
    Coordinate,
    EndTurnAction,
    MatchLifecycle,
    PlayerSlot,
    PurchaseAction,
)
from aw2_lab.match_observation import MatchObservationTracker
from aw2_lab.state_decoder import decode_snapshot


def terminal(slot, action, revision, *, status=CommandStatus.COMPLETED):
    return new_journal_entry(
        event=JournalEvent.TERMINAL,
        command_id=uuid4(),
        request_id=uuid4(),
        match_id=REFERENCE_MATCH,
        operation_name="gameplay",
        payload_fingerprint="0" * 64,
        payload={"player_slot": slot, "action": action.model_dump(mode="json")},
        accepted_revision=revision - 1,
        expected_revision=revision - 1,
        resulting_revision=revision,
        status=status,
    )


def test_reply_is_complete_and_ignores_uncommitted_commands():
    case = replace(CASES[0], reply_revisions=(2, 3))
    attempt = PurchaseAction(property=Coordinate(x=1, y=2), unit_type="Tank")
    accepted = terminal(case.opponent, attempt, 2)
    rejected = terminal(case.opponent, attempt, 2, status=CommandStatus.REJECTED)
    handoff = terminal(case.opponent, EndTurnAction(), 3)
    assert recorded_reply(case, (accepted, rejected, handoff)) == (attempt, EndTurnAction())
    with pytest.raises(BenchmarkError, match="missing or incomplete"):
        recorded_reply(case, (rejected, handoff))


def test_variants_isolate_the_prompt_and_tool_changes():
    baseline, prompt, tools = variants(CASES[0], "compact", None)
    assert (baseline.profile, prompt.profile, tools.profile) == ("compact", "compact", "standard")
    assert baseline.prompt_suffix == tools.prompt_suffix == ""
    assert prompt.prompt_suffix == CASES[0].prompt
    assert variants(CASES[0], "standard", "candidate")[1].prompt_suffix == "candidate"
    assert variants(CASES[0], "standard", None)[2].profile == "compact"


def test_command_metrics_only_count_the_acting_model_and_use_purchase_aliases():
    slot = PlayerSlot.SLOT_1
    purchase = PurchaseAction(property=Coordinate(x=1, y=2), unit_type="missiles")
    alternative = PurchaseAction(property=Coordinate(x=2, y=2), unit_type="md tank")
    result = command_metrics(
        (
            terminal(slot, purchase, 2),
            terminal(slot, alternative, 3),
            terminal(slot, EndTurnAction(), 4),
            terminal(slot, purchase, 5, status=CommandStatus.REJECTED),
            terminal(PlayerSlot.SLOT_2, purchase, 6),
        ),
        slot,
    )
    assert result["purchase_spend"]["Missiles"] == 12000
    assert len(result["purchase_spend"]) == 2
    assert result["air_only_purchase_spend"] == 12000
    assert result["voluntary_end_turn"] is True
    assert result["completed_commands"] == 3 and result["rejected_commands"] == 1


def test_trials_fork_same_state_into_fresh_match_and_credentials(memory, tmp_path):
    manifest, state = make_checkpoint(memory)
    tracker = MatchObservationTracker(manifest.match.match_id)
    observed = tracker.commit_boundary(decode_snapshot(snapshot(memory)))
    initial = StateResponse(
        summary=summary_from_controller(manifest.match), settled=True, observation=observed
    )
    scenario = Scenario(CASES[0], manifest, state, initial, ())
    first = prepare_trial(tmp_path / "trial-one", scenario)
    second = prepare_trial(tmp_path / "trial-two", scenario)
    assert len({manifest.match.match_id, first[0], second[0]}) == 3
    assert first[1:] != second[1:]
    for folder, (identifier, operator, tokens) in zip(("trial-one", "trial-two"), (first, second)):
        storage = tmp_path / folder / "storage"
        store = CheckpointStore(storage / "checkpoints")
        recovered, recovered_state = store.load(store.current().checkpoint_id)
        assert recovered_state == state
        assert recovered.match.match_id == identifier
        assert recovered.match.revision == manifest.match.revision
        assert recovered.match.configuration == manifest.match.configuration
        assert recovered.identity_metadata == manifest.identity_metadata
        authorization = AuthorizationService(storage / "authorization.json", SecretStr(operator))
        for slot, token in tokens.items():
            principal = authorization.authenticate(SecretStr(token))
            assert (principal.match_id, principal.player_slot) == (identifier, slot)
    metrics = board_metrics(initial, initial, CASES[0])
    assert metrics["net_original_unit_value_change"] == 0


@pytest.mark.anyio
async def test_fixed_reply_skips_rejected_action_and_uses_latest_revision():
    case = CASES[0]
    buy = PurchaseAction(property=Coordinate(x=1, y=2), unit_type="Tank")
    scenario = SimpleNamespace(case=case, reply=(buy, EndTurnAction()))

    def state(revision, active):
        return SimpleNamespace(
            settled=True,
            summary=SimpleNamespace(lifecycle=MatchLifecycle.PLAYABLE, revision=revision),
            observation=SimpleNamespace(
                game_state=SimpleNamespace(
                    battle=SimpleNamespace(value=SimpleNamespace(active_player_slot=active))
                )
            ),
        )

    before, rejected, handed_back = state(10, 1), state(10, 1), state(11, 2)
    player = SimpleNamespace(
        state=AsyncMock(side_effect=(rejected, handed_back)),
        submit=AsyncMock(return_value=SimpleNamespace(command_id=uuid4())),
        wait_for_command=AsyncMock(
            side_effect=(
                SimpleNamespace(status=CommandStatus.REJECTED, error=None),
                SimpleNamespace(status=CommandStatus.COMPLETED, error=None),
            )
        ),
    )
    match = uuid4()
    after, results = await run_reply(player, match, scenario, before)
    assert after is handed_back
    assert [call.args for call in player.submit.await_args_list] == [
        (match, 10, buy),
        (match, 10, EndTurnAction()),
    ]
    assert [row["status"] for row in results] == ["rejected", "completed"]
