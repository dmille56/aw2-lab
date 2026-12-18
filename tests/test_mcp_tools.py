"""Mounted MCP tools through the real SDK, HTTP facade, queue, and checkpoint store."""

import asyncio
import base64
import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from itertools import count
from struct import pack_into
from uuid import UUID, uuid4

import httpx
import pytest
from test_authorization import token
from test_http_api import application
from test_http_gameplay_checkpoints import setup
from test_match_controller import run_async_test
from test_mcp_authorization import headers, result, rpc
from test_state_validation import memory as memory  # noqa: PLC0414

import aw2_lab.mcp_runtime as adapter_module
import aw2_lab.playable_runtime as runtime_module
from aw2_lab.api_contract import StateResponse
from aw2_lab.authorization import AuthorizationService
from aw2_lab.match_contract import (
    CommandResult,
    CommandStatus,
    Coordinate,
    MatchLifecycle,
    PlayerSlot,
)
from aw2_lab.match_controller import MatchController, MutationOutcome
from aw2_lab.sdk import AsyncAW2Client, TransportError, WaitTimeout
from aw2_lab.state_model import (
    MapState,
    ObservedValue,
    PropertyState,
    TileState,
    ValueStatus,
    Weather,
)
from aw2_lab.turn_brief import PropertyOwnership, build_turn_brief, compact_turn_brief


