"""Isolate the content and representation of the model's initial turn brief."""

import asyncio
import json
import os
from functools import partial
from statistics import median
from types import SimpleNamespace

import pytest
from test_ai_mcp_benchmark import (
    CAPTURE_TILE,
    benchmark_match,
    board_scores,
    capture_score,
    prepare_midgame,
    record_result,
    replay_turn,
)

from aw2_lab.capture_rules import CAPTURABLE_TERRAINS
from aw2_lab.match_contract import Coordinate, MatchLifecycle, PlayerSlot
from aw2_lab.turn_brief import (
    AffordableUnit,
    BriefUnit,
    EmptyFacility,
    ReachableTile,
    TurnBrief,
    compact_turn_brief,
)

FORMATS = ("rows", "json", "text")


def capture_facts(state, brief):
    """Describe the in-place capture using the verified Andy fixture's HP rule."""
    if not brief.turn_ready:
        return []
    battle = state.observation.game_state.battle.value
    own_slot = int(brief.player_slot.value[-1])
    property_tiles = {
        (prop.x, prop.y)
        for prop in battle.properties
        if prop.terrain_class in CAPTURABLE_TERRAINS and prop.owner_slot != own_slot
    }
    progress = {
        (unit.x, unit.y): unit.capture_points
        for unit in battle.units
        if unit.army_slot == own_slot and not unit.embarked and 0 < unit.capture_points < 20
    }
    facts = []
    for unit in brief.ready_units:
        tile = (unit.tile.x, unit.tile.y)
        if unit.unit_type == "Infantry" and tile in property_tiles and tile in progress:
            points = progress[tile]
            facts.append(
                {
                    "unit_id": unit.unit_id,
                    "tile": list(tile),
                    "points_captured": points,
                    "finishes_this_turn": points + unit.hp >= 20,
                }
            )
    return facts


def named_fields(facts):
    def name_rows(rows, *names):
        return [dict(zip(names, row, strict=True)) for row in rows]

    named = dict(facts)
    for section in ("ready_units", "opposing_targets"):
        named[section] = name_rows(facts[section], "unit_id", "unit_type", "tile", "hp")
    named["empty_facilities"] = [
        {
            **group,
            "affordable_units": name_rows(group["affordable_units"], "unit_type", "cost"),
        }
        for group in facts["empty_facilities"]
    ]
    if "reachable_tiles" in facts:
        named["reachable_tiles"] = name_rows(
            facts["reachable_tiles"], "destination", "path", "can_capture"
        )
    return named


def render_brief(state, brief, *, show_capture, style):
    compact = compact_turn_brief(brief)
    if style == "rows" and not show_capture:
        return compact.model_dump_json(exclude_none=True)
    facts = compact.model_dump(mode="json", exclude_none=True)
    if show_capture and (capturing := capture_facts(state, brief)):
        facts["capture_in_progress"] = capturing
    if style == "rows":
        return json.dumps(facts, ensure_ascii=False, separators=(",", ":"))

    named = named_fields(facts)
    if style == "json":
        return json.dumps(named, ensure_ascii=False, separators=(",", ":"))

    lines = []
    for section, value in named.items():
        if isinstance(value, list) and value and isinstance(value[0], dict):
            lines.append(f"{section}:")
            for row in value:
                fields = "  ".join(
                    f"{key}={json.dumps(item, ensure_ascii=False)}" for key, item in row.items()
                )
                lines.append(f"- {fields}")
        else:
            lines.append(f"{section}: {json.dumps(value, ensure_ascii=False)}")
    return "\n".join(lines)


def total(rows, key, *, day=None):
    return sum(row[key] for row in rows if day is None or row["day"] == day)


def capture_helped(baseline, annotated):
    return (
        total(annotated, "captured", day=4) > total(baseline, "captured", day=4)
        and total(annotated, "ended_turn") >= total(baseline, "ended_turn")
        and total(annotated, "rejected_actions") <= total(baseline, "rejected_actions")
        and total(annotated, "capture_progress", day=3)
        >= total(baseline, "capture_progress", day=3)
        and total(annotated, "net_combat_hp", day=4) >= total(baseline, "net_combat_hp", day=4)
    )


