"""Private local dashboard for a saved or running tournament."""

import argparse
import hmac
import re
import secrets
import webbrowser
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from functools import cache
from pathlib import Path
from typing import Annotated

import httpx
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import FileResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from aw2_lab import play, tournament
from aw2_lab.api.client_web import configure_client
from aw2_lab.api.replay import add_replay_routes
from aw2_lab.checkpoint import CheckpointError
from aw2_lab.map_catalog import MAPS_BY_ID
from aw2_lab.play_resume import RunMetadata
from aw2_lab.replay import SavedReplay, open_replay
from aw2_lab.state_validation import BattleLayout, load_battle_layout
from aw2_lab.tournament_runtime import cost_data, runtime_summary


def active_game(run: tournament.Tournament) -> tournament.Game | None:
    game = run.next_game
    if run.status == "running" and game and game.attempts and game.attempts[-1].status == "running":
        return game
    return None


def comparison_run(name: str, run: tournament.Tournament) -> dict[str, object]:
    attempts = runtime_summary(run)["attempts"]
    latest = attempts[-1] if attempts else None
    maps = run.config.maps or (run.match_configuration.map_id,)
    return {
        "name": name,
        "status": run.status,
        "seed": str(run.config.seed),
        "roster": sorted(run.config.models),
        "maps": [{"id": map_id, "name": MAPS_BY_ID[map_id].name} for map_id in maps],
        "co": run.config.co,
        "rules": run.match_configuration.rules.model_dump(mode="json"),
        "settings": {
            **run.play_settings.model_dump(mode="json"),
            "thinking_label": tournament.thinking_label(run),
        },
        "completed": sum(game.result is not None for game in run.games),
        "total": run.game_count,
        "podium": tournament.podium(run.series_standings()),
        "ratings": [row.model_dump() for row in run.ratings()],
        "runtime": latest["cumulative_seconds"] if latest else None,
        "runtime_partial": latest["runtime_partial"] if latest else False,
        "cost": cost_data(run.inference_costs().total),
        "games": [
            {
                "map_id": game.map or run.match_configuration.map_id,
                "models": (game.slot_1, game.slot_2),
                "status": "completed",
                "winner": game.winner,
            }
            for game in run.games
            if game.result is not None
        ],
    }


def snapshot(directory: Path, run: tournament.Tournament) -> dict[str, object]:
    active = active_game(run)
    games = []
    for game in run.games:
        map_id = game.map or run.match_configuration.map_id
        attempts = []
        for number, attempt in enumerate(game.attempts, 1):
            path = tournament.attempt_path(directory, attempt)
            if (
                attempt.status != "running"
                and path is not None
                and (path / "storage/checkpoints/CURRENT").is_file()
                and (path / "match.json").is_file()
            ):
                attempts.append(number)
        status = "scheduled"
        if game.result:
            status = "completed"
        elif game is active:
            status = "live"
        elif game.attempts:
            status = game.attempts[-1].status
        games.append(
            {
                "id": game.id,
                "pairing": game.pairing,
                "map_id": map_id,
                "map": MAPS_BY_ID[map_id].name,
                "models": (game.slot_1, game.slot_2),
                "status": status,
                "winner": game.winner,
                "final_day": game.result.final_day if game.result else None,
                "watch": game is active and game.attempts[-1].match_id is not None,
                "replays": attempts,
            }
        )

    series = run.series_standings()
    return {
        "status": run.status,
        "stage": run.stage,
        "completed": sum(game.result is not None for game in run.games),
        "total": run.game_count,
        "heartbeat_at": run.heartbeat_at.isoformat() if run.heartbeat_at else None,
        "stale_after": tournament.HEARTBEAT_STALE_AFTER,
        "idle_after": run.play_settings.ai_turn_timeout,
        "active": (
            active.attempts[-1].model_dump(
                mode="json",
                include={"day", "active_slot", "started_at", "ready_at", "last_action_at"},
            )
            if active
            else None
        ),
        "next_game": run.next_game.id if run.next_game else None,
        "groups": {
            group: [{**row.model_dump(), "points": row.points} for row in standings]
            for group, standings in run.group_standings().items()
        },
        "bracket": [pair.model_dump() for pair in series.values()],
        "podium": tournament.podium(series),
        "initial_elo": tournament.INITIAL_ELO,
        "thinking": run.play_settings.thinking,
        "thinking_label": tournament.thinking_label(run),
        "ai_mcp_profile": run.play_settings.ai_mcp_profile,
        "elo_history": [
            {"game_id": game_id, "ratings": ratings} for game_id, ratings in run.elo_history()
        ],
        "runtime": runtime_summary(run),
        "games": games,
    }


