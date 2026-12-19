import { afterEach, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import "@testing-library/jest-dom/vitest";
import { GameNotifications } from "../web/GameNotifications";
import {
  MatchSession,
  type CommandProgress,
  type ViewState,
} from "../web/session";
import { validateState } from "../web/state";
import fixture from "./fixtures/state.json";
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
const command = (
  phase: CommandProgress["phase"],
  id = "00000000-0000-4000-8000-000000000091",
): CommandProgress => ({
  request: {
    contract_version: 1,
    request_id: id,
    expected_revision: 1,
    action: { contract_version: 1, kind: "end_turn" },
  },
  receipt: null,
  result: null,
  phase,
});
const view = (phase: CommandProgress["phase"]): ViewState => ({
  ...new MatchSession().getSnapshot(),
  snapshot: validateState(structuredClone(fixture)),
  connected: true,
  ready: true,
  command: command(phase),
  error: "The match state changed.",
});
it("announces rejection, supports refresh/dismissal, and deduplicates repeated responses", async () => {
  const initial = view("rejected"),
    refresh = vi.fn();
  const rendered = render(
    <GameNotifications view={initial} onRefresh={refresh} />,
  );
  expect(screen.getByRole("alert")).toHaveTextContent(
    "End turn could not be executed",
  );
  expect(screen.getByRole("alert")).toHaveTextContent(
    "The match state changed.",
  );
  await userEvent.click(screen.getByRole("button", { name: "Refresh board" }));
  expect(refresh).toHaveBeenCalledOnce();
  await userEvent.click(screen.getByRole("button", { name: /Dismiss/ }));
  rendered.rerender(
    <GameNotifications view={{ ...initial, command: command("rejected") }} />,
  );
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  rendered.rerender(
    <GameNotifications
      view={{
        ...initial,
        command: command("rejected", "00000000-0000-4000-8000-000000000092"),
      }}
    />,
  );
  expect(screen.getByRole("alert")).toBeVisible();
});
it.each([
  ["rolled_back", "Changes were undone"],
  ["recovery_required", "recover the match"],
  ["uncertain", "may have accepted"],
] as const)("explains %s outcomes", (phase, text) => {
  render(<GameNotifications view={view(phase)} />);
  expect(screen.getByRole("alert")).toHaveTextContent(text);
});
it("clears an unknown-outcome notice once the same request completes", () => {
  const initial = view("uncertain"),
    rendered = render(<GameNotifications view={initial} />);
  expect(screen.getByRole("alert")).toBeVisible();
  rendered.rerender(
    <GameNotifications view={{ ...initial, command: command("completed") }} />,
  );
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

function turnView(active: number, day = 1): ViewState {
  const value = view("completed");
  value.command = null;
  value.identity = {
    contract_version: 1,
    match_id: fixture.summary.match_id,
    role: "player",
    player_slot: "slot_1",
  };
  value.snapshot!.observation!.game_state.battle.value!.active_player_slot =
    active;
  value.snapshot!.observation!.game_state.battle.value!.day = day;
  return value;
}
it("announces a new own turn once and retains deduplication across dismissal and reconnect", async () => {
  const rendered = render(<GameNotifications view={turnView(2)} />);
  expect(screen.queryByText("Your turn")).not.toBeInTheDocument();
  rendered.rerender(<GameNotifications view={turnView(1, 2)} />);
  expect(screen.getByText("Your turn")).toBeVisible();
  expect(screen.getByRole("status")).toHaveTextContent("Day 2");
  await userEvent.click(
    screen.getByRole("button", { name: "Dismiss Your turn" }),
  );
  rendered.rerender(<GameNotifications view={turnView(1, 2)} />);
  expect(screen.queryByText("Your turn")).not.toBeInTheDocument();
  rendered.rerender(
    <GameNotifications view={new MatchSession().getSnapshot()} />,
  );
  rendered.rerender(<GameNotifications view={turnView(1, 2)} />);
  expect(screen.queryByText("Your turn")).not.toBeInTheDocument();
  rendered.rerender(<GameNotifications view={turnView(1, 3)} />);
  expect(screen.getByText("Your turn")).toBeVisible();
  rendered.rerender(<GameNotifications view={turnView(2, 3)} />);
  expect(screen.queryByText("Your turn")).not.toBeInTheDocument();
});
it("uses the initial connection as baseline and never notifies snapshot readers or operators", () => {
  const rendered = render(<GameNotifications view={turnView(1)} />);
  expect(screen.queryByText("Your turn")).not.toBeInTheDocument();
  const imported = turnView(1, 2);
  imported.connected = false;
  rendered.rerender(<GameNotifications view={imported} />);
  expect(screen.queryByText("Your turn")).not.toBeInTheDocument();
  const operator = turnView(1, 3);
  operator.identity = {
    contract_version: 1,
    match_id: fixture.summary.match_id,
    role: "operator",
    player_slot: null,
  };
  rendered.rerender(<GameNotifications view={operator} />);
  expect(screen.queryByText("Your turn")).not.toBeInTheDocument();
});

// Synthetic 64x64 atlas manifest with native CO portraits for slots 1 and 2.
const portraitPack = {
  kind: "aw2-client-sprites",
  version: 1,
  atlas: `atlas-${"c".repeat(64)}.png`,
  width: 64,
  height: 64,
  units: {},
  terrain: {},
  portraits: {
    "1": { x: 0, y: 0, width: 48, height: 48 },
    "2": { x: 0, y: 16, width: 48, height: 48 },
  },
};
let decodedImages = 0;
const stubSpritePack = (manifest: unknown = portraitPack) => {
  decodedImages = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string) =>
      Promise.resolve(
        url.endsWith("/manifest.json")
          ? Response.json(manifest)
          : new Response("atlas-bytes"),
      ),
    ),
  );
  vi.stubGlobal(
    "URL",
    class extends URL {
      static createObjectURL = vi
        .fn<() => string>()
        .mockReturnValue("blob:atlas");
      static revokeObjectURL = vi.fn<(url: string) => void>();
    },
  );
  vi.stubGlobal(
    "Image",
    class {
      src = "";
      naturalWidth = 64;
      naturalHeight = 64;
      decode() {
        decodedImages += 1;
        return Promise.resolve();
      }
    },
  );
};
const stubMotion = (reduce: boolean) => {
  vi.stubGlobal(
    "matchMedia",
    vi.fn((query: string) => ({
      matches: reduce && query.includes("reduced-motion"),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    })),
  );
};
/** A committed activation at revision 2 for player `slot`. */
function activationView(slot: 0 | 1, power: 1 | 2): ViewState {
  const initial = view("completed");
  initial.command = null;
  initial.identity = {
    contract_version: 1,
    match_id: fixture.summary.match_id,
    role: "player",
    player_slot: "slot_1",
  };
  initial.snapshot!.summary.revision =
    initial.snapshot!.observation!.revision = 2;
  initial.snapshot!.observation!.game_state.battle.value!.players[
    slot
  ].active_power = power;
  return initial;
}

