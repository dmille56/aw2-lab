import type { components } from "../generated/api";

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
  thinking: string | null;
  // Older servers omit the label; views fall back to the raw level.
  thinking_label?: string | null;
  ai_mcp_profile: string;
  elo_history: EloUpdate[];
  runtime: TournamentRuntime;
  games: Game[];
}

export interface EloUpdate {
  game_id: string;
  ratings: Record<string, number>;
}

export interface Cost {
  usd: string;
  reported: boolean;
  incomplete: boolean;
}

export type MatchupGame = Pick<Game, "map_id" | "models" | "status" | "winner">;

export interface ComparisonRun {
  name: string;
  status: TournamentSnapshot["status"];
  seed: string;
  roster: string[];
  maps: { id: string; name: string }[];
  co: string;
  rules: components["schemas"]["RuleConfiguration"];
  settings: {
    thinking: string | null;
    // Older servers omit the label; views fall back to the raw level.
    thinking_label?: string | null;
    ai_mcp_profile: string;
    sandbox_pi: boolean;
    ai_turn_timeout: number;
    ai_turn_attempts: number;
    game_timeout: number;
  };
  completed: number;
  total: number;
  podium: TournamentSnapshot["podium"];
  ratings: (Omit<Standing, "points"> & { elo: number })[];
  runtime: number | null;
  runtime_partial: boolean;
  cost: Cost;
  games: MatchupGame[];
}

export interface ComparisonSnapshot {
  comparison: [ComparisonRun, ComparisonRun];
}

export interface AttemptRuntime {
  game_id: string;
  number: number;
  status: string;
  seconds: number | null;
  cumulative_seconds: number | null;
  runtime_partial: boolean;
  cost: Cost;
  cumulative_cost: Cost;
}

export interface ModelTiming {
  model_id: string;
  turns: number;
  seconds: number;
  pi_startup: number;
  model: number;
  tools: number;
  pi_other: number;
  state_check: number;
  launcher: number;
  responses: number;
  costed_responses: number;
}

export interface TournamentRuntime {
  attempts: AttemptRuntime[];
  unscored_costs: { status: string; attempts: number; cost: Cost }[];
  models: ModelTiming[];
  attempts_without_timing: number;
}