@asynccontextmanager
async def mounted(app, monkeypatch, *, client_type=None):
    clients = []

    class LocalSDK(AsyncAW2Client):
        def __init__(self, base_url, *, credential):
            super().__init__(
                base_url, credential=credential, transport=httpx.ASGITransport(app=app), retries=0
            )
            clients.append(self)

    sdk_type = client_type(LocalSDK) if client_type else LocalSDK
    monkeypatch.setattr(adapter_module, "AsyncAW2Client", sdk_type)
    sessions = {}
    identifiers = count(1)
    async with (
        app.state.mcp_runtime.run(),
        app.state.mcp_server.session_manager.run(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as http,
    ):

        async def call(name, arguments=None, *, letter="p"):
            if letter not in sessions:
                response = await http.post(
                    "/mcp/",
                    headers=headers(letter),
                    json=rpc(
                        "initialize",
                        {
                            "protocolVersion": "2025-11-25",
                            "capabilities": {},
                            "clientInfo": {"name": "test", "version": "1"},
                        },
                        identifier=next(identifiers),
                    ),
                )
                assert result(response)["result"]
                sessions[letter] = response.headers["mcp-session-id"]
                await http.post(
                    "/mcp/",
                    headers=headers(letter, sessions[letter]),
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                )
            method = "resources/read" if name == "_resource_read" else "tools/call"
            params = arguments or {}
            if method == "tools/call":
                params = {"name": name, "arguments": params}
            response = result(
                await http.post(
                    "/mcp/",
                    headers=headers(letter, sessions[letter]),
                    json=rpc(method, params, identifier=next(identifiers)),
                )
            )
            return response.get("result", response)

        yield call, clients, http
    assert all(client._http.is_closed for client in clients)


def payload(response):
    assert not response.get("isError"), response
    return response["structuredContent"]


@run_async_test
async def test_turn_brief_binds_read_only_choices_to_the_authenticated_slot(
    memory, tmp_path, monkeypatch
):
    app, runtime, _, match_id, _, bridge = await setup(memory, tmp_path, monkeypatch)
    try:
        async with mounted(app, monkeypatch) as (call, _, _http):
            args = {"match_id": str(match_id)}
            brief = payload(await call("get_turn_brief", args))
            assert brief["revision"] == 1
            assert brief["turn_ready"] and brief["player_slot"] == "slot_1"
            assert [unit["unit_id"] for unit in brief["ready_units"]] == ["1"]
            compact_args = {**args, "format": "compact"}
            compact_reply = await call("get_turn_brief", compact_args)
            compact = payload(compact_reply)
            assert compact["format"] == "compact" and compact["revision"] == brief["revision"]
            assert compact["ready_units"][0] == ["1", "Infantry", [0, 0], 10]
            assert compact["property_ownership"]
            assert "reachable_tiles" not in compact
            assert "capture_in_progress" not in compact
            assert len(compact_reply["content"][0]["text"]) < len(json.dumps(brief))
            assert (await call("get_turn_brief", compact_args, letter="o"))["isError"]
            assert payload(await call("get_turn_brief", args, letter="q"))["turn_ready"] is False
            assert (await call("get_turn_brief", args, letter="o"))["isError"]
            assert (await call("get_turn_brief", {"match_id": str(uuid4())}))["isError"]
            assert bridge.frame == 123

            state = StateResponse.model_validate(payload(await call("get_state", args)))
        observation = state.observation
        assert observation is not None
        game_state = observation.game_state
        battle = game_state.battle.value
        assert battle is not None
        own, opposing = battle.units
        player = replace(battle.players[0], funds=1000)
        battle = replace(
            battle,
            players=(player, *battle.players[1:]),
            fog_enabled=ObservedValue(ValueStatus.AVAILABLE, False),
            co_effects_enabled=ObservedValue(ValueStatus.AVAILABLE, False),
            weather=ObservedValue(ValueStatus.AVAILABLE, Weather.CLEAR),
            properties=(
                PropertyState(0, 0, 14, 1),
                PropertyState(1, 0, 6, 0),
                PropertyState(0, 1, 14, 1),
            ),
            units=(replace(own, fuel=1), opposing),
        )

        def with_battle(current):
            known = {item.reference for item in observation.unit_identities}
            extra_identities = tuple(
                replace(
                    observation.unit_identities[0],
                    reference=unit.reference,
                    identity_id=str(unit.reference),
                )
                for unit in current.units
                if unit.reference not in known
            )
            observed = replace(
                observation,
                game_state=replace(game_state, battle=replace(game_state.battle, value=current)),
                unit_identities=(*observation.unit_identities, *extra_identities),
            )
            return state.model_copy(update={"observation": observed})

        planned = build_turn_brief(with_battle(battle), PlayerSlot.SLOT_1, unit_id="1")
        assert len(planned.empty_facilities) == 1
        facility = planned.empty_facilities[0]
        assert (facility.tile.x, facility.tile.y) == (0, 1)
        assert [(unit.unit_type, unit.cost) for unit in facility.affordable_units] == [
            ("Infantry", 1000)
        ]
        assert [unit.unit_id for unit in planned.opposing_targets] == ["2"]
        assert planned.reachable_tiles is not None
        (capture,) = (item for item in planned.reachable_tiles if item.can_capture)
        assert [(step.x, step.y) for step in capture.path] == [(1, 0)]
        compact_plan = compact_turn_brief(planned)
        assert compact_plan.ready_units[0] == ("1", "Infantry", (0, 0), 10)
        assert compact_plan.opposing_targets[0][0] == "2"
        assert compact_plan.reachable_tiles is not None
        assert ((1, 0), ((1, 0),), True) in compact_plan.reachable_tiles
        assert compact_plan.co_power is None
        andy = replace(
            player,
            power_meter=ObservedValue(ValueStatus.AVAILABLE, 30_200),
            power_use_counter=ObservedValue(ValueStatus.AVAILABLE, 0),
        )
        power_battle = replace(
            battle,
            co_effects_enabled=ObservedValue(ValueStatus.AVAILABLE, True),
            players=(andy, *battle.players[1:]),
        )
        power_plan = build_turn_brief(with_battle(power_battle), PlayerSlot.SLOT_1)
        power = compact_turn_brief(power_plan).co_power
        assert power == power_plan.co_power and power is not None
        assert power.normal is not None and power.normal.ready and power.normal.threshold == 27_000
        assert "2 HP" in power.normal.effect
        assert not power.super.ready and power.super.threshold == 54_000

        for active, ready in ((0, True), (2, False)):
            powered_andy = replace(
                andy, active_power=active, power_meter=ObservedValue(ValueStatus.AVAILABLE, 54_000)
            )
            charged_battle = replace(power_battle, players=(powered_andy, *battle.players[1:]))
            brief = build_turn_brief(with_battle(charged_battle), PlayerSlot.SLOT_1)
            assert brief.co_power is not None and brief.co_power.super.ready is ready

        sturm = replace(andy, co_id=10, power_meter=ObservedValue(ValueStatus.AVAILABLE, 90_000))
        sturm_battle = replace(power_battle, players=(sturm, *battle.players[1:]))
        sturm_brief = build_turn_brief(with_battle(sturm_battle), PlayerSlot.SLOT_1)
        assert sturm_brief.co_power is not None and sturm_brief.co_power.normal is None
        assert sturm_brief.co_power.super.ready

        assert ("2", (1, 1), (1, 0), True) in (compact_plan.attack_options or ())
        assert ((0, 0), ("2",)) in (compact_plan.enemy_replies or ())

        artillery_battle = replace(
            battle, units=(battle.units[0], replace(opposing, unit_type=10, ammo=9))
        )
        artillery_plan = compact_turn_brief(
            build_turn_brief(with_battle(artillery_battle), PlayerSlot.SLOT_1, unit_id="1")
        )
        assert artillery_plan.attack_options == (
            ("2", (1, 1), (0, 1), False),
            ("2", (1, 1), (1, 0), False),
        )
        assert artillery_plan.enemy_replies == (((0, 0), ("2",)),)

        own_artillery = replace(
            battle, units=(replace(battle.units[0], unit_type=10, ammo=9), opposing)
        )
        indirect_plan = compact_turn_brief(
            build_turn_brief(with_battle(own_artillery), PlayerSlot.SLOT_1, unit_id="1")
        )
        assert indirect_plan.attack_options == (("2", (1, 1), (0, 0), False),)

        unarmed_artillery = replace(
            own_artillery, units=(replace(own_artillery.units[0], ammo=0), opposing)
        )
        unarmed_plan = build_turn_brief(
            with_battle(unarmed_artillery), PlayerSlot.SLOT_1, unit_id="1"
        )
        assert unarmed_plan.attack_options == ()

        screen = replace(own, reference=999, x=1, y=0)
        screened_battle = replace(battle, units=(battle.units[0], opposing, screen))
        screened_plan = compact_turn_brief(
            build_turn_brief(with_battle(screened_battle), PlayerSlot.SLOT_1, unit_id="1")
        )
        assert ("2", (1, 1), (1, 0), True) not in (screened_plan.attack_options or ())
        fully_screened = replace(
            screened_battle,
            units=(*screened_battle.units, replace(screen, reference=998, x=0, y=1)),
        )
        safe_plan = build_turn_brief(with_battle(fully_screened), PlayerSlot.SLOT_1, unit_id="1")
        assert safe_plan.enemy_replies == ()

        damaged = replace(battle.units[0], internal_health=61)
        apc = replace(screen, unit_type=7, used_this_turn=True)
        support_battle = replace(battle, units=(damaged, opposing, apc))
        support = compact_turn_brief(
            build_turn_brief(with_battle(support_battle), PlayerSlot.SLOT_1, unit_id="1")
        )
        assert support.repair_tiles == ((0, 0), (0, 1))
        assert support.load_options == (("999", ((1, 0),)),)
        assert support.reachable_tiles is not None
        assert all(tile != (1, 0) for tile, _, _ in support.reachable_tiles)

        loaded_apc = replace(apc, used_this_turn=False, fuel=1, cargo_references=(own.reference,))
        loaded_battle = replace(
            support_battle, units=(replace(damaged, embarked=True), opposing, loaded_apc)
        )
        unloading = compact_turn_brief(
            build_turn_brief(with_battle(loaded_battle), PlayerSlot.SLOT_1, unit_id="999")
        )
        assert unloading.unload_options == (
            ("1", (1, 0), ((0, 0),)),
            ("1", (0, 0), ((1, 0), (0, 1))),
        )

        artillery = replace(opposing, reference=998, unit_type=10, ammo=9, x=3, y=1)
        corridor = MapState(
            width=4,
            height=2,
            tiles=tuple(
                TileState(x, y, 0, 1 if y == 0 else 3, 0) for y in range(2) for x in range(4)
            ),
        )
        drop_battle = replace(
            loaded_battle,
            map=corridor,
            units=(
                loaded_battle.units[0],
                replace(opposing, unit_type=5, ammo=9, x=3, y=0),
                replace(loaded_apc, x=0, y=0, fuel=2),
                artillery,
            ),
        )
        drop_plan = build_turn_brief(with_battle(drop_battle), PlayerSlot.SLOT_1, unit_id="999")
        assert drop_plan.unload_threats is not None
        threats = {
            ((t.carrier_tile.x, t.carrier_tile.y), (t.drop_tile.x, t.drop_tile.y)): t.enemy_unit_ids
            for t in drop_plan.unload_threats
        }
        assert threats[(0, 0), (1, 0)] == ("2", "998")
        assert threats[(2, 0), (1, 0)] == ("998",)
        compact_drop = compact_turn_brief(drop_plan)
        assert compact_drop.unload_threats is not None
        assert ((2, 0), (1, 0), ("998",)) in compact_drop.unload_threats

        second_facility = facility.model_copy(update={"tile": Coordinate(x=4, y=5)})
        grouped = compact_turn_brief(
            planned.model_copy(update={"empty_facilities": (facility, second_facility)})
        )
        (group,) = grouped.empty_facilities
        assert group.tiles == ((0, 1), (4, 5))
        assert group.affordable_units == (("Infantry", 1000),)
        for terrain_class in (10, 11, 20):
            facility_battle = replace(
                battle,
                properties=tuple(
                    replace(prop, terrain_class=terrain_class)
                    if (prop.x, prop.y) == (1, 0)
                    else prop
                    for prop in battle.properties
                ),
                units=(replace(battle.units[0], unit_type=2), opposing),
            )
            facility_plan = build_turn_brief(
                with_battle(facility_battle), PlayerSlot.SLOT_1, unit_id="1"
            )
            assert facility_plan.reachable_tiles is not None
            destination = next(
                item
                for item in facility_plan.reachable_tiles
                if (item.tile.x, item.tile.y) == (1, 0)
            )
            assert destination.can_capture is (terrain_class != 20)
        assert all((item.tile.x, item.tile.y) != (1, 1) for item in planned.reachable_tiles)
        assert (
            build_turn_brief(with_battle(battle), PlayerSlot.SLOT_1, unit_id="2").reachable_tiles
            is None
        )

        used = replace(battle, units=(replace(battle.units[0], used_this_turn=True), opposing))
        assert build_turn_brief(with_battle(used), PlayerSlot.SLOT_1).ready_units == ()
        fog = replace(battle, fog_enabled=ObservedValue(ValueStatus.AVAILABLE, True))
        obscured = build_turn_brief(with_battle(fog), PlayerSlot.SLOT_1, unit_id="1")
        assert obscured.opposing_targets == () and obscured.reachable_tiles is None
        compact_fog = compact_turn_brief(obscured).model_dump(mode="json", exclude_none=True)
        assert compact_fog["opposing_targets"] == [] and "reachable_tiles" not in compact_fog
        assert "attack_options" not in compact_fog and "enemy_replies" not in compact_fog
        assert {"repair_tiles", "load_options", "unload_options", "unload_threats"}.isdisjoint(
            compact_fog
        )
        empty_move = compact_turn_brief(
            obscured.model_copy(update={"reachable_tiles": (), "ready_units": ()})
        ).model_dump(mode="json", exclude_none=True)
        assert empty_move["reachable_tiles"] == empty_move["ready_units"] == []
        recovery = compact_turn_brief(
            obscured.model_copy(update={"turn_ready": False, "cursor_recovery_available": True})
        )
        assert recovery.cursor_recovery_available and not recovery.turn_ready

        capturing = replace(
            battle,
            units=(replace(own, unit_type=2, capture_points=10), opposing),
            properties=(PropertyState(0, 0, 6, 0),),
        )

        def capture_entries(current):
            snapshot = with_battle(current)
            brief = build_turn_brief(snapshot, PlayerSlot.SLOT_1)
            return (
                compact_turn_brief(brief, state=snapshot)
                .model_dump(mode="json", exclude_none=True)
                .get("capture_in_progress")
            )

        assert capture_entries(capturing) == [
            {"unit_id": "1", "tile": [0, 0], "points_captured": 10, "finishes_this_turn": True}
        ]
        captured_snapshot = with_battle(capturing)
        captured_brief = build_turn_brief(captured_snapshot, PlayerSlot.SLOT_1)
        assert captured_brief.property_ownership == (
            PropertyOwnership(
                tile=Coordinate(x=0, y=0),
                owner_slot=0,
                terrain_class="City",
                capture_points=10,
            ),
        )
        assert compact_turn_brief(captured_brief).property_ownership == (((0, 0), 0, "City", 10),)
        assert compact_turn_brief(captured_brief, state=captured_snapshot).property_ownership == (
            ((0, 0), 0, "City", 10),
        )
        summary_battle = replace(
            capturing,
            players=(replace(player, funds=12_600), battle.players[1]),
            properties=(
                PropertyState(0, 0, 6, 2),
                PropertyState(1, 0, 6, 2),
                PropertyState(0, 1, 14, 1),
            ),
        )
        summary = build_turn_brief(with_battle(summary_battle), PlayerSlot.SLOT_1)
        assert summary.capture_opportunities is not None
        finish, start = summary.capture_opportunities
        assert (finish.owner_slot, finish.points_captured, finish.finishes_this_turn) == (
            2,
            10,
            True,
        )
        assert finish.path == ()
        assert summary.reinforcement_options is None
        assert (start.owner_slot, start.points_captured, start.finishes_this_turn) == (2, 0, False)
        assert tuple((step.x, step.y) for step in start.path) == ((1, 0),)
        compact_summary = compact_turn_brief(summary)
        assert compact_summary.capture_opportunities == (
            ("1", (0, 0), (), 2, 10, True, finish.enemy_unit_ids),
            ("1", (1, 0), ((1, 0),), 2, 0, False, start.enemy_unit_ids),
        )
        summary_snapshot = with_battle(summary_battle)
        assert compact_turn_brief(
            build_turn_brief(summary_snapshot, PlayerSlot.SLOT_1), state=summary_snapshot
        ).property_ownership == (
            ((0, 0), 2, "City", 10),
            ((1, 0), 2, "City"),
            ((0, 1), 1, "Base"),
        )

        # A property-heavy turn with few tactical options must stay compact.
        property_heavy = replace(
            battle,
            units=(
                replace(own, used_this_turn=True),
                replace(opposing, used_this_turn=True),
            ),
            properties=tuple(
                PropertyState(x, y, 6, (x + y) % 2 + 1) for x in range(12) for y in range(8)
            ),
        )
        heavy_snapshot = with_battle(property_heavy)
        heavy_standard = build_turn_brief(heavy_snapshot, PlayerSlot.SLOT_1)
        heavy_compact = compact_turn_brief(heavy_standard, state=heavy_snapshot)
        assert len(heavy_compact.property_ownership or ()) == 96
        assert heavy_standard.property_ownership is not None
        assert len(heavy_compact.model_dump_json(exclude_none=True)) < len(
            heavy_standard.model_dump_json()
        )
        assert start.enemy_unit_ids == ("2",)
        assert compact_summary.purchase_targets is not None
        assert compact_summary.purchase_targets["Missiles"] == ("air",)
        assert compact_summary.purchase_targets["APC"] == ()
        assert compact_summary.enemy_air_units == compact_summary.enemy_airports == 0
        air_threat = replace(
            summary_battle,
            units=(capturing.units[0], replace(opposing, unit_type=17)),
            properties=(*summary_battle.properties, PropertyState(1, 1, 10, 2)),
        )
        air_brief = build_turn_brief(with_battle(air_threat), PlayerSlot.SLOT_1)
        assert air_brief.enemy_air_units == air_brief.enemy_airports == 1
        blocked_base = replace(battle, properties=(PropertyState(0, 0, 14, 1),))
        deployment = build_turn_brief(with_battle(blocked_base), PlayerSlot.SLOT_1)
        assert deployment.reinforcement_options is not None
        (option,) = deployment.reinforcement_options
        assert option.unit_id == "1" and option.reason == "clear_production"
        assert (option.objective.x, option.objective.y) == (0, 0)
        destination = (option.destination.x, option.destination.y)
        assert destination != (0, 0) and option.path[-1] == option.destination
        assert compact_turn_brief(deployment).reinforcement_options == (
            ("1", destination, (destination,), "clear_production", (0, 0), ("2",)),
        )
        neutral_city = replace(blocked_base, properties=(PropertyState(1, 1, 6, 0),))
        advance = build_turn_brief(with_battle(neutral_city), PlayerSlot.SLOT_1)
        assert advance.reinforcement_options is not None
        assert advance.reinforcement_options[0].reason == "advance_to_property"
        covered = build_turn_brief(
            with_battle(replace(summary_battle, fog_enabled=fog.fog_enabled)), PlayerSlot.SLOT_1
        )
        assert covered.capture_opportunities is None
        assert covered.reinforcement_options is None
        assert covered.enemy_air_units is covered.enemy_airports is None
        assert covered.purchase_targets == summary.purchase_targets

        base_bonus = ObservedValue(ValueStatus.AVAILABLE, 0)
        combat_battle = replace(
            battle,
            players=tuple(
                replace(p, attack_bonus=base_bonus, defense_bonus=base_bonus)
                for p in battle.players
            ),
            map=replace(
                battle.map, tiles=tuple(replace(tile, terrain_class=5) for tile in battle.map.tiles)
            ),
            units=(
                replace(battle.units[0], unit_type=2, ammo=3),
                replace(opposing, unit_type=5, ammo=9, internal_health=93),
            ),
        )
        forecast = build_turn_brief(with_battle(combat_battle), PlayerSlot.SLOT_1, unit_id="1")
        assert ("2", (1, 0), (55, 64), (21, 31)) in (
            compact_turn_brief(forecast).attack_damage or ()
        )

        city = PropertyState(1, 1, 6, 1)
        tank = replace(combat_battle.units[0], unit_type=5, ammo=9)
        capturer = replace(
            combat_battle.units[1],
            unit_type=1,
            capture_points=10,
            internal_health=100,
            used_this_turn=True,
        )
        threatened = replace(
            combat_battle,
            properties=(city,),
            map=replace(
                combat_battle.map,
                tiles=tuple(
                    replace(tile, terrain_class=6) if (tile.x, tile.y) == (1, 1) else tile
                    for tile in combat_battle.map.tiles
                ),
            ),
            units=(tank, capturer),
        )

        def capture_threats(current, *, unit_id=None):
            return build_turn_brief(
                with_battle(current), PlayerSlot.SLOT_1, unit_id=unit_id
            ).enemy_capture_threats

        threat_brief = build_turn_brief(with_battle(threatened), PlayerSlot.SLOT_1)
        assert threat_brief.enemy_capture_threats is not None
        (threat,) = threat_brief.enemy_capture_threats
        assert threat.unit_id == "2" and threat.points_captured == 10
        assert threat.tile == Coordinate(x=1, y=1) and threat.owner_slot == 1
        assert compact_turn_brief(threat_brief).enemy_capture_threats == (
            (
                "2",
                (1, 1),
                1,
                10,
                (
                    ("1", (0, 1), (52, 58), "guaranteed"),
                    ("1", (1, 0), (52, 58), "guaranteed"),
                ),
            ),
        )
        assert capture_threats(threatened, unit_id="1") == (threat,)
        stationary = replace(threatened, units=(replace(tank, x=1, y=0, fuel=0), capturer))
        assert [
            a.firing_tile for t in capture_threats(stationary) for a in t.interrupting_attacks
        ] == [Coordinate(x=1, y=0)]
        possible = replace(capturer, internal_health=95, capture_points=15)
        assert {
            attack.outcome
            for t in capture_threats(replace(threatened, units=(tank, possible)))
            for attack in t.interrupting_attacks
        } == {"possible"}
        spent_tank = replace(threatened, units=(replace(tank, used_this_turn=True), capturer))
        assert capture_threats(spent_tank) == (
            threat.model_copy(update={"interrupting_attacks": ()}),
        )
        assert capture_threats(replace(threatened, fog_enabled=fog.fog_enabled)) is None
        delayed = replace(capturer, internal_health=90)
        assert capture_threats(replace(threatened, units=(tank, delayed))) is None

        infantry = replace(combat_battle.units[0], reference=999, unit_type=1, x=0, y=1, fuel=3)
        shared_shot = replace(combat_battle, units=(*combat_battle.units, infantry))
        general = build_turn_brief(with_battle(shared_shot), PlayerSlot.SLOT_1)
        assert general.attack_comparisons is not None
        comparison = general.attack_comparisons[0]
        assert comparison.favored.unit_id == "1"
        assert comparison.alternative.unit_id == "999"
        assert compact_turn_brief(general).attack_comparisons == (
            ("2", (1, 0), ("1", (55, 64), (21, 31)), ("999", (5, 14), (60, 75))),
        )
        spent = replace(
            shared_shot, units=(*combat_battle.units, replace(infantry, used_this_turn=True))
        )
        assert build_turn_brief(with_battle(spent), PlayerSlot.SLOT_1).attack_comparisons is None
        weak_tank = replace(combat_battle.units[1], internal_health=50)
        lethal = build_turn_brief(
            with_battle(replace(combat_battle, units=(combat_battle.units[0], weak_tank))),
            PlayerSlot.SLOT_1,
            unit_id="1",
        )
        assert ("2", (1, 0), (50, 50), (0, 0)) in (compact_turn_brief(lethal).attack_damage or ())
        damaged = replace(
            capturing, units=(replace(capturing.units[0], internal_health=85), opposing)
        )
        assert capture_entries(damaged)[0]["finishes_this_turn"] is False
        unknown = replace(
            capturing,
            co_effects_enabled=ObservedValue(ValueStatus.UNKNOWN, None, ("Unknown rules",)),
        )
        assert "finishes_this_turn" not in capture_entries(unknown)[0]
        sami = replace(player, co_id=4)
        sami_capture = replace(
            damaged,
            players=(sami, damaged.players[1]),
            co_effects_enabled=ObservedValue(ValueStatus.AVAILABLE, True),
        )
        assert capture_entries(sami_capture)[0]["finishes_this_turn"] is True
        borderline = replace(
            sami_capture,
            units=(replace(sami_capture.units[0], capture_points=6), opposing),
        )
        assert "finishes_this_turn" not in capture_entries(borderline)[0]
        allied = replace(
            capturing,
            players=(player, replace(capturing.players[1], team_id=player.team_id)),
            properties=(PropertyState(0, 0, 6, 2),),
        )
        assert capture_entries(allied) is None
        assert (
            capture_entries(
                replace(
                    capturing, units=(replace(capturing.units[0], used_this_turn=True), opposing)
                )
            )
            is None
        )
    finally:
        await runtime.controller.stop()


@pytest.mark.parametrize(
    "kind,executor,extra",
    [
        ("move_wait", "MoveWaitActionExecutor", {"unit_id": "1", "path": []}),
        (
            "move_attack",
            "MoveAttackActionExecutor",
            {"unit_id": "1", "path": [], "target": {"x": 1, "y": 1}},
        ),
        ("attack", "MoveAttackActionExecutor", {"unit_id": "1", "target": {"x": 1, "y": 1}}),
        ("move_capture", "MoveCaptureActionExecutor", {"unit_id": "1", "path": []}),
        ("join", "JoinActionExecutor", {"unit_id": "1", "path": [{"x": 1, "y": 0}]}),
        ("supply", "SupplyActionExecutor", {"unit_id": "1", "path": []}),
        ("dive", "DiveActionExecutor", {"unit_id": "1", "path": []}),
        ("rise", "RiseActionExecutor", {"unit_id": "1", "path": []}),
        (
            "silo_launch",
            "SiloLaunchActionExecutor",
            {"unit_id": "1", "path": [], "target": {"x": 2, "y": 13}},
        ),
        (
            "unload",
            "UnloadActionExecutor",
            {
                "transport_id": "3",
                "path": [],
                "drops": [{"unit_id": "4", "destination": {"x": 1, "y": 0}}],
            },
        ),
        (
            "purchase",
            "PurchaseActionExecutor",
            {"property": {"x": 1, "y": 1}, "unit_type": "Infantry"},
        ),
        ("end_turn", "EndTurnActionExecutor", {}),
        ("surrender", "SurrenderActionExecutor", {}),
    ],
)
@run_async_test
async def test_gameplay_receipts_retries_conflicts_and_permissions(
    memory, tmp_path, monkeypatch, kind, executor, extra
):
    app, runtime, _, match_id, _, bridge = await setup(memory, tmp_path, monkeypatch)
    executed = []

    class Executor:
        def __init__(self, navigator, tracker, *_runtime_args):
            self.tracker = tracker

        async def execute(self, request, observation):
            executed.append(request.action.model_dump(mode="json"))
            bridge.frame += 1
            return MutationOutcome(
                observation=self.tracker.commit_boundary(await bridge.decoded()),
                lifecycle=MatchLifecycle.PLAYABLE,
            )

    monkeypatch.setattr(runtime_module, executor, Executor)
    try:
        async with mounted(app, monkeypatch) as (call, _clients, http):
            args = {
                "match_id": str(match_id),
                "expected_revision": 1,
                "request_id": str(uuid4()),
                **extra,
            }
            denied = await call(kind, args, letter="o")
            assert denied["structuredContent"]["error"]["code"] == "permission_denied"
            receipt = payload(await call(kind, args))
            await runtime.controller.wait_for_command(
                match_id, UUID(receipt["command_id"]), timeout=2
            )
            assert payload(await call(kind, args))["command_id"] == receipt["command_id"]
            complete = payload(
                await call(
                    "wait_for_command",
                    {"match_id": str(match_id), "command_id": receipt["command_id"]},
                )
            )
            assert not complete["timed_out"] and complete["command"]["status"] == "completed"
            expected = {"contract_version": 1, "kind": kind, **extra}
            if "path" in expected:
                expected["path"] = [{"contract_version": 1, **point} for point in expected["path"]]
            for field in ("target", "property"):
                if field in expected:
                    expected[field] = {"contract_version": 1, **expected[field]}
            if "drops" in expected:
                expected["drops"] = [
                    {
                        "contract_version": 1,
                        **drop,
                        "destination": {"contract_version": 1, **drop["destination"]},
                    }
                    for drop in expected["drops"]
                ]
            assert executed == [expected]
            conflict = await call(kind, {**args, "expected_revision": 2})
            assert conflict["structuredContent"]["error"]["code"] == "request_id_conflict"
            direct = (
                await http.get(
                    f"/v1/matches/{match_id}/commands/{receipt['command_id']}", headers=headers()
                )
            ).json()
            assert direct == payload(
                await call(
                    "get_command", {"match_id": str(match_id), "command_id": receipt["command_id"]}
                )
            )
    finally:
        await runtime.controller.stop()


@run_async_test
async def test_checkpoint_archive_restore_and_revocation(memory, tmp_path, monkeypatch):
    app, runtime, _public, match_id, _operator, bridge = await setup(memory, tmp_path, monkeypatch)
    try:
        async with mounted(app, monkeypatch) as (call, _, http):
            common = {"match_id": str(match_id)}
            receipt = payload(
                await call(
                    "create_checkpoint",
                    {**common, "expected_revision": 1, "request_id": str(uuid4())},
                    letter="q",
                )
            )
            done = await runtime.controller.wait_for_command(
                match_id, UUID(receipt["command_id"]), timeout=2
            )
            checkpoint = {**common, "checkpoint_id": str(done.checkpoint_id)}
            assert payload(await call("list_checkpoints", common))["checkpoints"]
            metadata = payload(await call("inspect_checkpoint", checkpoint))
            assert str(tmp_path) not in str(metadata) and "credential" not in str(metadata)
            assert (await call("export_checkpoint", checkpoint))["isError"]
            archive = payload(await call("export_checkpoint", checkpoint, letter="o"))
            raw = base64.b64decode(archive["archive_base64"], validate=True)
            assert hashlib.sha256(raw).hexdigest() == archive["sha256"]
            assert len(raw) == archive["byte_length"]
            upload = {
                **common,
                "request_id": str(uuid4()),
                "archive_base64": archive["archive_base64"],
            }
            before = (bridge.frame, bridge.loads, runtime.store.current())
            imported = payload(await call("import_checkpoint", upload, letter="o"))
            assert imported == payload(await call("import_checkpoint", upload, letter="o"))
            changed = {**upload, "archive_base64": base64.b64encode(raw + b"changed").decode()}
            assert (await call("import_checkpoint", changed, letter="o"))["structuredContent"][
                "error"
            ]["code"] == "request_id_conflict"
            assert before == (bridge.frame, bridge.loads, runtime.store.current())
            invalid = await call(
                "import_checkpoint",
                {**upload, "request_id": str(uuid4()), "archive_base64": "!!!!"},
                letter="o",
            )
            assert invalid["structuredContent"]["error"]["code"] == "invalid_request"
            corrupt = await call(
                "import_checkpoint",
                {**upload, "request_id": str(uuid4()), "archive_base64": "YmFk"},
                letter="o",
            )
            assert corrupt["structuredContent"]["error"]["code"] == "checkpoint_corrupt"
            restore = {**checkpoint, "expected_revision": 1, "request_id": str(uuid4())}
            assert (await call("restore_checkpoint", restore))["isError"]
            payload(
                await call(
                    "revoke_slot",
                    {**common, "player_slot": "slot_1", "request_id": str(uuid4())},
                    letter="o",
                )
            )
            receipt = payload(await call("restore_checkpoint", restore, letter="o"))
            done = await runtime.controller.wait_for_command(
                match_id, UUID(receipt["command_id"]), timeout=2
            )
            assert done.status is CommandStatus.COMPLETED and done.resulting_revision == 2
            assert (
                await http.get(f"/v1/matches/{match_id}", headers=headers("p"))
            ).status_code == 401
    finally:
        await runtime.controller.stop()


@run_async_test
async def test_lifecycle_schema_validation_and_no_side_effects(tmp_path, monkeypatch):
    auth = AuthorizationService(tmp_path / "auth.json", token("o"))
    controller = MatchController(authorization=auth)
    await controller.start()
    app = application(controller, tmp_path, monkeypatch)
    lost = False

    def losing_client(base):
        class LostResponse(base):
            async def close(self, match_id, *, request_id=None):
                nonlocal lost
                receipt = await super().close(match_id, request_id=request_id)
                if not lost:
                    lost = True
                    raise TransportError(request_id)
                return receipt

        return LostResponse

    try:
        async with mounted(app, monkeypatch, client_type=losing_client) as (call, clients, _http):
            request = {"request_id": str(uuid4())}
            created = payload(await call("create_match", request, letter="o"))
            assert payload(await call("create_match", request, letter="o")) == created
            common = {"match_id": created["match_id"]}
            assert payload(await call("list_matches", letter="o"))["matches"]
            assert payload(await call("inspect_match", common, letter="o")) == created
            before = len(clients)
            for args in (
                {"contract_version": True},
                {"contract_version": 2},
                {"operator": "forged"},
                {"contract_version": 1.0},
            ):
                error = await call("get_capabilities", args, letter="o")
                assert error["structuredContent"]["error"]["code"] == "invalid_request"
            assert (await call("create_match", {**request, "configuration": None}, letter="o"))[
                "isError"
            ]
            assert len(clients) == before
            bad = await call(
                "start_match",
                {**common, "expected_revision": True, "request_id": str(uuid4())},
                letter="o",
            )
            assert bad["structuredContent"]["error"]["code"] == "invalid_request"
            assert "error" in await call("no_such_tool", letter="o")
            closing = {**common, "request_id": str(uuid4())}
            uncertain = await call("close_match", closing, letter="o")
            assert uncertain["structuredContent"]["error"]["code"] == "outcome_unknown"
            assert uncertain["structuredContent"]["request_id"] == closing["request_id"]
            receipt = payload(await call("close_match", closing, letter="o"))
            assert (
                payload(await call("close_match", closing, letter="o"))["command_id"]
                == receipt["command_id"]
            )
            done = await controller.wait_for_command(
                UUID(common["match_id"]), UUID(receipt["command_id"]), timeout=2
            )
            assert done.status is CommandStatus.COMPLETED
            assert payload(await call("inspect_match", common, letter="o"))["lifecycle"] == "closed"
            assert payload(await call("get_readiness", letter="o"))
    finally:
        await controller.stop()


@pytest.mark.parametrize("brief_format", ["standard", "compact"])
@pytest.mark.parametrize("explicit_ids", [True, False])
@run_async_test
async def test_play_action_returns_committed_brief_and_reconciles_timeout(
    memory, tmp_path, monkeypatch, brief_format, explicit_ids
):
    app, runtime, _, match_id, _, bridge = await setup(memory, tmp_path, monkeypatch)
    release = asyncio.Event()
    executions = []

    class Executor:
        def __init__(self, navigator, tracker, *_runtime_args):
            self.tracker = tracker

        async def execute(self, request, observation):
            kind = request.action.kind
            executions.append(kind)
            if kind == "end_turn":
                pack_into("<H", memory[2], 0x33EC, 2)
            else:
                await release.wait()
            bridge.frame += 1
            return MutationOutcome(
                observation=self.tracker.commit_boundary(await bridge.decoded()),
                lifecycle=MatchLifecycle.PLAYABLE,
            )

    monkeypatch.setattr(runtime_module, "MoveWaitActionExecutor", Executor)
    monkeypatch.setattr(runtime_module, "EndTurnActionExecutor", Executor)
    args = {
        "expected_revision": 1,
        "action": {"kind": "move_wait", "unit_id": "1", "path": []},
        "timeout_seconds": 0.2,
    }
    if explicit_ids:
        args.update(match_id=str(match_id), request_id=str(uuid4()))
    if brief_format == "compact":
        args["format"] = brief_format
    try:
        async with mounted(app, monkeypatch) as (call, _, _):
            assert (await call("play_action", args, letter="o"))["isError"]
            denied = await call("play_action", {**args, "match_id": str(uuid4())})
            assert denied["structuredContent"]["error"]["code"] == "permission_denied"
            if not explicit_ids:
                assert payload(await call("get_state"))["summary"]["match_id"] == str(match_id)
                assert payload(await call("get_turn_brief"))["revision"] == 1
                required = await call("get_state", letter="o")
                assert required["structuredContent"]["error"]["code"] == "invalid_request"
            pending = payload(await call("play_action", args))
            assert pending["timed_out"] and pending.get("turn_brief") is None
            command_id = pending["command"]["command_id"]
            release.set()
            if not explicit_ids:
                command = payload(await call("wait_for_command", {"command_id": command_id}))
                assert command["command"]["status"] == "completed"
                assert (
                    payload(await call("get_command", {"command_id": command_id}))
                    == (command["command"])
                )
            completed = payload(await call("play_action", {**args, "timeout_seconds": 2}))
            assert completed["command"]["command_id"] == command_id
            assert completed["command"]["status"] == "completed"
            assert completed["turn_brief"]["turn_ready"]
            assert completed["turn_brief"]["revision"] == 2
            if brief_format == "compact":
                assert set(completed["command"]) == {"command_id", "status", "resulting_revision"}

            stale = payload(await call("play_action", {**args, "request_id": str(uuid4())}))
            assert stale["command"]["error"]["code"] == "stale_revision"
            assert stale.get("turn_brief") is None

            handoff = payload(
                await call(
                    "play_action",
                    {
                        **args,
                        "expected_revision": 2,
                        "request_id": str(uuid4()),
                        "action": {"kind": "end_turn"},
                        "timeout_seconds": 2,
                    },
                )
            )
            assert handoff["command"]["status"] == "completed"
            assert handoff.get("turn_brief") is None
            replay = payload(await call("play_action", args))
            assert replay["command"] == completed["command"]
            assert replay.get("turn_brief") is None
            assert executions == ["move_wait", "end_turn"]
    finally:
        release.set()
        await runtime.controller.stop()


@run_async_test
async def test_compact_play_action_reports_rollback(memory, tmp_path, monkeypatch):
    app, runtime, _, match_id, _, bridge = await setup(memory, tmp_path, monkeypatch)

    class FailingExecutor:
        def __init__(self, *_args):
            pass

        async def execute(self, *_args):
            bridge.frame += 1
            raise RuntimeError("synthetic executor failure")

    monkeypatch.setattr(runtime_module, "MoveWaitActionExecutor", FailingExecutor)
    try:
        async with mounted(app, monkeypatch) as (call, _, _):
            reply = payload(
                await call(
                    "play_action",
                    {
                        "match_id": str(match_id),
                        "expected_revision": 1,
                        "request_id": str(uuid4()),
                        "action": {"kind": "move_wait", "unit_id": "1", "path": []},
                        "format": "compact",
                        "timeout_seconds": 2,
                    },
                )
            )
            assert reply["command"]["status"] == "rolled_back"
            assert reply["command"]["error"]
            assert "turn_brief" not in reply
            brief = payload(
                await call("get_turn_brief", {"match_id": str(match_id), "format": "compact"})
            )
            assert brief["turn_ready"]
            assert brief["revision"] == reply["command"]["resulting_revision"]
    finally:
        await runtime.controller.stop()


@run_async_test
async def test_wait_timeout_terminal_failure_and_capacity(memory, tmp_path, monkeypatch):
    app, runtime, _, match_id, _, _bridge = await setup(memory, tmp_path, monkeypatch)
    command_id, request_id = uuid4(), uuid4()
    terminal = False
    status_reads = 0
    blocked = asyncio.Event()
    entered = asyncio.Event()
    active = 0

    def controlled_client(base):
        class Controlled(base):
            async def wait_for_command(self, match_id, command_id, *, timeout):
                raise WaitTimeout(match_id, command_id)

            async def command_status(self, match_id, command_id):
                nonlocal status_reads
                status_reads += 1
                return CommandResult(
                    match_id=match_id,
                    command_id=command_id,
                    request_id=request_id,
                    accepted_revision=1,
                    status=CommandStatus.RECOVERY_REQUIRED if terminal else CommandStatus.RUNNING,
                )

            async def readiness(self):
                nonlocal active
                active += 1
                if active == 4:
                    entered.set()
                await blocked.wait()
                return await super().readiness()

        return Controlled

    try:
        async with mounted(app, monkeypatch, client_type=controlled_client) as (call, _, _http):
            args = {
                "match_id": str(match_id),
                "command_id": str(command_id),
                "timeout_seconds": 0.1,
            }
            waited = payload(await call("wait_for_command", args))
            assert waited["timed_out"] and waited["command"]["status"] == "running"
            # The initial snapshot should not trigger a status read between entry and timeout.
            assert status_reads == 2
            terminal = True
            waited = payload(await call("wait_for_command", args))
            assert not waited["timed_out"] and waited["command"]["status"] == "recovery_required"
            assert (await call("wait_for_command", {**args, "timeout_seconds": 61}))["isError"]
            payload(await call("get_capabilities", letter="o"))
            tasks = [asyncio.create_task(call("get_readiness", letter="o")) for _ in range(4)]
            try:
                await asyncio.wait_for(entered.wait(), 2)
                over = await call("get_capabilities", letter="o")
                assert over["structuredContent"]["error"]["code"] == "capacity_exceeded"
            finally:
                blocked.set()
                await asyncio.gather(*tasks)
    finally:
        await runtime.controller.stop()


@run_async_test
async def test_mcp_archive_and_path_bounds_before_sdk(memory, tmp_path, monkeypatch):
    from aw2_lab.mcp_tools import MAX_ARCHIVE_BASE64

    app, runtime, _, match_id, _, _bridge = await setup(memory, tmp_path, monkeypatch)
    try:
        async with mounted(app, monkeypatch) as (call, clients, _http):
            too_large = await call(
                "import_checkpoint",
                {
                    "match_id": str(match_id),
                    "request_id": str(uuid4()),
                    "archive_base64": "A" * (MAX_ARCHIVE_BASE64 + 4),
                },
                letter="o",
            )
            assert too_large["structuredContent"]["error"]["code"] == "invalid_request"
            assert not clients
            bad_path = await call(
                "move_wait",
                {
                    "match_id": str(match_id),
                    "request_id": str(uuid4()),
                    "expected_revision": 1,
                    "unit_id": "1",
                    "path": [{"x": 1, "y": 1}] * 4097,
                },
            )
            assert bad_path["structuredContent"]["error"]["code"] == "invalid_request"
            assert not clients
    finally:
        await runtime.controller.stop()


@run_async_test
async def test_queued_start_receipt_and_stale_revision(memory, tmp_path, monkeypatch):
    from test_playable_runtime import setup as runtime_setup

    runtime, _, match_id, _, bridge = await runtime_setup(memory, tmp_path)
    app = application(runtime.controller, tmp_path, monkeypatch)
    runtime._session_changed = lambda service: setattr(
        app.state, "match_checkpoint_service", service
    )
    try:
        async with mounted(app, monkeypatch) as (call, _, _http):
            args = {"match_id": str(match_id), "request_id": str(uuid4()), "expected_revision": 0}
            assert (await call("start_match", args))["structuredContent"]["error"][
                "code"
            ] == "permission_denied"
            receipt = payload(await call("start_match", args, letter="o"))
            assert (
                payload(await call("start_match", args, letter="o"))["command_id"]
                == receipt["command_id"]
            )
            done = await runtime.controller.wait_for_command(
                match_id, UUID(receipt["command_id"]), timeout=2
            )
            assert done.status is CommandStatus.COMPLETED and bridge.boot_calls == 1
            stale = await call("create_checkpoint", {**args, "request_id": str(uuid4())})
            if stale["isError"]:
                assert stale["structuredContent"]["error"]["code"] == "stale_revision"
            else:
                failed = await runtime.controller.wait_for_command(
                    match_id, UUID(stale["structuredContent"]["command_id"]), timeout=2
                )
                assert failed.error.code.value == "stale_revision"
    finally:
        await runtime.controller.stop()


@run_async_test
async def test_python_mcp_host_max_archive_envelopes(memory, tmp_path, monkeypatch):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    from aw2_lab.checkpoint_store import MAX_ARCHIVE_BYTES

    app, runtime, _, match_id, _, _bridge = await setup(memory, tmp_path, monkeypatch)
    raw = b"x" * MAX_ARCHIVE_BYTES

    def export_client(base):
        class Export(base):
            async def export_checkpoint(self, match_id, checkpoint_id):
                return raw

        return Export

    try:
        async with (
            mounted(app, monkeypatch, client_type=export_client),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost",
                headers={"Authorization": "Bearer " + "o" * 43},
            ) as host_http,
            streamable_http_client("http://localhost/mcp/", http_client=host_http) as (
                read,
                write,
                _session_id,
            ),
            ClientSession(read, write) as host,
        ):
            await host.initialize()
            exported = await host.call_tool(
                "export_checkpoint", {"match_id": str(match_id), "checkpoint_id": str(uuid4())}
            )
            assert not exported.isError
            assert (
                base64.b64decode(exported.structuredContent["archive_base64"], validate=True) == raw
            )
            rejected = await host.call_tool(
                "import_checkpoint",
                {
                    "match_id": str(match_id),
                    "request_id": str(uuid4()),
                    "archive_base64": base64.b64encode(raw).decode(),
                },
            )
            assert rejected.isError
            assert rejected.structuredContent["error"]["code"] == "checkpoint_corrupt"
    finally:
        await runtime.controller.stop()


