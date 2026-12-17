import type { components } from "./generated/api";

type PlayerSlot = components["schemas"]["PlayerSlot"];
export type AIPlayer = {
  slot: PlayerSlot;
  model: string;
  thinking: string | null;
};
export type AICost = { usd: string; reported: boolean; incomplete: boolean };
export type AICostReport = {
  players: { slot: PlayerSlot; cost: AICost }[];
  total: AICost;
};

function isPlayerSlot(value: unknown): value is PlayerSlot {
  return (
    value === "slot_1" ||
    value === "slot_2" ||
    value === "slot_3" ||
    value === "slot_4"
  );
}

function readAICost(value: unknown): AICost | null {
  if (
    !value ||
    typeof value !== "object" ||
    !("usd" in value) ||
    typeof value.usd !== "string" ||
    !("reported" in value) ||
    typeof value.reported !== "boolean" ||
    !("incomplete" in value) ||
    typeof value.incomplete !== "boolean"
  )
    return null;
  return {
    usd: value.usd,
    reported: value.reported,
    incomplete: value.incomplete,
  };
}

export function readAICostReport(value: unknown): AICostReport | null {
  if (
    !value ||
    typeof value !== "object" ||
    !("players" in value) ||
    !Array.isArray(value.players)
  )
    return null;
  const total = readAICost("total" in value ? value.total : null);
  if (!total) return null;
  const entries: unknown[] = value.players;
  const players = entries.flatMap((player) => {
    if (!player || typeof player !== "object" || !("slot" in player)) return [];
    const { slot } = player;
    if (!isPlayerSlot(slot)) return [];
    const cost = readAICost(player);
    return cost ? [{ slot, cost }] : [];
  });
  return { players, total };
}

export function readAIPlayers(value: unknown): AIPlayer[] {
  if (
    !value ||
    typeof value !== "object" ||
    !("players" in value) ||
    !Array.isArray(value.players)
  )
    return [];
  const players: unknown[] = value.players;
  return players.flatMap((player) => {
    if (
      !player ||
      typeof player !== "object" ||
      !("slot" in player) ||
      !("model" in player) ||
      typeof player.model !== "string"
    )
      return [];
    const { slot, model } = player;
    if (!isPlayerSlot(slot)) return [];
    const thinking =
      "thinking" in player && typeof player.thinking === "string"
        ? player.thinking
        : null;
    return [{ slot, model, thinking }];
  });
}