def create_tournament_app(
    directory: Path,
    token: str,
    *,
    assets: Path,
    comparison: Path | None = None,
    rom: Path | None = None,
    sprite_pack: Path | None = None,
) -> FastAPI:
    directory = directory.resolve()
    if comparison is not None:
        comparison = comparison.resolve()
        if comparison == directory:
            raise tournament.TournamentError("Choose two different tournament directories.")
    page = assets / "tournament.html"
    if not page.is_file() or not (assets / "index.html").is_file():
        raise play.PlayError(
            "Tournament client build missing; rebuild with `nix build .#client-web "
            "--out-link prototypes/client/dist` or set --client-dist/AW2_CLIENT_DIST."
        )
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])
    replays: dict[str, SavedReplay] = {}

    def authorize(
        response: Response, authorization: Annotated[str | None, Header()] = None
    ) -> None:
        if not secrets.compare_digest((authorization or "").encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "Open the private link printed by aw2-lab tournament view.")
        response.headers["Cache-Control"] = "no-store"

    def read_run(root: Path = directory) -> tournament.Tournament:
        try:
            return tournament.read_report(root)
        except OSError, ValueError, tournament.TournamentError:
            raise HTTPException(503, "The tournament report could not be read.") from None

    @app.get("/client/tournament.html")
    def dashboard() -> FileResponse:
        return FileResponse(
            page,
            media_type="text/html",
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    "default-src 'none'; connect-src 'self'; script-src 'self'; "
                    "style-src 'self'; base-uri 'none'; frame-ancestors 'none'"
                ),
            },
        )

    @app.get("/tournament/snapshot", dependencies=[Depends(authorize)])
    def current_snapshot() -> dict[str, object]:
        if comparison is not None:
            return {
                "comparison": [
                    comparison_run(directory.name, read_run()),
                    comparison_run(comparison.name, read_run(comparison)),
                ]
            }
        return snapshot(directory, read_run())

    @app.post("/tournament/games/{game_id}/watch", dependencies=[Depends(authorize)])
    async def watch_game(game_id: str) -> dict[str, str]:
        game = active_game(read_run())
        if game is None or game.id != game_id:
            raise HTTPException(409, "This game is no longer live.")
        attempt = game.attempts[-1]
        path = tournament.attempt_path(directory, attempt)
        if path is None or attempt.match_id is None:
            raise HTTPException(409, "The live board is still starting.")
        try:
            metadata = RunMetadata.model_validate_json((path / "match.json").read_bytes())
            watch_token = (path / "watch.token").read_text().strip()
            if metadata.match_id != attempt.match_id or not re.fullmatch(
                r"[\w-]{32,128}", watch_token, re.ASCII
            ):
                raise ValueError
            async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
                ticket = await client.post(
                    f"{metadata.base_url}/local-launch/watch/{metadata.match_id}",
                    headers={"Authorization": f"Bearer {watch_token}"},
                )
                ticket.raise_for_status()
                url = ticket.json()["url"]
            prefix = f"{metadata.base_url}/client/#launch="
            if (
                not isinstance(url, str)
                or not url.startswith(prefix)
                or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", url[len(prefix) :])
            ):
                raise ValueError
        except OSError, ValueError, TypeError, KeyError, httpx.HTTPError:
            raise HTTPException(
                409, "The live board is unavailable. It may have just stopped or be starting."
            ) from None
        return {"url": url}

    @cache
    def replay_layout() -> BattleLayout:
        if rom is None:
            raise play.PlayError(
                "Restart the dashboard with --rom or set AW2_ROM_PATH to open replays."
            )
        play.validate_client_assets(assets, replay=True)
        return load_battle_layout(rom.expanduser())

    @app.post("/tournament/games/{game_id}/replays/{number}", dependencies=[Depends(authorize)])
    def open_attempt(game_id: str, number: int) -> dict[str, str]:
        game = next((game for game in read_run().games if game.id == game_id), None)
        if game is None or not 1 <= number <= len(game.attempts):
            raise HTTPException(404, "Attempt not found.")
        attempt = game.attempts[number - 1]
        path = tournament.attempt_path(directory, attempt)
        if path is None or attempt.status == "running":
            raise HTTPException(409, "This attempt does not have a saved replay available.")
        replay_token = hmac.digest(token.encode(), f"{game_id}:{number}".encode(), "sha256").hex()
        if replay_token not in replays:
            try:
                replay = open_replay(path, replay_layout())
            except play.PlayError as error:
                raise HTTPException(422, str(error)) from None
            except OSError, ValueError, CheckpointError:
                raise HTTPException(
                    422, "The replay could not be opened. Check the saved artifacts and ROM."
                ) from None
            if attempt.match_id is not None and replay.timeline.match_id != attempt.match_id:
                raise HTTPException(409, "The saved replay belongs to a different match.")
            replays[replay_token] = replay
        return {"url": f"/client/#replay={replay_token}"}

    def authorize_replay(
        response: Response, authorization: Annotated[str | None, Header()] = None
    ) -> tuple[SavedReplay, str]:
        scheme, _, key = (authorization or "").partition(" ")
        if scheme != "Bearer" or (replay := replays.get(key)) is None:
            raise HTTPException(401, "Open a replay from the tournament dashboard.")
        response.headers["Cache-Control"] = "no-store"
        return replay, key

    add_replay_routes(app, authorize_replay)
    configure_client(app, assets=assets, sprite_pack=sprite_pack)
    return app


def serve(args: argparse.Namespace) -> None:
    directory = args.directory.expanduser().resolve()
    tournament.read_report(directory)
    comparison = args.compare.expanduser().resolve() if args.compare else None
    if comparison is not None:
        tournament.read_report(comparison)
    token = secrets.token_urlsafe(32)
    app = create_tournament_app(
        directory,
        token,
        assets=args.client_dist.expanduser().resolve(),
        comparison=comparison,
        rom=args.rom,
        sprite_pack=args.sprite_pack,
    )
    with play.bind_local(args.port) as sock:
        sock.listen()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/client/tournament.html#tournament={token}"

        @asynccontextmanager
        async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
            print(
                f"Private tournament link: {url}\nPress Ctrl-C to close the dashboard.", flush=True
            )
            if not args.no_browser:
                webbrowser.open_new_tab(url)
            yield

        app.router.lifespan_context = lifespan
        with suppress(KeyboardInterrupt):
            uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False)).run(
                sockets=[sock]
            )