@run_async_test
async def test_authorized_state_command_resources_and_coherent_screenshot(
    memory, tmp_path, monkeypatch
):
    import json

    app, runtime, _, match_id, _, bridge = await setup(memory, tmp_path, monkeypatch)
    command_id = None
    png = b"\x89PNG\r\n\x1a\ncoherent"

    async def screenshot(_observation):
        return png

    runtime.controller.set_screenshot_provider(screenshot)

    class EndTurnExecutor:
        def __init__(self, navigator, tracker, *_runtime_args):
            self.tracker = tracker

        async def execute(self, request, observation):
            bridge.frame += 1
            return MutationOutcome(
                observation=self.tracker.commit_boundary(await bridge.decoded()),
                lifecycle=MatchLifecycle.PLAYABLE,
            )

    monkeypatch.setattr(runtime_module, "EndTurnActionExecutor", EndTurnExecutor)
    try:
        async with mounted(app, monkeypatch) as (call, _, _http):
            state_uri = f"aw2://v1/matches/{match_id}/state"
            state_result = await call("_resource_read", {"uri": state_uri})
            initial = json.loads(state_result["contents"][0]["text"])
            assert initial["settled"] is True
            assert "observation" in initial
            assert payload(await call("get_state", {"match_id": str(match_id)})) == initial
            power_receipt = payload(
                await call(
                    "activate_normal_power",
                    {
                        "match_id": str(match_id),
                        "expected_revision": initial["summary"]["revision"],
                        "request_id": str(uuid4()),
                    },
                )
            )
            await runtime.controller.wait_for_command(
                match_id, UUID(power_receipt["command_id"]), timeout=2
            )
            power_result = payload(
                await call(
                    "wait_for_command",
                    {
                        "match_id": str(match_id),
                        "command_id": power_receipt["command_id"],
                        "timeout_seconds": 2,
                    },
                )
            )
            assert power_result["command"]["status"] == "rejected"
            assert power_result["command"]["error"]["code"] == "unsupported_feature"
            super_receipt = payload(
                await call(
                    "activate_super_power",
                    {
                        "match_id": str(match_id),
                        "expected_revision": initial["summary"]["revision"],
                        "request_id": str(uuid4()),
                    },
                )
            )
            super_result = payload(
                await call(
                    "wait_for_command",
                    {
                        "match_id": str(match_id),
                        "command_id": super_receipt["command_id"],
                        "timeout_seconds": 2,
                    },
                )
            )
            assert super_result["command"]["status"] in {
                "rejected",
                "completed",
                "rolled_back",
                "recovery_required",
            }
            actions_before = bridge.frame
            request_id = str(uuid4())
            receipt = payload(
                await call(
                    "end_turn",
                    {
                        "match_id": str(match_id),
                        "expected_revision": initial["summary"]["revision"],
                        "request_id": request_id,
                    },
                )
            )
            command_id = receipt["command_id"]
            await runtime.controller.wait_for_command(match_id, UUID(command_id), timeout=2)
            command_uri = f"aw2://v1/matches/{match_id}/commands/{command_id}"
            status = json.loads(
                (await call("_resource_read", {"uri": command_uri}))["contents"][0]["text"]
            )
            assert status["status"] == "completed"
            state = payload(await call("get_state", {"match_id": str(match_id)}))
            assert state["summary"]["revision"] == initial["summary"]["revision"] + 1
            assert state["settled"] and bridge.frame == actions_before + 1
            screenshot_result = await call(
                "get_screenshot",
                {"match_id": str(match_id), "revision": state["summary"]["revision"]},
            )
            metadata = screenshot_result["structuredContent"]
            assert metadata == {
                "contract_version": 1,
                "match_id": str(match_id),
                "revision": state["summary"]["revision"],
                "frame": state["observation"]["game_state"]["frame"],
                "mime_type": "image/png",
            }
            assert base64.b64decode(screenshot_result["content"][0]["data"]) == png
            again = json.loads(
                (await call("_resource_read", {"uri": state_uri}))["contents"][0]["text"]
            )
            assert again == state and bridge.frame == actions_before + 1
            assert "error" in await call(
                "_resource_read", {"uri": f"aw2://v1/matches/{uuid4()}/state"}
            )
            unavailable = await call(
                "get_screenshot",
                {"match_id": str(match_id), "revision": state["summary"]["revision"] - 1},
            )
            assert (
                unavailable["isError"]
                and unavailable["structuredContent"]["error"]["code"] == "observation_unavailable"
            )
            assert bridge.frame == actions_before + 1
    finally:
        await runtime.controller.stop()


