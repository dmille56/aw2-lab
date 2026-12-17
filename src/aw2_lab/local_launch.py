"""One-use browser handoffs and a narrowly scoped local watch credential."""

from __future__ import annotations

import secrets
import time
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from aw2_lab.ai_turn_log import InferenceCost
from aw2_lab.api.v1 import Caller, Service
from aw2_lab.match_contract import PlayerSlot
from aw2_lab.play_resume import HostSettings


def cost_data(cost: InferenceCost | None) -> dict[str, str | bool]:
    """Serialize one estimated cost with the shared usd/reported/incomplete shape."""
    cost = cost if cost is not None else InferenceCost()
    return {"usd": str(cost.usd), "reported": cost.reported, "incomplete": cost.incomplete}


class LocalLaunch:
    def __init__(
        self,
        app: FastAPI,
        base_url: str,
        operator: str,
        *,
        host_settings: HostSettings | None = None,
    ) -> None:
        self.base_url = base_url
        self.operator = operator
        self.watch_token = secrets.token_urlsafe(32)
        self.match_id: UUID | None = None
        self.host_settings = host_settings
        self.tickets: dict[str, tuple[str, float]] = {}
        self.ai_slot_costs: dict[PlayerSlot, InferenceCost] = {}
        app.add_middleware(WatchAccess, launch=self)
        app.add_api_route("/local-launch/claim", self.claim, methods=["POST"])
        app.add_api_route("/local-launch/watch/{match_id}", self.watch_link, methods=["POST"])
        app.add_api_route(
            "/local-launch/matches/{match_id}/ai-settings", self.ai_settings, methods=["GET"]
        )
        app.add_api_route(
            "/local-launch/matches/{match_id}/ai-costs", self.ai_costs, methods=["GET"]
        )

    def record_ai_cost(self, slot: PlayerSlot, cost: InferenceCost) -> None:
        """Snapshot the play runner's latest per-slot estimate for client display."""
        self.ai_slot_costs[slot] = InferenceCost(
            usd=cost.usd, reported=cost.reported, incomplete=cost.incomplete
        )

    async def ai_settings(self, match_id: UUID, matches: Service, caller: Caller) -> JSONResponse:
        if match_id != self.match_id:
            raise HTTPException(404, "Match is no longer available")
        await matches.inspect(caller, match_id)
        settings = self.host_settings
        seats = settings.seat_thinking if settings else None
        players = (
            [
                # Per-seat levels let a mixed hosted/local run show the level
                # each seat actually launched at; older records keep the
                # run-level value.
                {
                    "slot": slot,
                    "model": model,
                    "thinking": (seats or {}).get(slot, settings.thinking),
                }
                for slot, model in settings.models.items()
            ]
            if settings
            else []
        )
        return JSONResponse({"players": players}, headers={"Cache-Control": "no-store"})

    async def ai_costs(self, match_id: UUID, matches: Service, caller: Caller) -> JSONResponse:
        if match_id != self.match_id:
            raise HTTPException(404, "Match is no longer available")
        await matches.inspect(caller, match_id)
        settings = self.host_settings
        players = (
            [
                {"slot": slot.value, **cost_data(self.ai_slot_costs.get(slot))}
                for slot in settings.models
            ]
            if settings
            else []
        )
        total = InferenceCost()
        for slot in settings.models if settings else ():
            if (cost := self.ai_slot_costs.get(slot)) is not None:
                total.add(cost)
        return JSONResponse(
            {"players": players, "total": cost_data(total)},
            headers={"Cache-Control": "no-store"},
        )

    def browser_url(self, token: str) -> str:
        now = time.monotonic()
        self.tickets = {key: entry for key, entry in self.tickets.items() if entry[1] > now}
        ticket = secrets.token_urlsafe(32)
        self.tickets[ticket] = (token, now + 300)
        # Fragments never enter HTTP access logs or Referer headers. The client
        # clears this one-use capability before exchanging it for credentials.
        return f"{self.base_url}/client/#launch={ticket}"

    async def watch_link(self, match_id: UUID, request: Request) -> JSONResponse:
        expected = f"Bearer {self.watch_token}".encode()
        if not secrets.compare_digest(request.headers.get("authorization", "").encode(), expected):
            raise HTTPException(401, "Read-only match credential required")
        if match_id != self.match_id:
            raise HTTPException(404, "Match is no longer available")
        return JSONResponse(
            {"url": self.browser_url(self.watch_token)}, headers={"Cache-Control": "no-store"}
        )

    async def claim(self, request: Request) -> JSONResponse:
        if request.headers.get("origin", self.base_url) != self.base_url:
            raise HTTPException(403, "Launch handoff requires the same origin")
        if len(await request.body()) > 4096:
            raise HTTPException(400, "Invalid launch handoff")
        try:
            body = await request.json()
            ticket = body.get("ticket") if isinstance(body, dict) else None
            if not isinstance(ticket, str):
                raise TypeError
        except ValueError, TypeError:
            raise HTTPException(400, "Invalid launch handoff") from None
        entry = self.tickets.pop(ticket, None)
        if entry is None or entry[1] < time.monotonic() or self.match_id is None:
            raise HTTPException(410, "Launch link expired or already used")
        return JSONResponse(
            {"match_id": str(self.match_id), "token": entry[0]},
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )


class WatchAccess:
    """Translate only explicit read operations for one match; reject all mutations."""

    def __init__(self, app: ASGIApp, launch: LocalLaunch) -> None:
        self.app = app
        self.launch = launch

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = list(scope["headers"])
            expected = f"Bearer {self.launch.watch_token}".encode()
            if any(
                k == b"authorization" and secrets.compare_digest(v, expected) for k, v in headers
            ):
                if scope["method"] == "POST" and scope["path"] == (
                    f"/local-launch/watch/{self.launch.match_id}"
                ):
                    await self.app(scope, receive, send)
                    return
                prefix = f"/v1/matches/{self.launch.match_id}"
                allowed = {
                    "/v1/capabilities",
                    f"/local-launch/matches/{self.launch.match_id}/ai-settings",
                    f"/local-launch/matches/{self.launch.match_id}/ai-costs",
                    *(
                        prefix + p
                        for p in (
                            "/identity",
                            "/state",
                            "/observation",
                            "/screenshot",
                            "/events",
                        )
                    ),
                }
                if (
                    scope["method"] != "GET"
                    or scope["path"] not in allowed
                    or self.launch.match_id is None
                ):
                    await JSONResponse({"detail": "Watch access is read only"}, status_code=403)(
                        scope, receive, send
                    )
                    return
                scope = dict(scope)
                scope["headers"] = [(k, v) for k, v in headers if k != b"authorization"] + [
                    (b"authorization", f"Bearer {self.launch.operator}".encode()),
                ]
            settings = self.launch.host_settings
            if (
                settings
                and settings.models
                and self.launch.match_id
                and scope["method"] == "GET"
                and scope["path"] == f"/v1/matches/{self.launch.match_id}/identity"
            ):

                async def advertise_settings(message: Message) -> None:
                    if message["type"] == "http.response.start" and message["status"] == 200:
                        message = {
                            **message,
                            "headers": [*message.get("headers", []), (b"x-aw2-ai-settings", b"1")],
                        }
                    await send(message)

                await self.app(scope, receive, advertise_settings)
                return
        await self.app(scope, receive, send)
