"""ROM-independent tests for command-boundary identity and revision tracking."""

from dataclasses import replace
from struct import pack_into
from uuid import uuid4

import pytest
from test_state_validation import memory as memory  # noqa: PLC0414 -- re-export pytest fixture
from test_state_validation import snapshot

from aw2_lab.lifecycle import LifecyclePhase
from aw2_lab.match_observation import (
    ActionReadiness,
    IdentityStatus,
    MatchObservationMetadata,
    MatchObservationTracker,
    RevisionCause,
    ScreenshotReference,
)
from aw2_lab.state_decoder import decode_identity_observations, decode_snapshot
from aw2_lab.state_model import ObservedValue, ValueStatus
from aw2_lab.state_validation import ValidationStatus, validate_battle_snapshot
from aw2_lab.unit_identity import UnitObservation


def decode(memory, frame: int = 123):
    return decode_snapshot(replace(snapshot(memory), frame=frame))


def test_match_observations_attach_identity_revision_and_read_without_mutation(memory) -> None:
    tracker = MatchObservationTracker(uuid4())
    first = tracker.commit_boundary(decode(memory))
    first_ids = {unit.reference: unit.identity_id for unit in first.unit_identities}

    _, ewram, _ = memory
    ewram[0x22692] = 1  # The first unit moved; its slot and type are unchanged.
    moved = tracker.commit_boundary(decode(memory, 124))
    moved_ids = {unit.reference: unit.identity_id for unit in moved.unit_identities}

    assert moved.match_id == first.match_id
    assert moved.revision == first.revision + 1
    assert moved_ids == first_ids
    assert moved.action_readiness is ActionReadiness.READY
    assert tracker.read() is moved
    assert tracker.revision == moved.revision
    assert ScreenshotReference.for_observation(moved) == ScreenshotReference(
        moved.match_id, moved.revision, moved.game_state.frame
    )


def test_destroyed_and_reused_slot_gets_new_public_identity(memory) -> None:
    tracker = MatchObservationTracker(uuid4())
    original = tracker.commit_boundary(decode(memory))
    original_id = next(item.identity_id for item in original.unit_identities if item.reference == 1)

    _, ewram, _ = memory
    ewram[0x22690] = 0
    absent = tracker.commit_boundary(decode(memory, 124))
    assert 1 not in {item.reference for item in absent.unit_identities}

    ewram[0x22690] = 1
    replacement = tracker.commit_boundary(decode(memory, 125))
    replacement_id = next(
        item.identity_id for item in replacement.unit_identities if item.reference == 1
    )
    assert replacement_id != original_id


def test_intermediate_sample_rotates_same_type_rebuild_within_a_window(memory) -> None:
    # A computer turn destroys a unit and rebuilds the same type in the freed
    # slot before the next committed boundary; intermediate samples observe the
    # empty slot so the replacement cannot inherit the destroyed unit's identity.
    tracker = MatchObservationTracker(uuid4())
    first = tracker.commit_boundary(decode(memory))
    original_id = next(item.identity_id for item in first.unit_identities if item.reference == 1)

    _, ewram, _ = memory
    ewram[0x22690] = 0
    assert tracker.observe_intermediate(decode(memory, 124)) is True
    ewram[0x22690] = 1
    assert tracker.observe_intermediate(decode(memory, 125)) is True

    following = tracker.commit_boundary(decode(memory, 126))
    replacement_id = next(
        item.identity_id for item in following.unit_identities if item.reference == 1
    )
    assert replacement_id != original_id
    assert following.revision == first.revision + 1


def test_committed_boundary_without_intermediate_sample_keeps_stale_identity(memory) -> None:
    # Control: the same destroy/rebuild inside one uncommitted window is
    # indistinguishable at the boundary alone, which is the hazard the
    # intermediate sampling removes.
    tracker = MatchObservationTracker(uuid4())
    first = tracker.commit_boundary(decode(memory))
    original_id = next(item.identity_id for item in first.unit_identities if item.reference == 1)

    _, ewram, _ = memory
    ewram[0x22690] = 0
    ewram[0x22690] = 1
    following = tracker.commit_boundary(decode(memory, 126))
    replacement_id = next(
        item.identity_id for item in following.unit_identities if item.reference == 1
    )
    assert replacement_id == original_id


