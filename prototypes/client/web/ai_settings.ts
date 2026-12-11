import type { components } from "./generated/api";

type PlayerSlot = components["schemas"]["PlayerSlot"];
type AIPlayer = { slot: PlayerSlot; model: string; thinking: string | null };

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
    if (
      slot !== "slot_1" &&
      slot !== "slot_2" &&
      slot !== "slot_3" &&
      slot !== "slot_4"
    )
      return [];
    const thinking =
      "thinking" in player && typeof player.thinking === "string"
        ? player.thinking
        : null;
    return [{ slot, model, thinking }];
  });
}
