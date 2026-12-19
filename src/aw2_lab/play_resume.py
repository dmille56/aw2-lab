"""Local metadata and ownership for resuming a saved play run."""

from __future__ import annotations

import fcntl
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from aw2_lab.api_contract import PlayerPrincipal
from aw2_lab.authorization import AuthorizationError, AuthorizationService, load_operator_secret
from aw2_lab.checkpoint_store import CheckpointStore
from aw2_lab.match_contract import CheckpointManifest, MatchLifecycle, PlayerSlot

PlayMode = Literal["pvp", "ai-vs-player", "ai-vs-ai"]
Thinking = Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"]
DEFAULT_THINKING: Thinking = "medium"


class ResumeError(ValueError):
    """An existing run cannot safely be resumed."""


class HostSettings(BaseModel):
    human_slot: int = Field(ge=1, le=4)
    models: dict[PlayerSlot, str]
    thinking: Thinking | None = None
    # The effective thinking level each seat launched at. A mixed hosted/local
    # run can differ per seat: local seats record off while hosted seats keep
    # the requested level or the launcher default.
    seat_thinking: dict[PlayerSlot, Thinking] | None = None
    ai_mcp_profile: Literal["standard", "compact"]
    sandbox_pi: bool = False
    ai_turn_timeout: float = Field(gt=0, lt=86400)
    ai_turn_attempts: int = Field(ge=1)


class RunMetadata(BaseModel):
    match_id: UUID
    base_url: str
    mode: PlayMode
    bridge_port: int
    bridge_instance: str
    previous_ports: tuple[int, ...] = ()
    host_settings: HostSettings | None = None

    @model_validator(mode="after")
    def validate_local_url(self) -> RunMetadata:
        if not 0 < self.api_port <= 65535 or self.base_url != f"http://127.0.0.1:{self.api_port}":
            raise ValueError("Invalid local run URL")
        return self

    @property
    def api_port(self) -> int:
        return urlsplit(self.base_url).port or 0


@dataclass(frozen=True, slots=True)
class SavedPlayRun:
    metadata: RunMetadata
    manifest: CheckpointManifest
    operator: str
    credentials: dict[PlayerSlot, str]
    last_log_number: int

    @property
    def ports(self) -> tuple[int, ...]:
        return (*self.metadata.previous_ports, self.metadata.api_port)


@contextmanager
def lock_play_run(root: Path) -> Iterator[None]:
    fd = os.open(root / ".play.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ResumeError("Another launcher is already using this play run.") from None
        yield


def replace_private_file(path: Path, text: str) -> None:
    """Publish a complete private file before handing a live run to its players."""
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w") as output:
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def load_play_run(root: Path) -> SavedPlayRun:
    try:
        metadata = RunMetadata.model_validate_json((root / "match.json").read_bytes())
    except OSError, ValueError:
        raise ResumeError("Select an existing play run with valid match.json metadata.") from None

    store = CheckpointStore(root / "storage" / "checkpoints")
    pointer = store.current()
    if pointer is None or pointer.match_id != metadata.match_id:
        raise ResumeError("The run has no committed checkpoint for its recorded match.")
    manifest, _ = store.load(pointer.checkpoint_id)
    if manifest.match.lifecycle is MatchLifecycle.FINISHED:
        raise ResumeError("The match is finished. Open it with aw2-lab replay.")
    if manifest.match.lifecycle is not MatchLifecycle.PLAYABLE:
        raise ResumeError("The committed checkpoint is not a playable match.")

    operator = load_operator_secret(root / "operator")
    authorization = AuthorizationService(root / "storage" / "authorization.json", operator)
    recorded = next(
        (summary for summary in authorization.summaries() if summary.match_id == metadata.match_id),
        None,
    )
    if recorded is None or recorded.lifecycle is MatchLifecycle.CLOSED:
        raise ResumeError("The recorded match is closed or missing from the authorization ledger.")
    credentials = {}
    last_number = 0
    # Native computer seats never join, so they have no private credential file.
    for slot in manifest.match.configuration.player_slots:
        if slot in manifest.match.configuration.computer_slots:
            continue
        try:
            token = load_operator_secret(root / f"{slot.value}.token")
            principal = authorization.authenticate(token)
        except AuthorizationError:
            raise ResumeError(f"Cannot recover the original credential for {slot.value}.") from None
        if (
            not isinstance(principal, PlayerPrincipal)
            or principal.match_id != metadata.match_id
            or principal.player_slot != slot
        ):
            raise ResumeError(
                f"The saved credential does not belong to {slot.value} in this match."
            )
        credentials[slot] = token.get_secret_value()
        for path in (root / slot.value).glob("turn-*.jsonl"):
            suffix = path.stem.removeprefix("turn-")
            if suffix.isascii() and suffix.isdecimal() and len(suffix) <= 12:
                last_number = max(last_number, int(suffix))

    return SavedPlayRun(metadata, manifest, operator.get_secret_value(), credentials, last_number)
