export type GameStatus =
  | "scheduled"
  | "live"
  | "completed"
  | "failed"
  | "timed_out"
  | "interrupted"
  | "running";

export interface Game {
  id: string;
  pairing: string;
  map_id: string;
  map: string;
  models: [string, string];
  status: GameStatus;
  winner: string | null;
  final_day: number | null;
  watch: boolean;
  replays: number[];
}

export interface Standing {
  model: string;
  wins: number;
  draws: number;
  losses: number;
  points: number;
}

export interface Series {
  id: string;
  models: [string, string];
  score: [number, number];
  winner: string | null;
  decided_by_seed: boolean;
}

export interface TournamentSnapshot {
  status: "running" | "paused" | "completed";
  stage: "groups" | "quarterfinal" | "semifinal" | "medals";
  completed: number;
  total: number;
  heartbeat_at: string | null;
  stale_after: number;
  idle_after: number;
  active: {
    day: number | null;
    active_slot: 1 | 2 | null;
    started_at: string | null;
    ready_at: string | null;
    last_action_at: string | null;
  } | null;
  next_game: string | null;
  groups: Record<string, Standing[]>;
  bracket: Series[];
  podium: Partial<Record<"first" | "second" | "third", string>>;
  initial_elo: number;
  elo_history: EloUpdate[];
  games: Game[];
}

export interface EloUpdate {
  game_id: string;
  ratings: Record<string, number>;
}