it("plays a CO cut-in with portrait artwork after local command execution", async () => {
  stubSpritePack();
  stubMotion(false);
  const initial = view("completed");
  initial.command = null;
  initial.identity = {
    contract_version: 1,
    match_id: fixture.summary.match_id,
    role: "player",
    player_slot: "slot_1",
  };
  const rendered = render(<GameNotifications view={initial} />);
  await waitFor(() => expect(decodedImages).toBeGreaterThan(0));
  const executing = structuredClone(initial);
  executing.snapshot!.summary.lifecycle = "executing";
  executing.snapshot!.settled = false;
  rendered.rerender(<GameNotifications view={executing} />);
  expect(document.querySelector(".power-activation-overlay")).toBeNull();
  rendered.rerender(<GameNotifications view={activationView(0, 1)} />);
  await waitFor(() =>
    expect(document.querySelector(".power-cutin")).toBeInTheDocument(),
  );
  // The cut-in replaces the generic banner but keeps the toast and identifies
  // the CO and the power tier.
  expect(document.querySelector(".power-activation-banner")).toBeNull();
  expect(document.querySelector(".power-cutin")).toHaveTextContent("CO Power");
  expect(document.querySelector(".power-cutin")).toHaveTextContent(
    "Andy · Player 1",
  );
  expect(document.querySelector(".power-cutin")).toHaveAttribute(
    "data-super",
    "false",
  );
  expect(screen.getByRole("status")).toHaveTextContent("CO Power activated");
  // The portrait art scales the 48px manifest region 4x but never wider
  // than the band or taller than a share of the layout viewport, keeping the
  // copy inside narrow or enlarged overlays.
  const portrait = document.querySelector<HTMLElement>(".power-cutin-portrait");
  expect(portrait).not.toBeNull();
  expect(portrait!.style.width).toContain("min(192px, 100%,");
  expect(portrait!.style.width).toContain("20vh / var(--ui-scale-factor, 1)");
  expect(portrait!.style.aspectRatio).toBe("48 / 48");
  expect(portrait!.style.backgroundPosition).toBe("0% 0%");
  expect(portrait!.style.backgroundSize).toBe(
    `${(64 / 48) * 100}% ${(64 / 48) * 100}%`,
  );
});

