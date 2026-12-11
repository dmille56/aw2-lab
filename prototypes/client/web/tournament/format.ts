import type { Cost } from "./types";

export function duration(seconds: number): string {
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  if (seconds < 3600)
    return `${Math.floor(seconds / 60)}m ${Math.floor(seconds % 60)}s`;
  return `${Math.floor(seconds / 3600)}h ${Math.floor(seconds / 60) % 60}m`;
}

export function costLabel(cost: Cost): string {
  if (!cost.reported) return "Unavailable";
  const amount = Number(cost.usd);
  const dollars =
    amount > 0 && amount < 0.000001 ? "<$0.000001" : `$${amount.toFixed(6)}`;
  return `${dollars}${cost.incomplete ? " (partial)" : ""}`;
}