@run_async_test
async def test_operator_debug_tools_opt_in_bounds_and_restore(memory, tmp_path, monkeypatch):
    app, runtime, public, match_id, operator, bridge = await setup(memory, tmp_path, monkeypatch)
    app.state.playable_runtime = runtime
    try:
        async with mounted(app, monkeypatch) as (call, _, _http):
            current = await public.state(operator, match_id)
            player = await call(
                "debug_read_memory",
                {
                    "match_id": str(match_id),
                    "expected_revision": current.summary.revision,
                    "address": 0x02000000,
                    "length": 8,
                },
                letter="p",
            )
            assert player["structuredContent"]["error"]["code"] == "permission_denied"
            disabled = await call(
                "debug_advance_frames",
                {
                    "match_id": str(match_id),
                    "expected_revision": current.summary.revision,
                    "request_id": str(uuid4()),
                    "frames": 1,
                },
                letter="o",
            )
            assert disabled["structuredContent"]["error"]["code"] == "unsupported_feature"
            public.authorization.debug_enabled = True
            current = await public.state(operator, match_id)
            checkpoint_receipt = payload(
                await call(
                    "create_checkpoint",
                    {
                        "match_id": str(match_id),
                        "expected_revision": current.summary.revision,
                        "request_id": str(uuid4()),
                    },
                    letter="o",
                )
            )
            checkpoint_result = await runtime.controller.wait_for_command(
                match_id, UUID(checkpoint_receipt["command_id"]), timeout=2
            )
            assert checkpoint_result.status is CommandStatus.COMPLETED
            read = payload(
                await call(
                    "debug_read_memory",
                    {
                        "match_id": str(match_id),
                        "expected_revision": current.summary.revision,
                        "address": 0x02000000,
                        "length": 8,
                    },
                    letter="o",
                )
            )
            assert (
                read["match_id"] == str(match_id) and read["revision"] == current.summary.revision
            )
            assert len(base64.b64decode(read["data"], validate=True)) == 8
            for name, fields in (
                ("debug_press_buttons", {"buttons": ["neutral"], "frames": 1}),
                ("debug_advance_frames", {"frames": 1}),
                ("debug_write_memory", {"address": 0x02000000, "data": "AQ=="}),
                ("debug_reset", {}),
            ):
                current = await public.state(operator, match_id)
                receipt = payload(
                    await call(
                        name,
                        {
                            "match_id": str(match_id),
                            "expected_revision": current.summary.revision,
                            "request_id": str(uuid4()),
                            **fields,
                        },
                        letter="o",
                    )
                )
                result = await runtime.controller.wait_for_command(
                    match_id, UUID(receipt["command_id"]), timeout=2
                )
                assert result.status is CommandStatus.RECOVERY_REQUIRED
                unavailable = await public.state(operator, match_id)
                assert unavailable.summary.revision == current.summary.revision + 1
                assert unavailable.observation.identity_status.value == "unavailable"
                checkpoint = runtime.store.current()
                restored = payload(
                    await call(
                        "restore_checkpoint",
                        {
                            "match_id": str(match_id),
                            "checkpoint_id": str(checkpoint.checkpoint_id),
                            "expected_revision": unavailable.summary.revision,
                            "request_id": str(uuid4()),
                        },
                        letter="o",
                    )
                )
                restored_result = await runtime.controller.wait_for_command(
                    match_id, UUID(restored["command_id"]), timeout=2
                )
                assert restored_result.status is CommandStatus.COMPLETED
            bad_frames = await call(
                "debug_advance_frames",
                {
                    "match_id": str(match_id),
                    "expected_revision": 5,
                    "request_id": str(uuid4()),
                    "frames": 601,
                },
                letter="o",
            )
            assert bad_frames["structuredContent"]["error"]["code"] == "invalid_request"
            bad_address = await call(
                "debug_read_memory",
                {
                    "match_id": str(match_id),
                    "expected_revision": (await public.state(operator, match_id)).summary.revision,
                    "address": 0x08000000,
                    "length": 1,
                },
                letter="o",
            )
            assert bad_address["isError"]
            assert bridge.resets >= 2
    finally:
        await runtime.controller.stop()