def select_format(results):
    baseline = results["rows"]
    eligible = [
        style
        for style in FORMATS
        if (rows := results[style])
        and total(rows, "ended_turn") >= total(baseline, "ended_turn")
        and all(
            total(rows, key) <= total(baseline, key)
            for key in ("rejected_actions", "rolled_back_actions")
        )
        and all(
            total(rows, key, day=day) >= total(baseline, key, day=day)
            for day in (3, 4)
            for key in ("captured", "capture_progress")
        )
        and total(rows, "net_combat_hp", day=4) >= total(baseline, "net_combat_hp", day=4)
    ]

    def input_tokens(style):
        return median(row["tokens"]["input"] + row["tokens"]["cacheRead"] for row in results[style])

    return min(eligible, key=input_tokens), eligible


@pytest.mark.skipif(
    os.environ.get("AW2_RUN_AI_REASONING_BENCHMARK") != "1",
    reason="opt in to twenty paid Pi model turns and provide a supported ROM",
)
def test_benchmark_initial_brief_reasoning(tmp_path):
    async def compare():
        async with benchmark_match(tmp_path) as (admin, red, blue, _, host):
            checkpoints = await prepare_midgame(red, blue, admin, host[0], save_day_three=True)
            assert all(checkpoints)

            async def run(stage, day, repeat, variant, show_capture, style):
                name = f"stage-{stage}-day-{day}-{repeat}-{variant}"
                before, after, metrics = await replay_turn(
                    admin,
                    host,
                    checkpoints[day - 3],
                    tmp_path / name,
                    profile="compact",
                    render_initial_brief=partial(
                        render_brief, show_capture=show_capture, style=style
                    ),
                )
                assert before.day == day
                result = {
                    "stage": stage,
                    "day": day,
                    "repeat": repeat,
                    "variant": variant,
                    "captured": capture_score(after) == 20,
                    **board_scores("midgame", before, after),
                    **metrics,
                }
                record_result(tmp_path, result)
                return result

            groups = ((3, 1), (3, 2), (4, 1), (4, 2))
            content = {"baseline": [], "capture": []}
            for day, repeat in groups:
                order = ("baseline", "capture") if repeat == 1 else ("capture", "baseline")
                for variant in order:
                    content[variant].append(
                        await run(1, day, repeat, variant, variant == "capture", "rows")
                    )
            show_capture = capture_helped(content["baseline"], content["capture"])
            print(json.dumps({"stage_1_add_capture": show_capture}), flush=True)

            results = {style: [] for style in FORMATS}
            for index, (day, repeat) in enumerate(groups):
                offset = index % len(FORMATS)
                for style in FORMATS[offset:] + FORMATS[:offset]:
                    results[style].append(await run(2, day, repeat, style, show_capture, style))
            style, eligible = select_format(results)
            summary = {
                "stage_1_add_capture": show_capture,
                "stage_2_winner": style,
                "stage_2_eligible": eligible,
            }
            (tmp_path / "decision.json").write_text(json.dumps(summary) + "\n")
            print(json.dumps(summary), flush=True)

    asyncio.run(compare())


@pytest.fixture
def capture_example():
    x, y = CAPTURE_TILE
    tile = Coordinate(x=x, y=y)
    next_tile = Coordinate(x=x + 1, y=y)
    brief = TurnBrief(
        player_slot=PlayerSlot.SLOT_1,
        revision=7,
        lifecycle=MatchLifecycle.PLAYABLE,
        turn_ready=True,
        ready_units=(BriefUnit(unit_id="1", unit_type="Infantry", tile=tile, hp=10),),
        empty_facilities=(
            EmptyFacility(
                tile=next_tile,
                facility="Base",
                affordable_units=(AffordableUnit(unit_type="Infantry", cost=1000),),
            ),
        ),
        movement_unit_id="1",
        reachable_tiles=(ReachableTile(tile=next_tile, path=(next_tile,), can_capture=False),),
    )
    unit = SimpleNamespace(x=x, y=y, army_slot=1, embarked=False, capture_points=10)
    prop = SimpleNamespace(x=x, y=y, owner_slot=0, terrain_class=6)
    battle = SimpleNamespace(units=(unit,), properties=(prop,))
    state = SimpleNamespace(
        observation=SimpleNamespace(
            game_state=SimpleNamespace(battle=SimpleNamespace(value=battle))
        )
    )
    return state, brief, unit, prop