def test_intermediate_sample_does_not_publish_or_advance(memory) -> None:
    tracker = MatchObservationTracker(uuid4())
    first = tracker.commit_boundary(decode(memory))

    assert tracker.observe_intermediate(decode(memory, 124)) is True
    assert tracker.revision == first.revision
    assert tracker.read() is first
    assert tracker.checkpoint_metadata().revision == first.revision

    # The last-committed frame is untouched, so command boundaries still advance.
    moved = tracker.commit_boundary(decode(memory, 125))
    assert moved.revision == first.revision + 1
    assert {item.reference: item.identity_id for item in moved.unit_identities} == {
        item.reference: item.identity_id for item in first.unit_identities
    }


def test_intermediate_sample_rejects_unusable_snapshots_without_changing_ledger(memory) -> None:
    tracker = MatchObservationTracker(uuid4())
    tracker.commit_boundary(decode(memory))
    before = tracker.checkpoint_metadata()

    unavailable = replace(
        decode(memory, 124),
        battle=ObservedValue(ValueStatus.UNAVAILABLE, None, ("fixture unavailable",)),
    )
    assert tracker.observe_intermediate(unavailable) is False

    computer_turn = decode(memory, 124)
    wrong_phase = replace(
        computer_turn,
        validation=replace(
            computer_turn.validation,
            lifecycle=replace(
                computer_turn.validation.lifecycle, phase=LifecyclePhase.BATTLE_COMPUTER_TURN
            ),
        ),
    )
    assert tracker.observe_intermediate(wrong_phase) is False
    assert tracker.checkpoint_metadata() == before


def test_intermediate_sample_is_skipped_during_restore_and_after_continuity_loss(memory) -> None:
    tracker = MatchObservationTracker(uuid4())
    tracker.commit_boundary(decode(memory))
    metadata = MatchObservationMetadata.from_dict(tracker.checkpoint_metadata().to_dict())
    pending = MatchObservationTracker.from_checkpoint(metadata, durable_revision_floor=8)

    assert pending.observe_intermediate(decode(memory, 124)) is False
    pending.commit_boundary(decode(memory, 125), cause=RevisionCause.RESTORE)
    assert pending.observe_intermediate(decode(memory, 126)) is True

    tracker.mark_uncertain("fixture continuity loss")
    assert tracker.observe_intermediate(decode(memory, 127)) is False


def test_probe_observations_rotate_same_type_rebuild_without_live_battle(memory) -> None:
    # Blocked combat phases refuse to publish live battle data, so a CPU
    # resolution window probes the raw unit table instead. The probe folds into
    # the ledger through observe_observations and never advances a revision.
    tracker = MatchObservationTracker(uuid4())
    first = tracker.commit_boundary(decode(memory))
    battle = first.game_state.battle.value
    assert battle is not None
    original_id = next(item.identity_id for item in first.unit_identities if item.reference == 1)
    original_type = next(unit.unit_type for unit in battle.units if unit.reference == 1)

    def probe() -> tuple[UnitObservation, ...]:
        return tuple(
            UnitObservation(reference=unit.reference, unit_type=unit.unit_type, x=unit.x, y=unit.y)
            for unit in battle.units
        )

    _, ewram, _ = memory
    emptied = tuple(item for item in probe() if item.reference != 1)
    ewram[0x22690] = 0
    assert tracker.observe_observations(124, emptied) is True
    ewram[0x22690] = original_type
    assert tracker.observe_observations(125, probe()) is True
    assert tracker.revision == first.revision
    assert tracker.read() is first

    following = tracker.commit_boundary(decode(memory, 126))
    replacement_id = next(
        item.identity_id for item in following.unit_identities if item.reference == 1
    )
    assert replacement_id != original_id


