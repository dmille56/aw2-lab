"""ROM-independent checks for computer-seat power activation sampling."""

from __future__ import annotations

from test_match_controller import run_async_test
from test_state_validation import memory as memory  # noqa: PLC0414 -- re-export pytest fixture
from test_state_validation import snapshot

from aw2_lab.match_observation import (
    ObservedPowerActivation,
    PowerActivationCollector,
    TurnResolutionSampler,
)
from aw2_lab.state_decoder import decode_power_observations, decode_snapshot
from aw2_lab.state_validation import validate_battle_snapshot

_COMPUTER_BASE = 0x23284 + 2 * 60


def _frame(memory, *, control=None, co_id=None, active_power=None, use_counter=None):
    """Return one validated sample whose computer-seat record is customized."""
    layout, ewram, iwram = memory
    buffer = bytearray(ewram)
    if control is not None:
        buffer[_COMPUTER_BASE + 0x1B] = control
    if co_id is not None:
        buffer[_COMPUTER_BASE + 0x1D] = co_id
    if active_power is not None:
        buffer[_COMPUTER_BASE + 0x1E] = active_power
    if use_counter is not None:
        buffer[_COMPUTER_BASE + 0x25] = use_counter
    frame = snapshot((layout, buffer, iwram))
    return decode_snapshot(frame), frame


def test_probe_reads_validated_computer_records(memory) -> None:
    state, frame = _frame(memory, active_power=2)
    observations = decode_power_observations(frame, state.validation)
    assert observations is not None
    computer = next(item for item in observations if item.slot == 2)
    assert (
        computer.control_type,
        computer.co_id,
        computer.active_power,
        computer.use_counter,
    ) == (2, 2, 2, 0)


def test_probe_reports_no_information_for_unvalidated_frames(memory) -> None:
    state, frame = _frame(memory, active_power=1)
    layout, ewram, iwram = memory
    # Clear a unit record so the unit table no longer validates strictly.
    broken = bytearray(ewram)
    broken[0x22690] = 0xFF
    broken_frame = snapshot((layout, broken, iwram))
    assert decode_power_observations(broken_frame, validate_battle_snapshot(broken_frame)) is None
    assert decode_power_observations(frame, state.validation) is not None


def test_collector_announces_each_computer_activation_once(memory) -> None:
    collector = PowerActivationCollector()
    idle, idle_frame = _frame(memory, active_power=0)
    normal, normal_frame = _frame(memory, active_power=1)
    active, active_frame = _frame(memory, active_power=2)
    collector.observe(idle, idle_frame)
    assert collector.activations == []
    collector.observe(normal, normal_frame)
    collector.observe(active, active_frame)
    # The idle-to-active transition announces once; the later frame in the same
    # turn does not re-announce an already active power.
    assert collector.activations == [ObservedPowerActivation(slot=2, co_id=2, power="co_power")]
    collector.observe(active, active_frame)
    assert len(collector.activations) == 1


def test_collector_seed_announces_early_activations_but_not_persistence(memory) -> None:
    # Seeded from the committed records, the first window sample that already
    # shows an activated computer power is announced...
    collector = PowerActivationCollector()
    idle, _ = _frame(memory, active_power=0)
    collector.seed(idle.battle.value.players)
    activated, activated_frame = _frame(memory, active_power=2)
    collector.observe(activated, activated_frame)
    assert collector.activations == [ObservedPowerActivation(slot=2, co_id=2, power="super_power")]
    # ...while a power persisting from an earlier window stays a baseline.
    persisted = PowerActivationCollector()
    active, active_frame = _frame(memory, active_power=2)
    persisted.seed(active.battle.value.players)
    persisted.observe(active, active_frame)
    assert persisted.activations == []


def test_collector_detects_repeated_activation_without_idle_sample(memory) -> None:
    # A Super Power replacing an active CO Power raises the use counter even
    # when no sample observes the idle interval between the two activations.
    collector = PowerActivationCollector()
    idle, _ = _frame(memory, active_power=0, use_counter=0)
    collector.seed(idle.battle.value.players)
    co, co_frame = _frame(memory, active_power=1, use_counter=1)
    collector.observe(co, co_frame)
    repeated, repeated_frame = _frame(memory, active_power=2, use_counter=2)
    collector.observe(repeated, repeated_frame)
    assert collector.activations == [
        ObservedPowerActivation(slot=2, co_id=2, power="co_power"),
        ObservedPowerActivation(slot=2, co_id=2, power="super_power"),
    ]
    # A rising counter without an active power is not an announcement.
    idle_again, idle_frame = _frame(memory, active_power=0, use_counter=3)
    collector.observe(idle_again, idle_frame)
    assert len(collector.activations) == 2


def test_collector_ignores_humans_missing_samples_and_mid_window_arrivals(memory) -> None:
    collector = PowerActivationCollector()
    human, human_frame = _frame(memory, control=1, active_power=2)
    collector.observe(human, human_frame)
    assert collector.activations == []
    # A missing snapshot or unvalidated probe carries no information.
    collector.observe(human, None)
    assert collector.activations == []
    # A seat first seen mid-window with an active power only baselines.
    activated, activated_frame = _frame(memory, active_power=2)
    collector.observe(activated, activated_frame)
    assert collector.activations == []
    collector.observe(activated, activated_frame)
    assert collector.activations == []


def test_collector_baseline_survives_a_changed_co_identity(memory) -> None:
    collector = PowerActivationCollector()
    idle, idle_frame = _frame(memory, co_id=2, active_power=0)
    collector.observe(idle, idle_frame)
    changed, changed_frame = _frame(memory, co_id=3, active_power=2)
    collector.observe(changed, changed_frame)
    # A co-identity change inside the window is not an announcement.
    assert collector.activations == []


@run_async_test
async def test_resolution_sampler_forwards_to_identity_and_power_watchers(memory) -> None:
    seen: list[tuple[object, object]] = []

    class IdentityStub:
        async def __call__(self, state, snapshot=None):
            seen.append((state, snapshot))
            return True

    collector = PowerActivationCollector()
    sampler = TurnResolutionSampler(IdentityStub(), collector)  # type: ignore[arg-type]
    idle, idle_frame = _frame(memory, active_power=0)
    assert await sampler(idle, idle_frame) is True
    activated, activated_frame = _frame(memory, active_power=1)
    assert await sampler(activated, activated_frame) is True
    assert seen == [(idle, idle_frame), (activated, activated_frame)]
    assert collector.activations == [ObservedPowerActivation(slot=2, co_id=2, power="co_power")]
