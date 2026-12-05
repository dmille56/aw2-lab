"""Find provider-exposed thinking in the private Pi logs of a saved match."""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from aw2_lab.match_contract import ContractModel, PlayerSlot

TURN_BRIEF_MARKER = "\nCurrent turn brief: "
_LOG_NAME = re.compile(r"turn-[1-9][0-9]*\.jsonl")
_INDEX_BYTES = 256 * 1024
_LOG_BYTES = 16 * 1024 * 1024
_TEXT_LIMIT = 64 * 1024


class ReplayThinking(ContractModel):
    blocks: tuple[str, ...] = ()
    truncated: bool = False
    unavailable: bool = False


def _read_prefix(path: Path, limit: int) -> tuple[bytes, bool]:
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        raise OSError("Replay log is not a regular file.")
    with path.open("rb") as source:
        data = source.read(limit + 1)
    truncated = len(data) > limit
    if truncated:
        data = data[:limit].rpartition(b"\n")[0]
    return data, truncated


def _json_object(data: bytes | str) -> dict[str, Any]:
    try:
        value = json.loads(data)
    except ValueError, RecursionError:
        return {}
    return value if isinstance(value, dict) else {}


def _events(data: bytes) -> Iterator[dict[str, Any]]:
    for line in data.split(b"\n"):
        event = _json_object(line)
        if event:
            yield event


def _message_blocks(event: dict[str, Any], role: str) -> Iterator[dict[str, Any]]:
    if event.get("type") != "message_end":
        return
    message = event.get("message")
    if not isinstance(message, dict) or message.get("role") != role:
        return
    content = message.get("content")
    if isinstance(content, list):
        yield from (block for block in content if isinstance(block, dict))


def _start_revision(events: Iterator[dict[str, Any]], match_id: UUID, slot: str) -> int | None:
    """Consume the first saved brief, leaving retry prompts in the same turn."""
    for event in events:
        if event.get("type") == "session" and event.get("id") != str(match_id):
            return None
        for block in _message_blocks(event, "user"):
            text = block.get("text")
            if block.get("type") != "text" or not isinstance(text, str):
                continue
            _, marker, brief = text.partition(TURN_BRIEF_MARKER)
            if marker:
                decoded = _json_object(brief)
                revision = decoded.get("revision")
                if decoded.get("player_slot") == slot and type(revision) is int and revision >= 0:
                    return revision
                return None
    return None


def _run_credentials(root: Path) -> tuple[str, ...]:
    credentials = set()
    for name in ("operator", "watch.token", *(f"{slot.value}.token" for slot in PlayerSlot)):
        try:
            data, truncated = _read_prefix(root / name, 512)
            if not truncated:
                credentials.add(data.decode().strip())
        except OSError, UnicodeError:
            continue
    try:
        data, truncated = _read_prefix(root / "views.json", 16 * 1024)
        if not truncated:
            for url in _json_object(data).values():
                if isinstance(url, str):
                    credentials.update(parse_qs(urlsplit(url).fragment).get("launch", ()))
    except OSError, ValueError:
        pass
    return tuple(sorted(credentials - {""}, key=len, reverse=True))


def _thinking_text(blocks: list[dict[str, Any]]) -> Iterator[str]:
    for block in blocks:
        text = block.get("thinking")
        if block.get("type") == "thinking" and isinstance(text, str) and text.strip():
            yield text


def _result_command_id(event: dict[str, Any]) -> object:
    body = event.get("result")
    # Pi may wrap the MCP result in its own structured content.
    for _ in range(2):
        if isinstance(body, dict) and isinstance(body.get("structuredContent"), dict):
            body = body["structuredContent"]
    if not isinstance(body, dict):
        return None
    if isinstance(command := body.get("command"), dict):
        return command.get("command_id")
    return body.get("command_id")


def _action_thinking(
    events: Iterator[dict[str, Any]], command_id: UUID, action_kind: str
) -> Iterator[str]:
    pending: dict[str, tuple[str, tuple[str, ...]]] = {}
    for event in events:
        if event.get("type") == "session":
            pending.clear()  # A restarted host can reuse tool-call IDs.
        blocks = list(_message_blocks(event, "assistant"))
        for block in blocks:
            tool = block.get("name")
            call_id = block.get("id")
            if (
                block.get("type") == "toolCall"
                and isinstance(call_id, str)
                and isinstance(tool, str)
                and tool.removeprefix("mcp__aw2__") in {"play_action", action_kind}
            ):
                pending[call_id] = (tool, tuple(_thinking_text(blocks)))
        call_id = event.get("toolCallId")
        if event.get("type") != "tool_execution_end" or not isinstance(call_id, str):
            continue
        response = pending.pop(call_id, None)
        if (
            response is not None
            and response[0] == event.get("toolName")
            and _result_command_id(event) == str(command_id)
        ):
            yield from response[1]
            return


@dataclass(frozen=True, slots=True)
class ReplayActionSource:
    turn_revision: int
    action_kind: str


@dataclass(frozen=True, slots=True)
class ReplayThinkingLogs:
    root: Path
    match_id: UUID
    paths: dict[int, Path]

    def read(
        self,
        revision: int,
        *,
        replay_token: str,
        action: tuple[UUID, str] | None = None,
    ) -> ReplayThinking:
        path = self.paths[revision]
        try:
            data, truncated = _read_prefix(path, _LOG_BYTES)
        except OSError:
            return ReplayThinking(unavailable=True)
        events = _events(data)
        if _start_revision(events, self.match_id, path.parent.name) != revision:
            return ReplayThinking(unavailable=True)
        credentials = (*_run_credentials(self.root), replay_token)
        thinking = (
            _action_thinking(events, *action)
            if action is not None
            else (
                text
                for event in events
                for text in _thinking_text(list(_message_blocks(event, "assistant")))
            )
        )
        blocks = []
        remaining = _TEXT_LIMIT
        for text in thinking:
            for credential in credentials:
                if credential:
                    text = text.replace(credential, "[redacted]")
            if remaining:
                blocks.append(text[:remaining])
            if len(text) > remaining:
                return ReplayThinking(blocks=tuple(blocks), truncated=True)
            remaining -= len(text)
        return ReplayThinking(blocks=tuple(blocks), truncated=truncated)


def index_thinking_logs(
    root: Path, match_id: UUID, turn_slots: dict[int, str]
) -> ReplayThinkingLogs:
    paths: dict[int, Path] = {}
    ambiguous: set[int] = set()
    for slot in set(turn_slots.values()):
        for path in (root / slot).glob("turn-*.jsonl"):
            if not _LOG_NAME.fullmatch(path.name):
                continue
            try:
                header, _ = _read_prefix(path, _INDEX_BYTES)
            except OSError:
                continue
            revision = _start_revision(_events(header), match_id, slot)
            if revision is None or turn_slots.get(revision) != slot or revision in ambiguous:
                continue
            if revision in paths:
                ambiguous.add(revision)
                del paths[revision]
            else:
                paths[revision] = path
    return ReplayThinkingLogs(root, match_id, paths)
