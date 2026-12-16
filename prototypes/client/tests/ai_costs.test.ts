import { describe, expect, it } from "vitest";
import { readAICostReport } from "../web/ai_settings";
import { costLabel } from "../web/tournament/format";

describe("live AI cost reports", () => {
  it("reads per-slot estimates and the match total", () => {
    expect(
      readAICostReport({
        players: [
          { slot: "slot_2", usd: "0.02", reported: true, incomplete: true },
          { slot: "slot_3", usd: "0", reported: false, incomplete: false },
          { slot: "slot_9", usd: "1", reported: true, incomplete: false },
          null,
        ],
        total: { usd: "0.02", reported: true, incomplete: true },
      }),
    ).toEqual({
      players: [
        {
          slot: "slot_2",
          cost: { usd: "0.02", reported: true, incomplete: true },
        },
        {
          slot: "slot_3",
          cost: { usd: "0", reported: false, incomplete: false },
        },
      ],
      total: { usd: "0.02", reported: true, incomplete: true },
    });
  });

  it("rejects malformed reports without inventing estimates", () => {
    expect(readAICostReport(null)).toBeNull();
    expect(readAICostReport({ players: [] })).toBeNull();
    expect(readAICostReport({ players: [], total: {} })).toBeNull();
    expect(
      readAICostReport({
        players: [{ slot: "slot_2" }],
        total: { usd: "0", reported: false },
      }),
    ).toBeNull();
  });

  it("labels unavailable and partial costs distinctly from zero-cost turns", () => {
    expect(costLabel({ usd: "0", reported: false, incomplete: false })).toBe(
      "Unavailable",
    );
    expect(costLabel({ usd: "0", reported: true, incomplete: false })).toBe(
      "$0.000000",
    );
    expect(costLabel({ usd: "0.02", reported: true, incomplete: true })).toBe(
      "$0.020000 (partial)",
    );
    expect(
      costLabel({ usd: "0.0000001", reported: true, incomplete: false }),
    ).toBe("<$0.000001");
  });
});
