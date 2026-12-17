"""Read-only tournament views and saved replay handoffs."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from fastapi.testclient import TestClient
from test_replay import saved_run
from test_state_validation import memory as memory  # noqa: PLC0414
from test_state_validation import snapshot
from test_tournament import event, score

from aw2_lab import tournament
from aw2_lab.ai_turn_log import InferenceCost, TurnMetrics
from aw2_lab.api import tournament_view
from aw2_lab.match_contract import PlayerSlot
from aw2_lab.tournament_runtime import runtime_summary

TOKEN = "tournament-test-token" * 2
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def test_comparison_reads_two_reports_and_preserves_missing_data(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    assets = tmp_path / "assets"
    for path in (first, second, assets):
        path.mkdir()
    (assets / "index.html").touch()
    (assets / "tournament.html").touch()
    run = event(thinking="high")
    game = run.games[0]
    score(game, "slot_2")
    game.attempts.append(
        tournament.Attempt(
            directory="private/attempt",
            status="completed",
            duration_seconds=90,
            costs={PlayerSlot.SLOT_2: InferenceCost(Decimal("0.025"), reported=True)},
        )
    )
    tournament.write_report(first, run)
    # A sandboxed run with an unset level keeps the saved setting unset but
    # displays the resolved level its uniform roster launches at instead of
    # "Unavailable".
    other = event(sandbox_pi=True, thinking=None)
    other.config.seed = 9223372036854775807
    other.status = "paused"
    tournament.write_report(second, other)

    app = tournament_view.create_tournament_app(first, TOKEN, assets=assets, comparison=second)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/tournament/snapshot").status_code == 401
        left, right = client.get("/tournament/snapshot", headers=HEADERS).json()["comparison"]
        assert left["name"] == "first" and right["name"] == "second"
        assert left["settings"]["thinking"] == "high"
        assert left["settings"]["thinking_label"] == "high"
        assert right["settings"]["thinking"] is None
        assert right["settings"]["thinking_label"] == tournament.DEFAULT_THINKING
        assert left["settings"]["ai_mcp_profile"] == "compact"
        assert left["runtime"] == 90 and left["cost"]["usd"] == "0.025"
        assert left["games"][0]["winner"] == game.slot_2
        assert right["seed"] == "9223372036854775807"
        assert right["runtime"] is None and not right["cost"]["reported"]
        assert right["games"] == []
        assert "private/attempt" not in json.dumps(left)

        score(other.games[0], "draw")
        tournament.write_report(second, other)
        refreshed = client.get("/tournament/snapshot", headers=HEADERS).json()
        assert refreshed["comparison"][1]["games"][0]["winner"] is None


def test_runtime_counts_failed_and_live_attempts_and_flags_legacy_gaps(tmp_path):
    run = event()
    now = datetime.now(UTC)
    run.heartbeat_at = now - timedelta(seconds=20)
    game = run.games[0]
    game.attempts.extend(
        [
            tournament.Attempt(directory="legacy", status="interrupted"),
            tournament.Attempt(
                directory="failed",
                status="failed",
                duration_seconds=20,
                costs={PlayerSlot.SLOT_1: InferenceCost(Decimal("0.10"), reported=True)},
                turn_metrics={
                    PlayerSlot.SLOT_1: TurnMetrics(
                        turns=2, seconds=12, model=5, responses=3, costed_responses=2
                    )
                },
            ),
            tournament.Attempt(
                directory="running",
                started_at=now - timedelta(seconds=30),
                costs={
                    PlayerSlot.SLOT_2: InferenceCost(
                        Decimal("0.02"), reported=True, incomplete=True
                    )
                },
                turn_metrics={},
            ),
        ]
    )
    summary = runtime_summary(run, now=now)
    legacy, failed, active = summary["attempts"]
    assert legacy["cumulative_seconds"] is None
    assert failed["cumulative_seconds"] == 20
    assert active["cumulative_seconds"] == 30 and active["runtime_partial"]
    assert active["cumulative_cost"] == {"usd": "0.12", "reported": True, "incomplete": True}
    assert summary["attempts_without_timing"] == 1
    costs = {row["status"]: row["cost"] for row in summary["unscored_costs"]}
    assert costs["failed"]["usd"] == "0.10" and not costs["interrupted"]["reported"]
    metrics = next(row for row in summary["models"] if row["model_id"] == game.slot_1)
    assert (
        metrics["turns"],
        metrics["seconds"],
        metrics["costed_responses"],
        metrics["responses"],
    ) == (2, 12, 2, 3)

    run.heartbeat_at = now
    assert runtime_summary(run, now=now)["attempts"][-1]["cumulative_seconds"] == 50
    tournament.write_report(tmp_path, run)
    restored = tournament.read_report(tmp_path)
    assert restored.games[0].attempts[1].turn_metrics == game.attempts[1].turn_metrics


def test_dashboard_refreshes_and_opens_an_attempt_replay(memory, tmp_path, monkeypatch):
    run = event()
    for game in tuple(run.games):
        score(game, "draw")
    run.advance()
    for game in tuple(run.games)[6:]:
        score(game, "draw")
    run.advance()
    game = run.games[0]
    path = tmp_path / "attempt"
    path.mkdir()
    saved_run(memory, path)
    match_id = UUID(json.loads((path / "match.json").read_text())["match_id"])
    game.attempts.append(
        tournament.Attempt(directory="attempt", match_id=match_id, status="completed")
    )
    game.result.match_id = match_id
    game = run.next_game
    game.attempts.append(
        tournament.Attempt(directory="starting", status="running", day=2, active_slot=1)
    )
    tournament.write_report(tmp_path, run)

    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "index.html").write_text('<meta name="aw2-replay" content="1">')
    (assets / "tournament.html").write_text(
        '<script type="module" src="./assets/dashboard.js"></script>'
    )
    monkeypatch.setattr(tournament_view, "load_battle_layout", lambda _rom: snapshot(memory).layout)
    app = tournament_view.create_tournament_app(
        tmp_path, TOKEN, assets=assets, rom=tmp_path / "rom"
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        page = client.get("/client/tournament.html")
        assert "./assets/dashboard.js" in page.text
        assert "script-src 'self'" in page.headers["Content-Security-Policy"]
        assert client.get("/tournament/snapshot").status_code == 401
        assert (
            client.get(
                "/tournament/snapshot", headers={**HEADERS, "Host": "foreign.test"}
            ).status_code
            == 400
        )
        report = client.get("/tournament/snapshot", headers=HEADERS).json()
        assert report["active"]["day"] == 2
        assert report["groups"]["A"][0]["points"] == 3
        assert report["bracket"][0]["decided_by_seed"]
        assert report["games"][0]["replays"] == [1]
        assert report["games"][0]["map_id"] == "sabre_range"
        assert report["initial_elo"] == 1500
        assert report["thinking"] == "medium"
        assert report["thinking_label"] == "medium"
        assert report["ai_mcp_profile"] == "compact"
        assert len(report["runtime"]["attempts"]) == 2
        assert len(report["elo_history"]) == 10
        assert report["elo_history"][0] == {
            "game_id": run.games[0].id,
            "ratings": {run.games[0].slot_1: 1500, run.games[0].slot_2: 1500},
        }
        assert str(tmp_path) not in json.dumps(report)

        run.status = "paused"
        game.attempts[-1].status = "interrupted"
        tournament.write_report(tmp_path, run)
        report = client.get("/tournament/snapshot", headers=HEADERS).json()
        assert report["active"] is None and report["status"] == "paused"
        assert client.post(f"/tournament/games/{game.id}/watch", headers=HEADERS).status_code == 409

        route = f"/tournament/games/{run.games[0].id}/replays/1"
        assert client.post(route).status_code == 401
        response = client.post(route, headers=HEADERS)
        url = response.json()["url"]
        prefix, replay_token = url.split("#replay=")
        assert client.get(prefix).status_code == 200
        assert client.get("/replay/timeline", headers=HEADERS).status_code == 401
        replay_headers = {"Authorization": f"Bearer {replay_token}"}
        assert client.get("/replay/timeline", headers=replay_headers).json()["match_id"] == str(
            match_id
        )
        assert client.get("/replay/positions/2", headers=replay_headers).status_code == 200
        assert client.get("/tournament/snapshot", headers=replay_headers).status_code == 401
