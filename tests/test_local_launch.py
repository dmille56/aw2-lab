"""Browser handoffs grant one slot once; watch credentials cannot mutate games."""

import time
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request

from aw2_lab.ai_turn_log import InferenceCost
from aw2_lab.api import v1
from aw2_lab.local_launch import LocalLaunch
from aw2_lab.match_contract import PlayerSlot
from aw2_lab.play_resume import HostSettings


@pytest.mark.anyio
async def test_ticket_is_same_origin_one_use_and_not_cached():
    app = FastAPI()
    launch = LocalLaunch(app, "http://test", "operator" * 8)
    launch.match_id = uuid4()
    token = "player-token" * 4
    url = launch.browser_url(token)
    assert token not in url and "?" not in url
    ticket = url.split("#launch=")[1]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        blocked = await client.post(
            "/local-launch/claim", json={"ticket": ticket}, headers={"Origin": "http://evil"}
        )
        assert blocked.status_code == 403
        response = await client.post(
            "/local-launch/claim", json={"ticket": ticket}, headers={"Origin": "http://test"}
        )
        assert response.json() == {"match_id": str(launch.match_id), "token": token}
        assert response.headers["cache-control"] == "no-store"
        assert (
            await client.post("/local-launch/claim", json={"ticket": ticket})
        ).status_code == 410
        expired = launch.browser_url(token).split("#launch=")[1]
        launch.tickets[expired] = (token, time.monotonic() - 1)
        assert (
            await client.post("/local-launch/claim", json={"ticket": expired})
        ).status_code == 410
        for body in ({}, [], {"ticket": []}):
            assert (await client.post("/local-launch/claim", json=body)).status_code == 400


@pytest.mark.anyio
async def test_watch_access_is_confined_to_read_operations_of_one_match():
    app = FastAPI()
    seen = []

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    async def endpoint(request: Request):
        seen.append(request.headers.get("authorization"))
        return {"ok": True}

    launch = LocalLaunch(app, "http://test", "o" * 40)
    launch.match_id = uuid4()
    headers = {"Authorization": f"Bearer {launch.watch_token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test", headers=headers
    ) as client:
        for path in (
            "/v1/capabilities",
            *(
                f"/v1/matches/{launch.match_id}/{suffix}"
                for suffix in ("state", "events", "identity", "screenshot", "observation")
            ),
        ):
            assert (await client.get(path)).status_code == 200
            assert seen[-1] == "Bearer " + "o" * 40
        count = len(seen)
        for method, path in (
            ("POST", f"/v1/matches/{launch.match_id}/commands"),
            ("GET", "/v1/readiness"),
            ("GET", f"/v1/matches/{uuid4()}/state"),
            ("GET", "/v1/matches"),
            ("POST", "/mcp/"),
        ):
            assert (await client.request(method, path)).status_code == 403
        assert len(seen) == count
        await client.get("/health", headers={"Authorization": "Bearer unrelated"})
        assert seen[-1] == "Bearer unrelated"


class InspectOnlyMatches:
    """Stand in for the match service; cost reads only need the access check."""

    def __init__(self) -> None:
        self.inspected: list = []

    async def inspect(self, caller, match_id):
        self.inspected.append((caller, match_id))


@pytest.fixture
def cost_app():
    app = FastAPI()
    launch = LocalLaunch(
        app,
        "http://test",
        "o" * 40,
        host_settings=HostSettings(
            human_slot=1,
            models={PlayerSlot.SLOT_2: "test/model", PlayerSlot.SLOT_3: "test/model"},
            ai_mcp_profile="standard",
            ai_turn_timeout=60,
            ai_turn_attempts=3,
        ),
    )
    launch.match_id = uuid4()
    matches = InspectOnlyMatches()
    app.state.authorized_matches = matches
    app.dependency_overrides[v1.service] = lambda: matches
    app.dependency_overrides[v1.authenticated] = lambda: object()
    return app, launch


@pytest.mark.anyio
async def test_ai_costs_report_unavailable_totals_until_play_records_estimates(cost_app):
    app, launch = cost_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get(f"/local-launch/matches/{launch.match_id}/ai-costs")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        body = response.json()
        assert [player["slot"] for player in body["players"]] == ["slot_2", "slot_3"]
        # Partial or unavailable estimates must stay distinguishable from zero-cost turns.
        assert body["players"][0]["reported"] is False
        assert body["total"] == {"usd": "0", "reported": False, "incomplete": False}
        assert (await client.get(f"/local-launch/matches/{uuid4()}/ai-costs")).status_code == 404

        launch.record_ai_cost(
            PlayerSlot.SLOT_2, InferenceCost(Decimal("0.02"), reported=True, incomplete=True)
        )
        launch.record_ai_cost(PlayerSlot.SLOT_3, InferenceCost(Decimal("0.01"), True))
        body = (await client.get(f"/local-launch/matches/{launch.match_id}/ai-costs")).json()
        slot_2, slot_3 = body["players"]
        assert slot_2 == {
            "slot": "slot_2",
            "usd": "0.02",
            "reported": True,
            "incomplete": True,
        }
        assert slot_3["usd"] == "0.01" and slot_3["incomplete"] is False
        assert body["total"] == {"usd": "0.03", "reported": True, "incomplete": True}

        # Recording must snapshot, not alias, the play runner's mutating cost objects.
        running = InferenceCost(Decimal("0.05"), True)
        launch.record_ai_cost(PlayerSlot.SLOT_2, running)
        running.add(InferenceCost(Decimal("0.05"), True))
        body = (await client.get(f"/local-launch/matches/{launch.match_id}/ai-costs")).json()
        assert body["players"][0]["usd"] == "0.05"
        assert body["total"]["usd"] == "0.06"


@pytest.mark.anyio
async def test_ai_costs_without_ai_seats_report_no_players(cost_app):
    app, launch = cost_app
    launch.host_settings = None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        body = (await client.get(f"/local-launch/matches/{launch.match_id}/ai-costs")).json()
        assert body["players"] == []
        assert body["total"]["reported"] is False


@pytest.mark.anyio
async def test_watch_credential_reads_ai_costs_but_cannot_record_them(cost_app):
    app, launch = cost_app
    headers = {"Authorization": f"Bearer {launch.watch_token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test", headers=headers
    ) as client:
        assert (
            await client.get(f"/local-launch/matches/{launch.match_id}/ai-costs")
        ).status_code == 200
        assert (
            await client.post(f"/local-launch/matches/{launch.match_id}/ai-costs")
        ).status_code == 403
        assert (await client.get(f"/local-launch/matches/{uuid4()}/ai-costs")).status_code == 403