it("marks the local-player cut-in as Super Power", async () => {
  stubSpritePack();
  stubMotion(false);
  const initial = view("completed");
  initial.command = null;
  initial.identity = {
    contract_version: 1,
    match_id: fixture.summary.match_id,
    role: "player",
    player_slot: "slot_1",
  };
  const rendered = render(<GameNotifications view={initial} />);
  await waitFor(() => expect(decodedImages).toBeGreaterThan(0));
  rendered.rerender(<GameNotifications view={activationView(0, 2)} />);
  await waitFor(() =>
    expect(document.querySelector(".power-cutin")).toBeInTheDocument(),
  );
  expect(document.querySelector(".power-cutin")).toHaveAttribute(
    "data-super",
    "true",
  );
  expect(document.querySelector(".power-cutin")).toHaveTextContent(
    "Super Power",
  );
});

it("plays a CO cut-in when another human seat activates", async () => {
  stubSpritePack();
  stubMotion(false);
  const initial = view("completed");
  initial.command = null;
  initial.identity = {
    contract_version: 1,
    match_id: fixture.summary.match_id,
    role: "player",
    player_slot: "slot_1",
  };
  const rendered = render(<GameNotifications view={initial} />);
  await waitFor(() => expect(decodedImages).toBeGreaterThan(0));
  rendered.rerender(<GameNotifications view={activationView(1, 2)} />);
  expect(document.querySelector(".power-cutin")).toHaveTextContent(
    "Max · Player 2",
  );
  expect(document.querySelector(".power-cutin")).toHaveAttribute(
    "data-co",
    "2",
  );
  expect(document.querySelector(".power-cutin")).toHaveAttribute(
    "data-super",
    "true",
  );
  expect(document.querySelector(".power-activation-banner")).toBeNull();
});

it.each([
  [
    "a manifest without this CO's portrait",
    {
      ...portraitPack,
      portraits: { "2": { x: 0, y: 16, width: 48, height: 48 } },
    },
  ],
  ["a manifest without portraits", { ...portraitPack, portraits: undefined }],
])("falls back to the generic banner with %s", async (_label, manifest) => {
  stubSpritePack(manifest);
  stubMotion(false);
  const initial = view("completed");
  initial.command = null;
  initial.identity = {
    contract_version: 1,
    match_id: fixture.summary.match_id,
    role: "player",
    player_slot: "slot_1",
  };
  const rendered = render(<GameNotifications view={initial} />);
  await waitFor(() => expect(decodedImages).toBeGreaterThan(0));
  rendered.rerender(<GameNotifications view={activationView(0, 1)} />);
  expect(document.querySelector(".power-activation-banner")).toHaveTextContent(
    "Andy · Player 1",
  );
  expect(document.querySelector(".power-cutin")).toBeNull();
});

it("falls back to the generic banner when reduced motion is requested", async () => {
  stubSpritePack();
  stubMotion(true);
  const initial = view("completed");
  initial.command = null;
  initial.identity = {
    contract_version: 1,
    match_id: fixture.summary.match_id,
    role: "player",
    player_slot: "slot_1",
  };
  const rendered = render(<GameNotifications view={initial} />);
  await waitFor(() => expect(decodedImages).toBeGreaterThan(0));
  rendered.rerender(<GameNotifications view={activationView(0, 1)} />);
  expect(document.querySelector(".power-activation-banner")).toHaveTextContent(
    "Andy · Player 1",
  );
  expect(document.querySelector(".power-cutin")).toBeNull();
});

it("falls back to the generic banner when board animation is off", async () => {
  stubSpritePack();
  stubMotion(false);
  const initial = view("completed");
  initial.command = null;
  initial.identity = {
    contract_version: 1,
    match_id: fixture.summary.match_id,
    role: "player",
    player_slot: "slot_1",
  };
  const rendered = render(
    <GameNotifications view={initial} animateBoard={false} />,
  );
  await waitFor(() => expect(decodedImages).toBeGreaterThan(0));
  rendered.rerender(
    <GameNotifications view={activationView(0, 1)} animateBoard={false} />,
  );
  expect(document.querySelector(".power-activation-banner")).toHaveTextContent(
    "Andy · Player 1",
  );
  expect(document.querySelector(".power-cutin")).toBeNull();
});

