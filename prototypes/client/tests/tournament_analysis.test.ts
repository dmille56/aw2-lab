import { describe, expect, it } from "vitest";
import {
  eloSeries,
  headToHead,
  sameSeatWins,
  sharedMatchups,
} from "../web/tournament/analysis";
import type { Game } from "../web/tournament/types";

function game(overrides: Partial<Game>): Game {
  return {
    id: "group-a-1-1",
    pairing: "A",
    map: "Sabre Range",
    map_id: "sabre_range",
    models: ["One", "Two"],
    status: "completed",
    winner: "One",
    final_day: 5,
    watch: false,
    replays: [],
    ...overrides,
  };
}

describe("tournament analysis", () => {
  const first = game({});
  const swapped = game({
    id: "group-a-1-2",
    models: ["Two", "One"],
    winner: "Two",
  });
  const draw = game({ id: "group-a-1-3", map_id: "bean_island", winner: null });
  const unfinished = game({
    id: "group-a-1-4",
    models: ["Two", "One"],
    status: "live",
    winner: null,
  });

  it("counts only completed games from each row model's selected seat", () => {
    const games = [first, swapped, draw, unfinished];
    expect(headToHead(games, "", "either").get("One")?.get("Two")).toEqual({
      wins: 1,
      draws: 1,
      losses: 1,
    });
    expect(
      headToHead(games, "sabre_range", "1").get("One")?.get("Two"),
    ).toEqual({ wins: 1, draws: 0, losses: 0 });
    expect(
      headToHead(games, "sabre_range", "2").get("One")?.get("Two"),
    ).toEqual({ wins: 0, draws: 0, losses: 1 });
    expect(headToHead(games, "unknown", "either").size).toBe(0);
  });

  it("flags exactly one same-seat win for a completed mirrored pair", () => {
    expect(sameSeatWins([first, swapped], "")).toEqual([
      { first, second: swapped, seat: 1 },
    ]);
    expect(sameSeatWins([first, swapped], "bean_island")).toEqual([]);
    expect(sameSeatWins([first, { ...swapped, winner: "One" }], "")).toEqual(
      [],
    );
    expect(sameSeatWins([first, { ...swapped, pairing: "final" }], "")).toEqual(
      [],
    );
    expect(
      sameSeatWins([first, { ...swapped, map_id: "bean_island" }], ""),
    ).toEqual([]);
    expect(sameSeatWins([first, draw, unfinished], "")).toEqual([]);
  });

  it("holds a model's rating during games it did not play", () => {
    expect(
      eloSeries("One", 1500, [
        { game_id: "one", ratings: { One: 1516 } },
        { game_id: "two", ratings: { Two: 1484 } },
        { game_id: "three", ratings: { One: 1514 } },
      ]),
    ).toEqual([1500, 1516, 1516, 1514]);
  });

  it("compares shared pairs once from the same model's perspective across swapped seats", () => {
    const firstRun = [
      first,
      swapped,
      draw,
      unfinished,
      game({ models: ["A", "B"], winner: "A" }),
    ];
    const secondRun = [
      swapped,
      game({ ...draw, winner: "One" }),
      game({ models: ["A", "B"], status: "scheduled" }),
    ];
    expect(sharedMatchups(firstRun, secondRun, "")).toEqual([
      {
        model: "One",
        opponent: "Two",
        a: { wins: 1, draws: 1, losses: 1 },
        b: { wins: 1, draws: 0, losses: 1 },
      },
    ]);
    expect(sharedMatchups(firstRun, secondRun, "bean_island")[0].a).toEqual({
      wins: 0,
      draws: 1,
      losses: 0,
    });
    expect(sharedMatchups(firstRun, [], "")).toEqual([]);
  });
});
