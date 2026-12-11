"""Aggregate spend and runtime from a tournament's saved attempts."""

from dataclasses import asdict
from datetime import UTC, datetime
from typing import TypedDict

from aw2_lab.ai_turn_log import InferenceCost, TurnMetrics
from aw2_lab.match_contract import PlayerSlot
from aw2_lab.tournament import HEARTBEAT_STALE_AFTER, Tournament


class AttemptRuntime(TypedDict):
    game_id: str
    number: int
    status: str
    seconds: float | None
    cumulative_seconds: float | None
    runtime_partial: bool
    cost: dict[str, str | bool]
    cumulative_cost: dict[str, str | bool]


class RuntimeSummary(TypedDict):
    attempts: list[AttemptRuntime]
    unscored_costs: list[dict[str, object]]
    models: list[dict[str, object]]
    attempts_without_timing: int


def cost_data(cost: InferenceCost) -> dict[str, str | bool]:
    return {"usd": str(cost.usd), "reported": cost.reported, "incomplete": cost.incomplete}


def runtime_summary(run: Tournament, *, now: datetime | None = None) -> RuntimeSummary:
    now = now or datetime.now(UTC)
    heartbeat = run.heartbeat_at
    stale = heartbeat is None or (now - heartbeat).total_seconds() >= HEARTBEAT_STALE_AFTER
    failed_costs = {status: InferenceCost() for status in ("failed", "interrupted", "timed_out")}
    failed_counts = dict.fromkeys(failed_costs, 0)
    model_timings = {model: TurnMetrics() for model in run.config.models}
    cumulative_cost = InferenceCost()
    cumulative_seconds: float | None = None
    runtime_partial = False
    attempts_without_timing = 0
    attempts: list[AttemptRuntime] = []
    for game in run.games:
        for number, attempt in enumerate(game.attempts, 1):
            duration = attempt.duration_seconds
            if attempt.status == "running" and run.status == "running" and attempt.started_at:
                end = heartbeat if stale else now
                if end is not None:
                    duration = max(0, (end - attempt.started_at).total_seconds())
                runtime_partial |= stale
            runtime_partial |= duration is None
            if duration is not None:
                cumulative_seconds = (cumulative_seconds or 0) + duration

            cost = InferenceCost(incomplete=attempt.costs is None)
            for slot in (PlayerSlot.SLOT_1, PlayerSlot.SLOT_2):
                if (slot_cost := (attempt.costs or {}).get(slot)) is not None:
                    cost.add(slot_cost)
            cumulative_cost.add(cost)
            if attempt.status in failed_costs:
                failed_costs[attempt.status].add(cost)
                failed_counts[attempt.status] += 1

            if attempt.turn_metrics is None:
                attempts_without_timing += 1
            else:
                for slot, model in (
                    (PlayerSlot.SLOT_1, game.slot_1),
                    (PlayerSlot.SLOT_2, game.slot_2),
                ):
                    if (metrics := attempt.turn_metrics.get(slot)) is not None:
                        model_timings[model].add(metrics)

            attempts.append(
                {
                    "game_id": game.id,
                    "number": number,
                    "status": attempt.status,
                    "seconds": duration,
                    "cumulative_seconds": cumulative_seconds,
                    "runtime_partial": runtime_partial,
                    "cost": cost_data(cost),
                    "cumulative_cost": cost_data(cumulative_cost),
                }
            )
    return {
        "attempts": attempts,
        "unscored_costs": [
            {"status": status, "attempts": failed_counts[status], "cost": cost_data(cost)}
            for status, cost in failed_costs.items()
            if failed_counts[status]
        ],
        "models": [
            {"model_id": model, **asdict(metrics)} for model, metrics in model_timings.items()
        ],
        "attempts_without_timing": attempts_without_timing,
    }