def test_capture_facts_include_only_ready_own_in_progress_captures(capture_example):
    state, brief, unit, prop = capture_example
    assert capture_facts(state, brief) == [
        {"unit_id": "1", "tile": [5, 4], "points_captured": 10, "finishes_this_turn": True}
    ]
    unit.capture_points = 9
    assert not capture_facts(state, brief)[0]["finishes_this_turn"]
    assert capture_facts(state, brief.model_copy(update={"ready_units": ()})) == []
    assert capture_facts(state, brief.model_copy(update={"turn_ready": False})) == []
    prop.owner_slot = 1
    assert capture_facts(state, brief) == []
    prop.owner_slot = 0
    unit.army_slot = 2
    assert capture_facts(state, brief) == []
    unit.army_slot = 1
    unit.capture_points = 0
    assert capture_facts(state, brief) == []
    assert render_brief(state, brief, show_capture=True, style="rows") == render_brief(
        state, brief, show_capture=False, style="rows"
    )


def test_initial_brief_renderings_preserve_facts(capture_example):
    state, brief, _, _ = capture_example
    views = {style: render_brief(state, brief, show_capture=True, style=style) for style in FORMATS}
    rows, named = json.loads(views["rows"]), json.loads(views["json"])
    assert list(rows) == list(named)
    assert named["ready_units"] == [
        {"unit_id": "1", "unit_type": "Infantry", "tile": [5, 4], "hp": 10}
    ]
    assert list(named["ready_units"][0].values()) == rows["ready_units"][0]
    assert list(named["reachable_tiles"][0].values()) == rows["reachable_tiles"][0]
    assert (
        list(named["empty_facilities"][0]["affordable_units"][0].values())
        == (rows["empty_facilities"][0]["affordable_units"][0])
    )
    assert named["capture_in_progress"] == rows["capture_in_progress"]
    assert 'unit_id="1"  unit_type="Infantry"  tile=[5, 4]  hp=10' in views["text"]
    assert "destination=[6, 4]  path=[[6, 4]]  can_capture=false" in views["text"]
    assert "points_captured=10  finishes_this_turn=true" in views["text"]
    assert "opposing_targets: []" in views["text"]
    assert "funds:" not in views["text"]
    assert render_brief(state, brief, show_capture=False, style="rows") == (
        compact_turn_brief(brief).model_dump_json(exclude_none=True)
    )


def test_choose_the_lowest_token_format_that_preserves_board_outcomes():
    day_three = {
        "day": 3,
        "captured": False,
        "capture_progress": 10,
        "net_combat_hp": 0,
        "ended_turn": True,
        "rejected_actions": 0,
        "rolled_back_actions": 0,
        "tokens": {"input": 50, "cacheRead": 150},
    }
    day_four = {"day": 4, "capture_progress": 0, "net_combat_hp": 21}
    baseline = [
        day_three,
        day_three,
        day_three | day_four | {"captured": True, "capture_progress": 10},
        day_three | day_four | {"capture_progress": -10},
    ]
    cheaper = {"tokens": {"input": 20, "cacheRead": 100}}
    fewer_captures = [
        day_three | cheaper,
        day_three | cheaper,
        day_three | day_four | cheaper,
        day_three | day_four | cheaper,
    ]
    results = {
        "rows": baseline,
        "json": fewer_captures,
        "text": [row | cheaper for row in baseline],
    }
    assert select_format(results) == ("text", ["rows", "text"])
    results["text"] = baseline
    assert select_format(results) == ("rows", ["rows", "text"])
