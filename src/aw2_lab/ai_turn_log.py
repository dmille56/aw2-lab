"""Read a private Pi event log as it grows and render bounded terminal output."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from math import floor
from pathlib import Path
from time import monotonic
from typing import Any, Literal

LogMode = Literal["summary", "details"]
_MAX_RECORD = 1024 * 1024
_DISPLAY_LIMIT = 1200
_PLAYER_COLORS = {1: 91, 2: 94, 3: 92, 4: 93}


def color_ai_log_prefix(prefix: str, player_slot: int) -> str:
    """Color the label only when stdout supports terminal styling."""
    color = _PLAYER_COLORS.get(player_slot)
    if (
        color is None
        or not sys.stdout.isatty()
        or "NO_COLOR" in os.environ
        or os.environ.get("TERM") == "dumb"
    ):
        return prefix
    return f"\x1b[{color}m{prefix}\x1b[0m"


def _display(text: str, token: str, limit: int = _DISPLAY_LIMIT) -> str:
    if token:
        text = text.replace(token, "[redacted]")
    clean = "".join(
        " " if char.isspace() else char
        for char in text[: limit + 1]
        if char.isprintable() or char.isspace()
    )
    return clean[:limit] + ("…" if len(text) > limit else "")


def render_pi_event(line: bytes, mode: LogMode, *, token: str = "") -> Iterator[str]:
    """Use final message blocks instead of repeated streaming deltas."""
    event = _decode_event(line)
    if event is not None:
        yield from _render_event(event, mode, token)


def _decode_event(line: bytes) -> dict[str, Any] | None:
    try:
        event = json.loads(line)
    except ValueError, RecursionError:
        return None
    return event if isinstance(event, dict) else None


def _render_event(event: dict[str, Any], mode: LogMode, token: str) -> Iterator[str]:
    kind = event.get("type")
    if kind in ("tool_execution_start", "tool_execution_end"):
        name = event.get("toolName")
        if not isinstance(name, str):
            return
        label = _display(name.removeprefix("mcp__aw2__").replace("_", " "), token, 100)
        if kind == "tool_execution_start":
            yield f"Calling {label}"
            if mode == "details" and "args" in event:
                yield "  Arguments: " + _display(
                    json.dumps(event["args"], ensure_ascii=False), token
                )
            return
        result = event.get("result")
        structured = result.get("structuredContent") if isinstance(result, dict) else None
        # Pi wraps the MCP response in its own tool result.
        body = (
            structured.get("structuredContent", structured)
            if isinstance(structured, dict)
            else None
        )
        error = event.get("isError") is True or (
            isinstance(structured, dict) and structured.get("isError") is True
        )
        status = body.get("status") if isinstance(body, dict) else None
        if (
            status is None
            and isinstance(body, dict)
            and isinstance(command := body.get("command"), dict)
        ):
            status = command.get("status")
        suffix = (
            f" ({_display(status.replace('_', ' '), token, 60)})" if isinstance(status, str) else ""
        )
        yield f"{label.capitalize()} {'failed' if error else 'returned'}{suffix}"
        if mode == "details" and result is not None:
            detail = (
                body if body is not None else (structured if structured is not None else result)
            )
            yield "  Result: " + _display(json.dumps(detail, ensure_ascii=False), token)
    elif mode == "details" and kind == "message_end":
        message = event.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            return
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind in ("thinking", "text"):
                    value = block.get(kind)
                    if isinstance(value, str) and value.strip():
                        label = "Thinking" if kind == "thinking" else "Assistant"
                        yield f"{label}: " + _display(value, token)


@dataclass
class InferenceCost:
    usd: Decimal = Decimal(0)
    reported: bool = False
    incomplete: bool = False

    def add(self, other: InferenceCost) -> None:
        self.usd += other.usd
        self.reported |= other.reported
        self.incomplete |= other.incomplete

    def record(self, message: dict[str, Any]) -> bool:
        usage = message.get("usage")
        cost = usage.get("cost") if isinstance(usage, dict) else None
        total = cost.get("total") if isinstance(cost, dict) else None
        if isinstance(cost, dict) and type(total) in (int, float):
            usd = Decimal(str(total))
            # Pi can calculate zero from missing price metadata. A provider zero
            # is distinguishable from that estimate.
            if usd.is_finite() and (
                usd > 0 or (usd == 0 and cost.get("totalFromProvider") is True)
            ):
                self.usd += usd
                self.reported = True
                return True
        self.incomplete = True
        return False

    def display(self) -> str:
        if not self.reported:
            return "unavailable"
        amount = "<$0.000001" if 0 < self.usd < Decimal("0.000001") else f"${self.usd:.6f}"
        return f"{amount} (partial)" if self.incomplete else amount


@dataclass
class TurnMetrics:
    turns: int = 0
    seconds: float = 0
    pi_startup: float = 0
    model: float = 0
    tools: float = 0
    pi_other: float = 0
    state_check: float = 0
    launcher: float = 0
    responses: int = 0
    costed_responses: int = 0

    def add(self, other: TurnMetrics) -> None:
        self.turns += other.turns
        self.seconds += other.seconds
        self.pi_startup += other.pi_startup
        self.model += other.model
        self.tools += other.tools
        self.pi_other += other.pi_other
        self.state_check += other.state_check
        self.launcher += other.launcher
        self.responses += other.responses
        self.costed_responses += other.costed_responses


@dataclass
class TurnTiming:
    pi_startup: float = 0
    model: float = 0
    tools: float = 0
    pi_other: float = 0
    state_check: float = 0
    cost: InferenceCost = field(default_factory=InferenceCost)
    reported_model: str | None = None
    responses: int = 0
    costed_responses: int = 0

    @contextmanager
    def measure_state_check(self) -> Iterator[None]:
        started = monotonic()
        try:
            yield
        finally:
            self.state_check += monotonic() - started

    def summary(self, elapsed: float) -> str:
        phases = {
            "Pi startup": self.pi_startup,
            "model": self.model,
            "tools": self.tools,
            "Pi other": self.pi_other,
            "state check": self.state_check,
        }
        phases = {"launcher": max(0, elapsed - sum(phases.values())), **phases}
        total = round(elapsed * 100)
        scaled = [seconds * 100 for seconds in phases.values()]
        rounded = [floor(value) for value in scaled]
        # Allocate leftover hundredths to the largest fractional parts.
        order = sorted(range(len(scaled)), key=lambda i: scaled[i] - rounded[i], reverse=True)
        for i in order[: total - sum(rounded)]:
            rounded[i] += 1
        return ", ".join(
            [f"total {total / 100:.2f}s"]
            + [f"{label} {value / 100:.2f}s" for label, value in zip(phases, rounded, strict=True)]
        )

    def metrics(self, elapsed: float) -> TurnMetrics:
        busy = self.pi_startup + self.model + self.tools + self.pi_other + self.state_check
        return TurnMetrics(
            turns=1,
            seconds=elapsed,
            pi_startup=self.pi_startup,
            model=self.model,
            tools=self.tools,
            pi_other=self.pi_other,
            state_check=self.state_check,
            launcher=max(0, elapsed - busy),
            responses=self.responses,
            costed_responses=self.costed_responses,
        )


@contextmanager
def time_ai_turn(
    mode: LogMode | None,
    prefix: str,
    *,
    configured_model: str | None = None,
    token: str = "",
    match_cost: InferenceCost | None = None,
    on_timing: Callable[[TurnMetrics], None] | None = None,
) -> Iterator[TurnTiming | None]:
    if mode is None and on_timing is None:
        yield None
        return
    started = monotonic()
    timing = TurnTiming()
    try:
        yield timing
    finally:
        elapsed = monotonic() - started
        if on_timing is not None:
            on_timing(timing.metrics(elapsed))
        if mode is not None:
            summary = f"{prefix} Timing: {timing.summary(elapsed)}"
            if timing.reported_model is not None:
                summary += f" · AI model: {_display(timing.reported_model, token)}"
            elif configured_model is not None:
                summary += f" · AI model: {_display(configured_model, token)} (configured)"
            print(summary, flush=True)
            if match_cost is not None:
                match_cost.add(timing.cost)
                print(
                    f"{prefix} Cost (estimated USD): turn {timing.cost.display()}, "
                    f"match total {match_cost.display()}",
                    flush=True,
                )


def _covered_time(intervals: list[tuple[float, float]]) -> float:
    """Measure the union of intervals, including concurrent calls only once."""
    end = float("-inf")
    covered = 0.0
    for start, stop in sorted(intervals):
        if stop > end:
            covered += stop - max(start, end)
            end = stop
    return covered


class _AttemptLog:
    def __init__(
        self,
        mode: LogMode | None,
        token: str,
        on_cost: Callable[[InferenceCost, bool], None] | None,
        track_timing: bool,
    ) -> None:
        self.mode = mode
        self.token = token
        self.on_cost = on_cost
        self.track_timing = track_timing
        self.process_bounds: tuple[float, float] | None = None
        self.first_activity: float | None = None
        self.tool_starts: defaultdict[tuple[str, str], deque[float]] = defaultdict(deque)
        self.tool_intervals: list[tuple[float, float]] = []
        self.model_intervals: list[tuple[float, float]] = []
        self.message_start: float | None = None
        self.first_tool_start: float | None = None
        self.cost = InferenceCost()
        self.reported_model: str | None = None
        self.response_ids: set[str] = set()
        self.response_pending = False
        self.responses = 0
        self.costed_responses = 0

    @contextmanager
    def measure_process(self) -> Iterator[None]:
        started = monotonic()
        try:
            yield
        finally:
            self.process_bounds = (started, monotonic())

    def record_timing(self, timing: TurnTiming) -> None:
        timing.cost.add(self.cost)
        timing.responses += self.responses
        timing.costed_responses += self.costed_responses
        if self.reported_model is not None:
            timing.reported_model = self.reported_model
        if self.process_bounds is None:
            return
        start, end = self.process_bounds
        if self.first_activity is None or self.first_activity >= end:
            timing.pi_other += end - start
            return
        ready = max(start, self.first_activity)

        def clip(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
            return [
                (max(ready, begins), min(end, finishes))
                for begins, finishes in intervals
                if max(ready, begins) < min(end, finishes)
            ]

        tools = clip(self.tool_intervals)
        busy = _covered_time(tools + clip(self.model_intervals))
        tool_time = _covered_time(tools)
        timing.pi_startup += ready - start
        timing.tools += tool_time
        timing.model += busy - tool_time
        timing.pi_other += max(0, end - ready - busy)

    def finish_message(
        self, end: float | None = None, lines: tuple[str, ...] = ()
    ) -> Iterator[str]:
        if self.first_tool_start is not None:
            end = self.first_tool_start if end is None else min(end, self.first_tool_start)
        if self.message_start is not None and end is not None:
            duration = end - self.message_start
            self.model_intervals.append((self.message_start, end))
            if self.mode == "details":
                for line in lines or ("Thinking:",):
                    yield f"{line} [{duration:.2f}s]"
        self.message_start = self.first_tool_start = None

    def render(self, line: bytes) -> Iterator[str]:
        event = _decode_event(line)
        if event is None:
            return
        kind = event.get("type")
        now = monotonic() if self.track_timing else 0
        message = event.get("message")
        name = event.get("toolName")
        is_tool = isinstance(name, str) and kind in ("tool_execution_start", "tool_execution_end")
        if self.first_activity is None and (
            is_tool or (isinstance(message, dict) and message.get("role") == "assistant")
        ):
            self.first_activity = now
        if isinstance(message, dict) and message.get("role") == "assistant":
            if kind == "message_start":
                self.cost.incomplete |= self.response_pending
                self.response_pending = True
                yield from self.finish_message()
                self.message_start = now
                return
            if kind == "message_end":
                self.response_pending = False
                response_id = message.get("responseId")
                if not isinstance(response_id, str) or response_id not in self.response_ids:
                    if isinstance(response_id, str) and response_id:
                        self.response_ids.add(response_id)
                    provider, model = message.get("provider"), message.get("model")
                    if (
                        isinstance(provider, str)
                        and provider.strip()
                        and isinstance(model, str)
                        and model.strip()
                    ):
                        self.reported_model = f"{provider}/{model}"
                    self.responses += 1
                    self.costed_responses += self.cost.record(message)
                    if self.on_cost is not None:
                        self.on_cost(self.cost, False)
                if self.message_start is not None:
                    yield from self.finish_message(
                        now, tuple(_render_event(event, self.mode, self.token)) if self.mode else ()
                    )
                    return
        if not self.track_timing:
            return
        duration = None
        if isinstance(name, str):
            call_id = event.get("toolCallId")
            key = ("id", call_id) if isinstance(call_id, str) else ("name", name)
            if kind == "tool_execution_start":
                if self.message_start is not None and self.first_tool_start is None:
                    self.first_tool_start = now
                self.tool_starts[key].append(now)
            elif kind == "tool_execution_end" and (starts := self.tool_starts.get(key)):
                started = starts.popleft()
                duration = now - started
                if not starts:
                    del self.tool_starts[key]
                self.tool_intervals.append((started, now))
        if self.mode is not None:
            for index, item in enumerate(_render_event(event, self.mode, self.token)):
                yield f"{item} [{duration:.2f}s]" if index == 0 and duration is not None else item


async def _follow(
    path: Path, offset: int, ended: asyncio.Event, prefix: str, attempt: _AttemptLog
) -> None:
    try:
        with path.open("rb") as stream:
            stream.seek(offset)
            discarding = False
            while True:
                start = stream.tell()
                line = stream.readline(_MAX_RECORD + 1)
                if not line:
                    if ended.is_set():
                        for item in attempt.finish_message():
                            print(f"{prefix} {item}", flush=True)
                        return
                    await asyncio.sleep(0.1)
                    continue
                complete = line.endswith(b"\n")
                if discarding or len(line) > _MAX_RECORD:
                    attempt.cost.incomplete = True
                    discarding = not complete
                elif complete or ended.is_set():
                    for item in attempt.render(line):
                        print(f"{prefix} {item}", flush=True)
                else:
                    stream.seek(start)
                    await asyncio.sleep(0.1)
                    continue
                # A large backlog must not delay the launcher or match API.
                await asyncio.sleep(0)
    except OSError:
        attempt.cost.incomplete = True
        if attempt.mode is not None:
            print(f"{prefix} Live log unavailable. Private log: {path}", flush=True)


@asynccontextmanager
async def follow_ai_log(
    path: Path,
    *,
    offset: int,
    mode: LogMode | None,
    prefix: str,
    token: str,
    timing: TurnTiming | None = None,
    on_cost: Callable[[InferenceCost, bool], None] | None = None,
) -> AsyncIterator[_AttemptLog | None]:
    if mode is None and on_cost is None and timing is None:
        yield None
        return
    ended = asyncio.Event()
    attempt = _AttemptLog(mode, token, on_cost, track_timing=mode is not None or timing is not None)
    if on_cost is not None:
        on_cost(attempt.cost, False)
    task = asyncio.create_task(_follow(path, offset, ended, prefix, attempt))
    try:
        yield attempt
    finally:
        ended.set()
        await task
        attempt.cost.incomplete |= attempt.response_pending or not attempt.cost.reported
        if timing is not None:
            attempt.record_timing(timing)
        if on_cost is not None:
            on_cost(attempt.cost, True)