@run_async_test
async def test_mcp_state_reads_omit_the_local_run_directory(memory, tmp_path, monkeypatch):
    import test_http_api
    import test_http_gameplay_checkpoints

    plain = test_http_gameplay_checkpoints.application

    def with_run_directory(*args, **kwargs):
        return plain(*args, **kwargs, run_directory=str(tmp_path / "run"))

    monkeypatch.setattr(test_http_gameplay_checkpoints, "application", with_run_directory)
    app, runtime, _, match_id, _, _bridge = await setup(memory, tmp_path, monkeypatch)
    try:
        async with mounted(app, monkeypatch) as (call, _, http):
            # The HTTP state surface still names the local run directory.
            response = await http.get(
                f"/v1/matches/{match_id}/state", headers=test_http_api.headers("q")
            )
            assert response.json()["run_directory"] == str(tmp_path / "run")
            state = payload(await call("get_state", {"match_id": str(match_id)}))
            assert state["run_directory"] is None
            resource = await call("_resource_read", {"uri": f"aw2://v1/matches/{match_id}/state"})
            assert json.loads(resource["contents"][0]["text"])["run_directory"] is None
            # Turn waits embed the same state and must redact it identically.
            waited = payload(
                await call(
                    "wait_for_turn",
                    {
                        "match_id": str(match_id),
                        "player_slot": "slot_1",
                        "after_revision": 0,
                        "timeout_seconds": 1,
                    },
                )
            )
            assert waited["state"]["run_directory"] is None
    finally:
        await runtime.controller.stop()
