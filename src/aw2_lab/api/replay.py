"""Loopback-only browser delivery for a single saved match."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from secrets import compare_digest
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware

from aw2_lab.api.client_web import configure_client
from aw2_lab.api_contract import StateResponse
from aw2_lab.checkpoint import CheckpointError
from aw2_lab.replay import ReplayTimeline, SavedReplay
from aw2_lab.replay_thinking import ReplayThinking, redact_log_text


def create_replay_app(
    replay: SavedReplay,
    token: str,
    *,
    assets: Path,
    sprite_pack: Path | None = None,
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]] | None = None,
) -> FastAPI:
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])

    def authorize(
        response: Response, authorization: Annotated[str | None, Header()] = None
    ) -> tuple[SavedReplay, str]:
        if not compare_digest((authorization or "").encode(), f"Bearer {token}".encode()):
            raise HTTPException(status_code=401, detail="Use the private link from aw2-lab replay.")
        response.headers["Cache-Control"] = "no-store"
        return replay, token

    add_replay_routes(app, authorize)
    configure_client(app, assets=assets, sprite_pack=sprite_pack)
    return app


def add_replay_routes(app: FastAPI, authorize: Callable[..., tuple[SavedReplay, str]]) -> None:
    @app.get("/replay/timeline")
    def timeline(session: Annotated[tuple[SavedReplay, str], Depends(authorize)]) -> ReplayTimeline:
        replay, token = session
        usage = replay.timeline.ai_usage
        if usage is None:
            return replay.timeline
        players = tuple(
            player.model_copy(
                update={
                    "models": tuple(redact_log_text(model, (token,)) for model in player.models)
                }
            )
            for player in usage.players
        )
        return replay.timeline.model_copy(
            update={"ai_usage": usage.model_copy(update={"players": players})}
        )

    @app.get("/replay/turns/{revision}/thinking")
    def thinking(
        revision: int, session: Annotated[tuple[SavedReplay, str], Depends(authorize)]
    ) -> ReplayThinking:
        replay, token = session
        if replay.thinking_logs is None or revision not in replay.thinking_logs.paths:
            raise HTTPException(status_code=404, detail="No AI log was matched to this turn.")
        return replay.thinking_logs.read(revision, replay_token=token)

    @app.get("/replay/actions/{command_id}/thinking")
    def action_thinking(
        command_id: UUID, session: Annotated[tuple[SavedReplay, str], Depends(authorize)]
    ) -> ReplayThinking:
        replay, token = session
        source = replay.action_thinking.get(command_id)
        if replay.thinking_logs is None or source is None:
            raise HTTPException(status_code=404, detail="No AI log was matched to this action.")
        return replay.thinking_logs.read(
            source.turn_revision, replay_token=token, action=(command_id, source.action_kind)
        )

    @app.get("/replay/positions/{revision}")
    def position(
        revision: int, session: Annotated[tuple[SavedReplay, str], Depends(authorize)]
    ) -> StateResponse:
        replay, _ = session
        if revision not in replay.checkpoints:
            raise HTTPException(status_code=404, detail="That board revision was not recorded.")
        try:
            return replay.state(revision)
        except (CheckpointError, ValueError) as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