it("plays computer-seat power cut-ins once across rerenders", async () => {
  stubSpritePack();
  stubMotion(false);
  const initial = view("completed");
  initial.command = null;
  const announcement = {
    event_id: "00000000-0000-4000-8000-0000000000a1",
    announcement: {
      contract_version: 1 as const,
      match_id: fixture.summary.match_id,
      revision: 2,
      slot: "slot_2" as const,
      co_id: 2,
      power: "super_power" as const,
    },
  };
  const rendered = render(
    <GameNotifications
      view={{ ...initial, powerAnnouncements: [announcement] }}
    />,
  );
  await waitFor(() =>
    expect(document.querySelector(".power-cutin")).toHaveAttribute(
      "data-co",
      "2",
    ),
  );
  expect(document.querySelector(".power-cutin")).toHaveAttribute(
    "data-super",
    "true",
  );
  expect(document.querySelector(".power-activation-banner")).toBeNull();
  expect(screen.getByText("Super Power")).toBeVisible();
  // The banner and the toast both carry the announcement message.
  expect(screen.getAllByText("Max · Player 2")).toHaveLength(2);
  expect(screen.getByText("Super Power activated")).toBeVisible();
  rendered.rerender(
    <GameNotifications
      view={{ ...initial, powerAnnouncements: [announcement] }}
    />,
  );
  expect(screen.getAllByText("Super Power")).toHaveLength(1);
});

it("displays queued power announcements in sequence", () => {
  vi.useFakeTimers();
  try {
    const initial = view("completed");
    initial.command = null;
    const announcement = (
      eventId: string,
      power: "co_power" | "super_power",
    ) => ({
      event_id: eventId,
      announcement: {
        contract_version: 1 as const,
        match_id: fixture.summary.match_id,
        revision: 2,
        slot: "slot_2" as const,
        co_id: 2,
        power,
      },
    });
    const rendered = render(
      <GameNotifications
        view={{
          ...initial,
          powerAnnouncements: [
            announcement("00000000-0000-4000-8000-0000000000a3", "super_power"),
            announcement("00000000-0000-4000-8000-0000000000a4", "co_power"),
          ],
        }}
      />,
    );
    expect(screen.getByText("Super Power")).toBeVisible();
    expect(screen.queryByText("CO Power")).not.toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(6000);
    });
    // The queued banner takes over with its own full display window.
    expect(screen.getByText("CO Power")).toBeVisible();
    expect(screen.queryByText("Super Power")).not.toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(6000);
    });
    expect(screen.queryByText("CO Power")).not.toBeInTheDocument();
    rendered.unmount();
  } finally {
    vi.useRealTimers();
  }
});

it("leaves computer-seat activations to the live announcements", () => {
  const initial = view("completed");
  initial.command = null;
  initial.snapshot!.summary.configuration.players[1].control = "computer";
  const rendered = render(<GameNotifications view={initial} />);
  // The persisted computer power in the next committed snapshot must not
  // double-announce the live power.updated announcement for the same turn.
  const next = structuredClone(initial.snapshot!);
  next.summary.revision = next.observation!.revision = 2;
  next.observation!.game_state.battle.value!.players[1].active_power = 2;
  rendered.rerender(
    <GameNotifications view={{ ...initial, snapshot: next }} />,
  );
  expect(screen.queryByText("Super Power")).not.toBeInTheDocument();
});

it("keeps a pending power banner visible when the match finishes", () => {
  const initial = view("completed");
  initial.command = null;
  const announcement = {
    event_id: "00000000-0000-4000-8000-0000000000a2",
    announcement: {
      contract_version: 1 as const,
      match_id: fixture.summary.match_id,
      revision: 2,
      slot: "slot_2" as const,
      co_id: 2,
      power: "super_power" as const,
    },
  };
  const rendered = render(
    <GameNotifications
      view={{ ...initial, powerAnnouncements: [announcement] }}
    />,
  );
  expect(screen.getByText("Super Power")).toBeVisible();
  const finished = structuredClone(initial.snapshot!);
  finished.summary.lifecycle = "finished";
  rendered.rerender(
    <GameNotifications
      view={{
        ...initial,
        snapshot: finished,
        powerAnnouncements: [announcement],
      }}
    />,
  );
  expect(screen.getByText("Super Power")).toBeVisible();
});

it.each([false, true])(
  "names rejected wait actions according to whether they moved: %s",
  (moved) => {
    const initial = view("rejected");
    initial.command!.request.action = {
      contract_version: 1,
      kind: "move_wait",
      unit_id: "1",
      path: moved ? [{ contract_version: 1, x: 1, y: 0 }] : [],
    };
    render(<GameNotifications view={initial} />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      `${moved ? "Move & Wait" : "Wait"} could not be executed`,
    );
  },
);