def test_probe_observations_reject_stale_frames_and_uncertain_ledgers(memory) -> None:
    tracker = MatchObservationTracker(uuid4())
    first = tracker.commit_boundary(decode(memory))
    battle = first.game_state.battle.value
    assert battle is not None
    observations = tuple(
        UnitObservation(reference=unit.reference, unit_type=unit.unit_type, x=unit.x, y=unit.y)
        for unit in battle.units
    )

    # A probe frame may not predate the last committed boundary.
    assert tracker.observe_observations(first.game_state.frame - 1, observations) is False

    tracker.mark_uncertain("fixture continuity loss")
    assert tracker.observe_observations(first.game_state.frame + 1, observations) is False


def test_decode_identity_observations_gate_on_strict_validation(memory) -> None:
    captured = replace(snapshot(memory), frame=200)
    report = validate_battle_snapshot(captured)
    observations = decode_identity_observations(captured, report)
    assert observations is not None
    battle = decode_snapshot(captured).battle.value
    assert battle is not None
    assert {(item.reference, item.unit_type, item.x, item.y) for item in observations} == {
        (unit.reference, unit.unit_type, unit.x, unit.y) for unit in battle.units
    }

    # An unvalidated unit table yields no information, never a guess.
    invalid_units = replace(report.units, status=ValidationStatus.INVALID)
    assert decode_identity_observations(captured, replace(report, units=invalid_units)) is None
    # Result screens are outside the probe phases even when the table validates.
    result_report = replace(
        report,
        lifecycle=replace(report.lifecycle, phase=LifecyclePhase.RESULT_SUMMARY),
    )
    assert decode_identity_observations(captured, result_report) is None


def test_checkpoint_restores_identity_and_advances_past_durable_revision(memory) -> None:
    tracker = MatchObservationTracker(uuid4())
    committed = tracker.commit_boundary(decode(memory))
    identity_ids = {item.reference: item.identity_id for item in committed.unit_identities}
    metadata = MatchObservationMetadata.from_dict(tracker.checkpoint_metadata().to_dict())
    restored = MatchObservationTracker.from_checkpoint(metadata, durable_revision_floor=8)

    assert restored.revision == 9
    with pytest.raises(ValueError, match="cause=RESTORE"):
        restored.commit_boundary(decode(memory))

    after_restore = restored.commit_boundary(decode(memory), cause=RevisionCause.RESTORE)
    assert after_restore.revision == 9
    assert {
        item.reference: item.identity_id for item in after_restore.unit_identities
    } == identity_ids
    after_command = restored.commit_boundary(decode(memory, 124))
    assert after_command.revision == 10


def test_debug_mutation_and_rollback_invalidate_revisions_even_at_same_frame(memory) -> None:
    tracker = MatchObservationTracker(uuid4())
    first = tracker.commit_boundary(decode(memory))
    debug = tracker.commit_boundary(decode(memory), cause=RevisionCause.DEBUG_MUTATION)
    rollback = tracker.commit_boundary(decode(memory), cause=RevisionCause.ROLLBACK)

    assert (first.revision, debug.revision, rollback.revision) == (1, 2, 3)


def test_unavailable_boundary_invalidates_identity_continuity(memory) -> None:
    tracker = MatchObservationTracker(uuid4())
    tracker.commit_boundary(decode(memory))
    state = decode(memory, 124)
    blocked = replace(
        state,
        battle=ObservedValue(ValueStatus.UNKNOWN, None, ("fixture unavailable",)),
    )

    with pytest.raises(ValueError, match="validated live battle data"):
        tracker.commit_boundary(blocked)
    assert not tracker.continuity_valid
    with pytest.raises(RuntimeError, match="continuity is unknown"):
        tracker.commit_boundary(decode(memory, 125))


def test_terminal_result_commits_without_publishing_retained_unit_state(memory) -> None:
    tracker = MatchObservationTracker(uuid4())
    tracker.commit_boundary(decode(memory))
    _, ewram, _ = memory
    pack_into("<I", ewram, 0xD610, 0x0849D56C)
    result = decode(memory, 124)

    terminal = tracker.commit_terminal_boundary(result)

    assert terminal.revision == 2
    assert terminal.game_state is result
    assert terminal.identity_status is IdentityStatus.UNAVAILABLE
    assert terminal.unit_identities == ()
    assert terminal.action_readiness is ActionReadiness.UNKNOWN
    assert tracker.read() is terminal
