import type { EloUpdate, Game, MatchupGame } from "./types";

export type Seat = "either" | "1" | "2";
export type Matchup = { wins: number; draws: number; losses: number };

export function headToHead(games: MatchupGame[], map: string, seat: Seat) {
  const matrix = new Map<string, Map<string, Matchup>>();
  for (const game of games) {
    if (game.status !== "completed" || (map && game.map_id !== map)) continue;
    game.models.forEach((model, index) => {
      if (seat !== "either" && Number(seat) !== index + 1) return;
      const opponent = game.models[1 - index];
      const row = matrix.get(model) ?? new Map<string, Matchup>();
      const cell = row.get(opponent) ?? { wins: 0, draws: 0, losses: 0 };
      if (game.winner === null) cell.draws++;
      else if (game.winner === model) cell.wins++;
      else cell.losses++;
      row.set(opponent, cell);
      matrix.set(model, row);
    });
  }
  return matrix;
}

export function sharedMatchups(
  first: MatchupGame[],
  second: MatchupGame[],
  map: string,
) {
  const left = headToHead(first, map, "either");
  const right = headToHead(second, map, "either");
  const rows = [];
  for (const model of [...left.keys()].sort()) {
    const opponents = left.get(model);
    if (!opponents) continue;
    for (const opponent of [...opponents.keys()].sort()) {
      if (model >= opponent) continue;
      const a = opponents.get(opponent);
      const b = right.get(model)?.get(opponent);
      if (a && b) rows.push({ model, opponent, a, b });
    }
  }
  return rows;
}

export function sameSeatWins(games: Game[], map: string) {
  const candidates = new Map<string, Game>();
  const flags: { first: Game; second: Game; seat: number }[] = [];
  for (const game of games) {
    if (game.status !== "completed" || (map && game.map_id !== map)) continue;
    const key = JSON.stringify([
      game.pairing,
      game.map_id,
      ...[...game.models].sort(),
    ]);
    const first = candidates.get(key);
    if (
      first?.models[0] === game.models[1] &&
      first.models[1] === game.models[0]
    ) {
      const seat = first.models.findIndex((model) => model === first.winner);
      if (seat >= 0 && game.winner === game.models[seat]) {
        flags.push({ first, second: game, seat: seat + 1 });
      }
      candidates.delete(key);
    } else {
      candidates.set(key, game);
    }
  }
  return flags;
}

export function eloSeries(
  model: string,
  initial: number,
  history: EloUpdate[],
) {
  const values = [initial];
  for (const { ratings } of history) {
    values.push(
      Object.hasOwn(ratings, model)
        ? ratings[model]
        : values[values.length - 1],
    );
  }
  return values;
}
