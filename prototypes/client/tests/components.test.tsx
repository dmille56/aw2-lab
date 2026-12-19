import { afterEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import "@testing-library/jest-dom/vitest";
import { Board, UnitInspector } from "../web/Board";
import { DamagePreview } from "../web/DamagePreview";
import { BoardTurn } from "../web/BoardTurn";
import { MapPanel } from "../web/MapPanel";
import { Health } from "../web/Health";
import { PlayerHud } from "../web/PlayerHud";
import { App } from "../web/App";
import { MatchControls } from "../web/MatchControls";
import { CommandFeedback } from "../web/CommandFeedback";
import { PostMatchSummary } from "../web/PostMatchSummary";
import { validateCapabilitiesResponse } from "../web/capabilities";
import { useGameplay } from "../web/gameplay";
import { MatchSession, type ViewState } from "../web/session";
import { validateState } from "../web/state";
import { supportedProductionProperties } from "../web/command_input";
import fixture from "./fixtures/state.json";
import capabilityFixture from "./fixtures/capabilities.json";
const snapshot = validateState(fixture);
const battle = snapshot.observation?.game_state.battle.value;
if (!battle) throw new Error("Fixture has no battle");
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("React viewer", () => {
  it("offers Super Power as a separate, reviewed action", async () => {
    const capabilities = validateCapabilitiesResponse(capabilityFixture);
    capabilities.actions = [
      {
        contract_version: 1,
        name: "activate_super_power",
        implemented: true,
        available: true,
        verification: "synthetic",
        unavailable_reason: null,
      },
    ];
    const initial: ViewState = {
      ...new MatchSession().getSnapshot(),
      snapshot: (() => {
        const copy = structuredClone(snapshot);
        copy.observation!.game_state.battle.value!.players[0].power_meter.value = 100000;
        return copy;
      })(),
      connected: true,
      ready: true,
      identity: {
        contract_version: 1,
        match_id: snapshot.summary.match_id,
        role: "player",
        player_slot: "slot_1",
      },
      capabilities,
    };
    const onSubmit = vi.fn();
    function SuperPanel() {
      const model = useGameplay(initial, vi.fn());
      return (
        <>
          <MatchControls model={model} view={initial} onSubmit={onSubmit} />
          <CommandFeedback
            view={initial}
            onRetry={vi.fn()}
            onCheckStatus={vi.fn()}
          />
        </>
      );
    }
    render(<SuperPanel />);

    await userEvent.click(screen.getByRole("button", { name: "Super Power" }));
    expect(
      screen.getByRole("heading", { name: "Activate Super Power" }),
    ).toBeVisible();
    expect(screen.getByText(/Readiness is checked/)).toBeVisible();
    await userEvent.click(
      screen.getByRole("button", { name: "Activate Super Power" }),
    );
    expect(onSubmit).toHaveBeenCalledWith(
      { contract_version: 1, kind: "activate_super_power" },
      snapshot.summary.revision,
    );
  });

  it("offers normal Power and shows its pending, completed, and failed status", async () => {
    const capabilities = validateCapabilitiesResponse(capabilityFixture);
    capabilities.actions = [
      {
        contract_version: 1,
        name: "activate_normal_power",
        implemented: true,
        available: true,
        verification: "synthetic",
        unavailable_reason: null,
      },
    ];
    const initial: ViewState = {
      ...new MatchSession().getSnapshot(),
      snapshot: (() => {
        const copy = structuredClone(snapshot);
        copy.observation!.game_state.battle.value!.players[0].power_meter.value = 100000;
        return copy;
      })(),
      connected: true,
      ready: true,
      identity: {
        contract_version: 1,
        match_id: snapshot.summary.match_id,
        role: "player",
        player_slot: "slot_1",
      },
      capabilities,
    };
    const onSubmit = vi.fn();
    function PowerPanel({ view }: { view: ViewState }) {
      const model = useGameplay(view, vi.fn());
      return (
        <>
          <MatchControls model={model} view={view} onSubmit={onSubmit} />
          <CommandFeedback
            view={view}
            onRetry={vi.fn()}
            onCheckStatus={vi.fn()}
          />
        </>
      );
    }

    const rendered = render(<PowerPanel view={initial} />);
    await userEvent.click(screen.getByRole("button", { name: "Power" }));
    expect(
      screen.getByRole("heading", { name: "Activate normal Power" }),
    ).toBeVisible();
    expect(screen.getByText(/Readiness is checked/)).toBeVisible();
    await userEvent.click(
      screen.getByRole("button", { name: "Activate normal Power" }),
    );
    const action = {
      contract_version: 1 as const,
      kind: "activate_normal_power" as const,
    };
    expect(onSubmit).toHaveBeenCalledWith(action, snapshot.summary.revision);

    const requestId = "00000000-0000-4000-8000-000000000051";
    const commandId = "00000000-0000-4000-8000-000000000052";
    const request = {
      contract_version: 1 as const,
      request_id: requestId,
      expected_revision: snapshot.summary.revision,
      action,
    };
    const receipt = {
      contract_version: 1 as const,
      command_id: commandId,
      request_id: requestId,
      match_id: snapshot.summary.match_id,
      accepted_revision: snapshot.summary.revision,
      status: "queued" as const,
    };
    const pending = {
      request,
      receipt,
      result: null,
      phase: "queued" as const,
    };
    rendered.rerender(<PowerPanel view={{ ...initial, command: pending }} />);
    expect(
      screen.getByRole("heading", { name: "Command status: queued" }),
    ).toBeVisible();
    expect(
      screen.getByText(/waiting for the emulator to finish/),
    ).toBeVisible();

    const completedResult = {
      contract_version: 1 as const,
      command_id: commandId,
      request_id: requestId,
      match_id: snapshot.summary.match_id,
      accepted_revision: snapshot.summary.revision,
      resulting_revision: snapshot.summary.revision + 1,
      checkpoint_id: null,
      error: null,
      status: "completed" as const,
    };
    rendered.rerender(
      <PowerPanel
        view={{
          ...initial,
          command: { ...pending, phase: "completed", result: completedResult },
        }}
      />,
    );
    expect(
      screen.getByText("Completed and committed to the match."),
    ).toBeVisible();

    rendered.rerender(
      <PowerPanel
        view={{ ...initial, command: { ...pending, phase: "rejected" } }}
      />,
    );
    expect(
      screen.getByText(
        "The action did not complete. Review the result details.",
      ),
    ).toBeVisible();
  });

  it("offers only owned production bases for purchase", () => {
    const properties = [
      { owner_slot: 1, terrain_class: 6, x: 0, y: 0 },
      { owner_slot: 1, terrain_class: 14, x: 1, y: 0 },
      { owner_slot: 2, terrain_class: 14, x: 0, y: 1 },
      { owner_slot: 1, terrain_class: 11, x: 2, y: 0 },
    ];
    const facilities = [
      {
        contract_version: 1 as const,
        terrain_class: 14,
        name: "base",
        unit_types: ["Infantry"],
      },
      {
        contract_version: 1 as const,
        terrain_class: 11,
        name: "seaport",
        unit_types: ["Battleship"],
      },
    ];
    expect(supportedProductionProperties(properties, 1, facilities)).toEqual([
      properties[1],
      properties[3],
    ]);
  });
  it("selects tiles with mouse and arrow keys while preserving focus", async () => {
    const select = vi.fn();
    Element.prototype.scrollIntoView = vi.fn();
    render(<Board battle={battle} selected={{ x: 0, y: 0 }} select={select} />);
    const first = screen.getAllByRole("button")[0];
    await userEvent.click(first);
    expect(select).toHaveBeenLastCalledWith(
      expect.objectContaining({ x: 0, y: 0 }),
    );
    await userEvent.keyboard("{ArrowRight}");
    expect(select).toHaveBeenLastCalledWith({ x: 1, y: 0 });
    expect(screen.getAllByRole("button")[1]).toHaveFocus();
    expect(first).toHaveAttribute("aria-pressed", "true");
  });
  it("cycles terrain frames together while keeping static tiles and keyboard focus", () => {
    vi.useFakeTimers();
    const region = { x: 0, y: 0, width: 16, height: 32 };
    const frames = [region, { ...region, x: 16 }];
    const observed = structuredClone(battle);
    observed.map.tiles.slice(0, 3).forEach((tile, index) => {
      tile.terrain_class = 7;
      tile.graphical_tile_id = index < 2 ? 42 : 43;
    });
    const factory = observed.map.tiles.find(({ x, y }) => x === 1 && y === 1)!;
    factory.terrain_class = 14;
    factory.owner_slot = 1;
    const motion = Object.assign(new EventTarget(), { matches: false });
    vi.stubGlobal("matchMedia", () => motion);
    const board = (animateBoard: boolean) => (
      <Board
        battle={observed}
        animateBoard={animateBoard}
        selected={{ x: 0, y: 0 }}
        select={vi.fn()}
        spritePack={{
          image: "blob:static",
          width: 16,
          height: 32,
          units: {},
          terrain: {},
          terrain_variants: { "7:42": region, "7:43": region },
          factory_smoke: { frames_per_phase: 20, frames: [region, region] },
          animation: {
            atlas: "animation.png",
            image: "blob:animation",
            width: 32,
            height: 32,
            cycle_frames: 6,
            frames: { terrain_variants: { "7:42": frames } },
          },
        }}
      />
    );
    const { container, rerender } = render(board(true));
    const smoke = () => container.querySelector(".sprite-factory-smoke");
    const firstTerrain = () =>
      container.querySelector<HTMLElement>(".sprite-terrain");
    expect(smoke()).toBeInTheDocument();
    const sprites = Array.from(
      container.querySelectorAll<HTMLElement>(".sprite-terrain"),
    );
    const positions = () =>
      sprites.map((sprite) => sprite.style.backgroundPosition);
    const firstTile = screen.getAllByRole("button")[0];
    firstTile.focus();
    expect(sprites.map((sprite) => sprite.style.backgroundImage)).toEqual([
      'url("blob:animation")',
      'url("blob:animation")',
      'url("blob:static")',
    ]);
    const initial = positions();
    act(() => {
      vi.advanceTimersByTime(399);
    });
    expect(positions()).toEqual(initial);
    act(() => {
      vi.advanceTimersByTime(1);
    });
    const next = positions();
    expect(next[0]).not.toBe(initial[0]);
    expect(next[0]).toBe(next[1]);
    expect(next[2]).toBe(initial[2]);
    act(() => {
      vi.advanceTimersByTime(400);
    });
    expect(positions()).toEqual(initial);
    rerender(board(false));
    expect(firstTerrain()?.style.backgroundImage).toBe('url("blob:static")');
    expect(smoke()).not.toBeInTheDocument();
    expect(vi.getTimerCount()).toBe(0);
    rerender(board(true));
    expect(firstTerrain()?.style.backgroundImage).toBe('url("blob:animation")');
    expect(smoke()).toBeInTheDocument();
    expect(firstTile).toHaveFocus();
    act(() => {
      motion.matches = true;
      motion.dispatchEvent(new Event("change"));
    });
    expect(firstTerrain()?.style.backgroundImage).toBe('url("blob:static")');
    expect(smoke()).not.toBeInTheDocument();
  });
  it("renders accessible movement, attack, and enemy threat overlays", async () => {
    const view = render(
      <MapPanel
        battle={battle}
        selected={{ x: 0, y: 0 }}
        select={vi.fn()}
        empty=""
        yourSlot={1}
        selectedUnit={battle.units[0]}
        selectedUnitKey="unit-1"
      />,
    );
    const movementTile = screen.getByRole("button", {
      name: /Reachable movement tile.*\(1, 0\)/,
    });
    expect(movementTile).toHaveClass("reachable");
    expect(movementTile).not.toHaveClass("attackable");
    const attackToggle = screen.getByRole("button", {
      name: "Show attack range",
    });
    expect(attackToggle).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(attackToggle);
    const tile = screen.getByRole("button", {
      name: /Potential attack range.*\(1, 0\)/,
    });
    expect(tile).toHaveClass("attackable");
    expect(tile).toHaveClass("reachable");
    expect(
      screen.getByRole("button", { name: "Hide attack range" }),
    ).toHaveAttribute("aria-pressed", "true");
    view.rerender(
      <MapPanel
        battle={battle}
        selected={{ x: 0, y: 0 }}
        select={vi.fn()}
        empty=""
        yourSlot={1}
        selectedUnit={battle.units[1]}
        selectedUnitKey="unit-2"
      />,
    );
    expect(
      screen.getByRole("button", { name: "Show attack range" }),
    ).toHaveAttribute("aria-pressed", "false");
    expect(
      screen.queryByRole("button", { name: /Potential attack range/ }),
    ).not.toBeInTheDocument();
    await userEvent.click(screen.getByLabelText("Show enemy threat area"));
    expect(
      screen.getByText(/future enemy choices are not shown/),
    ).toBeVisible();
    expect(
      screen.getAllByRole("button", {
        name: /Potentially threatened by observed enemies/,
      }).length,
    ).toBeGreaterThan(0);
  });
  it("shows observed unit data separately from baseline rules", async () => {
    render(<UnitInspector unit={battle.units[0]} snapshot={snapshot} />);
    expect(screen.getByText("HP")).toBeVisible();
    expect(screen.getByText("Health (internal)")).not.toBeVisible();
    await userEvent.click(
      screen.getByText("Exact health, identity, and baseline rules"),
    );
    expect(screen.getByText("Health (internal)")).toBeVisible();
    expect(screen.getByText("Baseline rule information")).toBeVisible();
    expect(
      screen.getByText("Current CO effects may change baseline rules."),
    ).toBeVisible();
  });
  it("reports a successful health request to the native shell", async () => {
    const invoke = vi.fn().mockResolvedValue(undefined);
    window.__TAURI__ = { core: { invoke } };
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ status: "ok", emulator: "synthetic" })),
        ),
    );
    try {
      render(<Health />);
      await screen.findByText(/Connected/);
      expect(invoke).toHaveBeenCalledWith(
        "report_connection",
        expect.objectContaining({ connected: true }),
      );
    } finally {
      delete window.__TAURI__;
    }
  });
  it("shows unavailable-server guidance and lets the user retry", async () => {
    const fetcher = vi
      .fn()
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue(
        new Response(JSON.stringify({ status: "ok", emulator: "synthetic" })),
      );
    vi.stubGlobal("fetch", fetcher);
    render(<Health />);
    await screen.findByText(/Start the local server/);
    await userEvent.click(
      screen.getByRole("button", { name: "Check connection" }),
    );
    await screen.findByText(/Connected/);
    expect(fetcher).toHaveBeenCalledTimes(2);
  });
  it("remembers the board animation preference when the client reopens", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("offline")));
    const toggle = () =>
      screen.getByRole("checkbox", { name: "Animate board artwork" });
    const key = "aw2-client-board-animation";
    window.localStorage.removeItem(key);
    try {
      const first = render(<App />);
      expect(toggle()).toBeChecked();
      await userEvent.click(toggle());
      expect(toggle()).not.toBeChecked();
      first.unmount();
      const second = render(<App />);
      expect(toggle()).not.toBeChecked();
      await userEvent.click(toggle());
      second.unmount();
      render(<App />);
      expect(toggle()).toBeChecked();
    } finally {
      window.localStorage.removeItem(key);
    }
  });
  it("groups presentation settings under a dedicated UI settings area", () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("offline")));
    render(<App />);
    const group = screen.getByText("UI settings").closest("details");
    expect(group).not.toBeNull();
    // The grouping is a standalone card, not part of the settings disclosure.
    expect(group?.closest(".client-settings")).toBeNull();
    const settings = within(group as HTMLElement);
    expect(settings.getByLabelText("Theme")).toBeVisible();
    expect(settings.getByLabelText("Appearance")).toBeVisible();
    expect(
      settings.getByRole("checkbox", { name: "Animate board artwork" }),
    ).toBeChecked();
    expect(settings.getByText("Interface scale (50–200%)")).toBeVisible();
    expect(
      settings.getByRole("button", { name: "Decrease interface scale" }),
    ).toBeEnabled();
    expect(settings.getByRole("button", { name: "Reset" })).toBeDisabled();
    expect(settings.getByText("100%")).toBeVisible();
    // Snapshot import stays outside the UI settings grouping.
    expect(settings.queryByLabelText("Open snapshot")).toBeNull();
    expect(screen.getByLabelText("Open snapshot")).toBeVisible();
  });
  it("collapses and expands the UI settings card", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("offline")));
    render(<App />);
    const summary = screen.getByText("UI settings");
    const theme = screen.getByLabelText("Theme");
    expect(theme).toBeVisible();
    await userEvent.click(summary);
    expect(theme).not.toBeVisible();
    await userEvent.click(summary);
    expect(theme).toBeVisible();
  });
  it("opens a snapshot and filters the rendered roster", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ status: "ok", emulator: "synthetic" })),
        ),
    );
    render(<App />);
    const file = new File([JSON.stringify(fixture)], "state.json", {
      type: "application/json",
    });
    Object.defineProperty(file, "text", {
      value: () => Promise.resolve(JSON.stringify(fixture)),
    });
    await userEvent.upload(screen.getByLabelText("Open snapshot"), file);
    await waitFor(() =>
      expect(screen.getByText("Snapshot · read only")).toBeVisible(),
    );
    await userEvent.type(screen.getByLabelText("Filter units"), "Player 2");
    expect(document.querySelectorAll("#roster button")).toHaveLength(1);
    expect(
      screen.getByRole("button", { name: "Export snapshot" }),
    ).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "Load matching screenshot" }),
    ).toBeDisabled();
  });

  it("shows unnamed native computer seats without an unknown-player label", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ status: "ok", emulator: "synthetic" })),
        ),
    );
    const mixed = structuredClone(snapshot);
    mixed.summary.configuration.players[1].control = "computer";
    // Computer seats never join, so they carry no display name.
    const seat = mixed.summary.slots.find((entry) => entry.slot === "slot_2");
    if (seat) seat.display_name = null;
    render(<App />);
    const file = new File([JSON.stringify(mixed)], "state.json", {
      type: "application/json",
    });
    Object.defineProperty(file, "text", {
      value: () => Promise.resolve(JSON.stringify(mixed)),
    });
    await userEvent.upload(screen.getByLabelText("Open snapshot"), file);
    await waitFor(() =>
      expect(screen.getByText("Snapshot · read only")).toBeVisible(),
    );
    // Both the player HUD and the players panel label the computer seat.
    expect(screen.getAllByText("Player 2 · Computer")).toHaveLength(2);
    expect(screen.queryByText(/Unknown player/)).toBeNull();
  });

  it("shows the private run directory under match details when reported", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ status: "ok", emulator: "synthetic" })),
        ),
    );
    const runDirectory = "/home/player/.local/state/aw2-lab/play/2026";
    const withRunDirectory = { ...fixture, run_directory: runDirectory };
    render(<App />);
    expect(screen.queryByLabelText("Private run directory")).toBeNull();
    const file = new File([JSON.stringify(withRunDirectory)], "state.json", {
      type: "application/json",
    });
    Object.defineProperty(file, "text", {
      value: () => Promise.resolve(JSON.stringify(withRunDirectory)),
    });
    await userEvent.upload(screen.getByLabelText("Open snapshot"), file);
    await waitFor(() =>
      expect(screen.getByText("Snapshot · read only")).toBeVisible(),
    );
    expect(screen.getByLabelText("Private run directory")).toHaveTextContent(
      `Run directory: ${runDirectory}`,
    );
  });

  it("shows the run directory in the post-match summary only when reported", () => {
    const { rerender } = render(
      <PostMatchSummary snapshot={snapshot} yourSlot={1} />,
    );
    expect(screen.queryByText("Run directory")).toBeNull();
    const finished = structuredClone(snapshot);
    finished.run_directory = "/tmp/aw2-run";
    rerender(<PostMatchSummary snapshot={finished} yourSlot={1} />);
    expect(screen.getByText("Run directory")).toBeVisible();
    expect(screen.getByText("/tmp/aw2-run")).toBeVisible();
  });

  it("marks native computer seats in the post-match summary", () => {
    const mixed = structuredClone(snapshot);
    mixed.summary.configuration.players[1].control = "computer";
    // Computer seats never join, so they carry no display name.
    const seat = mixed.summary.slots.find((entry) => entry.slot === "slot_2");
    if (seat) seat.display_name = null;
    render(<PostMatchSummary snapshot={mixed} yourSlot={1} />);
    expect(screen.getByText("Player 2 · Computer")).toBeVisible();
    expect(screen.getByText("Player 1 · one · You")).toBeVisible();
    expect(screen.queryByText(/Unknown player/)).toBeNull();
  });

  it("shows AI inference costs in the post-match summary", () => {
    const { rerender } = render(
      <PostMatchSummary snapshot={snapshot} yourSlot={1} />,
    );
    expect(screen.queryByText("AI inference costs")).toBeNull();
    rerender(
      <PostMatchSummary
        snapshot={snapshot}
        yourSlot={1}
        aiCosts={{
          players: [
            {
              slot: "slot_2",
              cost: { usd: "0.02", reported: true, incomplete: true },
            },
          ],
          total: { usd: "0.02", reported: true, incomplete: true },
        }}
      />,
    );
    expect(screen.getByText("AI inference costs")).toBeVisible();
    expect(screen.getByText("Player 2 (estimated USD)")).toBeVisible();
    expect(
      screen.getByText("Match total across AI slots (estimated USD)"),
    ).toBeVisible();
    expect(screen.getAllByText("$0.020000 (partial)")).toHaveLength(2);
  });

  it("shows AI thinking levels in the post-match summary", () => {
    const aiCosts = {
      players: [
        {
          slot: "slot_2" as const,
          cost: { usd: "0.02", reported: true, incomplete: false },
        },
        {
          slot: "slot_3" as const,
          cost: { usd: "0.01", reported: true, incomplete: false },
        },
      ],
      total: { usd: "0.03", reported: true, incomplete: false },
    };
    const { rerender } = render(
      <PostMatchSummary
        snapshot={snapshot}
        yourSlot={1}
        aiCosts={aiCosts}
        aiPlayers={[
          { slot: "slot_2", model: "gpt-5", thinking: "medium" },
          { slot: "slot_3", model: "claude", thinking: null },
        ]}
      />,
    );
    expect(screen.getByText("· Thinking: medium")).toBeVisible();
    expect(screen.getByText("· Thinking: Unavailable")).toBeVisible();
    rerender(
      <PostMatchSummary snapshot={snapshot} yourSlot={1} aiCosts={aiCosts} />,
    );
    expect(screen.queryByText(/Thinking:/)).toBeNull();
  });

  it("shows ongoing capture on the board and in the property inspector", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ status: "ok", emulator: "synthetic" })),
        ),
    );
    render(<App />);
    const inspector = document.querySelector("#inspector");
    const progress = () =>
      screen.queryByRole("progressbar", { name: "Capture progress" });
    const tile = () => screen.getByRole("button", { name: /\(0, 0\)/ });

    async function loadCaptureState(
      capturePoints: number,
      activeSlot: number,
      owner: number,
      unitMoved = false,
    ) {
      const copy = structuredClone(snapshot);
      const observedBattle = copy.observation!.game_state.battle.value!;
      observedBattle.active_player_slot = activeSlot;
      observedBattle.units[0].capture_points = capturePoints;
      observedBattle.units[0].x = unitMoved ? 1 : 0;
      observedBattle.properties[0].owner_slot = owner;
      observedBattle.map.tiles[0].owner_slot = owner;
      const contents = JSON.stringify(copy);
      const file = new File([contents], "state.json", {
        type: "application/json",
      });
      Object.defineProperty(file, "text", {
        value: () => Promise.resolve(contents),
      });
      await userEvent.upload(screen.getByLabelText("Open snapshot"), file);
      await screen.findByText("Snapshot · read only");
    }

    await loadCaptureState(10, 1, 0);
    expect(tile()).toHaveAccessibleName(
      /Capture in progress, 10 points remaining/,
    );
    expect(tile()).toHaveTextContent("⚑");
    expect(progress()).not.toBeInTheDocument();
    await userEvent.click(tile());
    expect(inspector).toContainElement(progress());
    expect(progress()).toHaveAttribute("value", "10");
    expect(screen.getByText("10 points remaining")).toBeVisible();

    await loadCaptureState(10, 2, 0);
    await userEvent.click(tile());
    expect(tile()).toHaveTextContent("⚑");
    expect(progress()).toHaveAttribute("value", "10");
    await loadCaptureState(16, 1, 0);
    await userEvent.click(tile());
    expect(tile()).toHaveAccessibleName(
      /Capture in progress, 4 points remaining/,
    );
    expect(progress()).toHaveAttribute("value", "16");
    expect(screen.getByText("4 points remaining")).toBeVisible();

    await loadCaptureState(16, 1, 1);
    await userEvent.click(tile());
    expect(tile()).not.toHaveTextContent("⚑");
    expect(progress()).not.toBeInTheDocument();
    await loadCaptureState(16, 1, 0, true);
    await userEvent.click(tile());
    expect(tile()).not.toHaveTextContent("⚑");
    expect(progress()).not.toBeInTheDocument();
    await loadCaptureState(0, 1, 0);
    await userEvent.click(tile());
    expect(tile()).not.toHaveTextContent("⚑");
    expect(progress()).not.toBeInTheDocument();
  });
});

it.each([3, 4] as const)(
  "allows player slot %s to act with its own units",
  (slot) => {
    const selected = structuredClone(snapshot);
    const selectedBattle = selected.observation!.game_state.battle.value!;
    selectedBattle.active_player_slot = slot;
    selectedBattle.units[0].army_slot = slot;
    selectedBattle.units[0].used_this_turn = false;
    selectedBattle.units[0].embarked = false;
    selectedBattle.players = [1, 2, 3, 4].map((number) => ({
      ...selectedBattle.players[0],
      slot: number,
      team_id: number === 2 ? 1 : 0,
    }));
    const view: ViewState = {
      ...new MatchSession().getSnapshot(),
      snapshot: selected,
      connected: true,
      ready: true,
      identity: {
        contract_version: 1,
        role: "player",
        player_slot: slot === 3 ? "slot_3" : "slot_4",
        match_id: selected.summary.match_id,
      },
    };
    function Harness() {
      const model = useGameplay(view, vi.fn());
      return (
        <div data-testid="multiplayer">
          {JSON.stringify({
            ready: model.ready,
            ownsUnit: model.units.some(({ unit }) => unit.army_slot === slot),
            alliedTarget: model.targets.some((unit) => unit.army_slot === 1),
          })}
        </div>
      );
    }
    render(<Harness />);
    expect(screen.getByTestId("multiplayer")).toHaveTextContent('"ready":true');
    expect(screen.getByTestId("multiplayer")).toHaveTextContent(
      '"ownsUnit":true',
    );
    expect(screen.getByTestId("multiplayer")).toHaveTextContent(
      '"alliedTarget":false',
    );
  },
);

it("shows game-style funds and charge with honest unknown threshold fallback", () => {
  const state = structuredClone(battle);
  state.players[0].power_meter = {
    status: "available",
    value: 30000,
    reasons: [],
  };
  state.players[0].power_use_counter = {
    status: "available",
    value: 0,
    reasons: [],
  };
  state.players[1].co_id = 18;
  render(<PlayerHud battle={state} yourSlot={1} />);
  expect(
    screen.getByRole("progressbar", { name: "Andy CO power charge" }),
  ).toHaveAttribute("aria-valuemax", "54000");
  expect(screen.getByRole("progressbar")).toHaveAttribute(
    "aria-valuenow",
    "30000",
  );
  expect(screen.getByText("Power ready")).toBeVisible();
  expect(screen.getByText(/Charge threshold unavailable/)).toBeVisible();
  expect(screen.getAllByText("FUNDS")).toHaveLength(2);
});

it("marks native computer seats in the player HUD", () => {
  const state = structuredClone(battle);
  render(
    <PlayerHud battle={state} yourSlot={1} computerSeats={new Set([2])} />,
  );
  expect(screen.getByText("Player 2 · Computer")).toBeVisible();
  expect(screen.getByText("Player 1 · You")).toBeVisible();
});

it("shows a two-passenger cargo badge and accessible count on a loaded Lander", () => {
  const state = structuredClone(battle);
  state.units[0].unit_type = 23;
  state.units[0].cargo_references = [2, 3];
  state.units.push(
    ...[2, 3].map((reference) => ({
      ...state.units[0],
      reference,
      unit_slot: reference,
      unit_type: 1,
      embarked: true,
      cargo_references: [],
    })),
  );
  render(<Board battle={state} selected={null} select={vi.fn()} />);
  expect(screen.getByText("C2")).toBeVisible();
  expect(
    screen.getByRole("button", {
      name: /loaded transport, 2 passengers aboard/,
    }),
  ).toBeInTheDocument();
});

it("flashes a low-ammo badge on the unit tile and names it for screen readers", () => {
  const state = structuredClone(battle);
  state.units[0].unit_type = 5;
  state.units[0].ammo = 4;
  render(
    <Board battle={state} selected={null} select={vi.fn()} yourSlot={1} />,
  );
  const tile = screen.getByRole("button", { name: /low ammo, 4 of 9/ });
  expect(tile.querySelector(".ammo-warning")?.textContent).toBe("▮4");
  expect(tile).toHaveAttribute("data-low-ammo", "4/9");
  expect(tile.querySelector(".ammo-warning")).toHaveAttribute(
    "aria-hidden",
    "true",
  );
});

it("keeps an empty primary weapon distinguishable from a merely low one", () => {
  const state = structuredClone(battle);
  state.units[0].unit_type = 10; // Artillery has no unlimited secondary weapon.
  state.units[0].ammo = 0;
  render(
    <Board battle={state} selected={null} select={vi.fn()} yourSlot={1} />,
  );
  const tile = screen.getByRole("button", {
    name: /out of ammunition, 0 of 9/,
  });
  expect(tile.querySelector(".ammo-warning")?.textContent).toBe("▯0");
  expect(tile.querySelector(".ammo-warning")).toHaveAttribute(
    "data-ammo-empty",
  );
});

it("shows no ammo badge for full ammunition or units with no ammunition pool", () => {
  const state = structuredClone(battle);
  state.units[0].unit_type = 5;
  state.units[0].ammo = 9;
  state.units[1].unit_type = 1; // Infantry: ammo capacity 0, ammo always 0.
  state.units[1].ammo = 0;
  render(
    <Board battle={state} selected={null} select={vi.fn()} yourSlot={1} />,
  );
  expect(document.querySelectorAll(".ammo-warning")).toHaveLength(0);
});

it("hides enemy ammo badges while fog is on and keeps the viewer's own", () => {
  const state = structuredClone(battle);
  state.fog_enabled = { status: "available", value: true, reasons: [] };
  state.units[0].unit_type = 5;
  state.units[0].ammo = 2;
  state.units[1].unit_type = 5;
  state.units[1].ammo = 2;
  render(
    <Board battle={state} selected={null} select={vi.fn()} yourSlot={1} />,
  );
  const badges = document.querySelectorAll(".ammo-warning");
  expect(badges).toHaveLength(1);
  expect(badges[0].closest(".tile")).toHaveAttribute("data-your-unit", "true");
  expect(
    screen.getByRole("button", { name: /low ammo, 2 of 9/ }),
  ).toBeInTheDocument();
});

it("annotates the inspector with low or empty ammunition", () => {
  const inspected = structuredClone(battle);
  inspected.units[0].unit_type = 5;
  inspected.units[0].ammo = 4;
  render(
    <UnitInspector
      unit={inspected.units[0]}
      snapshot={snapshot}
      viewerSlot={1}
    />,
  );
  expect(screen.getByText("4/9 · low")).toBeInTheDocument();
});

it("renders an accessible damage estimate and explains unavailable observations", () => {
  const previewBattle = structuredClone(battle);
  const [attacker, defender] = previewBattle.units;
  defender.y = 0;
  const rendered = render(
    <DamagePreview
      battle={previewBattle}
      attacker={attacker}
      defender={defender}
      path={[]}
    />,
  );
  expect(screen.getByRole("status")).toHaveTextContent("Estimated damage: 49%");
  previewBattle.players[0].attack_bonus = {
    status: "unknown",
    value: null,
    reasons: ["not observed"],
  };
  rendered.rerender(
    <DamagePreview
      battle={previewBattle}
      attacker={attacker}
      defender={defender}
      path={[]}
    />,
  );
  expect(screen.getByRole("status")).toHaveTextContent(
    "Damage estimate unavailable",
  );
});

describe("board turn heading", () => {
  it.each([
    [1, 1, "live", "Your turn", true],
    [2, 2, "live", "Your turn", true],
    [2, 1, "live", "Player 2’s turn", false],
    [1, null, "live", "Player 1’s turn", false],
    [1, 1, "snapshot", "Player 1’s turn", false],
    [1, 1, "unavailable", "Turn unavailable", false],
    [99, 1, "live", "Turn unavailable", false],
  ] as const)(
    "labels slot %s for viewer %s in %s mode",
    (active, yourSlot, mode, title, own) => {
      const observed = structuredClone(battle);
      observed.active_player_slot = active;
      render(<BoardTurn battle={observed} yourSlot={yourSlot} mode={mode} />);
      const heading = screen.getByRole("heading", { name: new RegExp(title) });
      expect(heading.hasAttribute("data-your-turn")).toBe(own);
      if (mode === "snapshot")
        expect(heading).toHaveTextContent("Snapshot · read only");
      if (mode === "live" && active === 2 && yourSlot === 1)
        expect(heading).toHaveTextContent("Not your turn");
      if (yourSlot === null)
        expect(heading).not.toHaveTextContent("Not your turn");
    },
  );
  it("uses a neutral heading without battle observations", () => {
    render(<BoardTurn battle={null} yourSlot={1} mode="live" />);
    expect(screen.getByRole("heading")).toHaveTextContent("Turn unavailable");
    expect(screen.getByRole("heading")).not.toHaveAttribute("data-your-turn");
  });
  it("does not advertise a playable turn after the match finishes", () => {
    render(<BoardTurn battle={battle} yourSlot={1} mode="live" finished />);
    expect(screen.getByRole("heading")).toHaveTextContent("Match finished");
    expect(screen.getByRole("heading")).not.toHaveAttribute("data-your-turn");
  });
});

it("shows committed low fuel alongside ammunition with an accessible name", () => {
  const state = structuredClone(battle);
  state.units[0].unit_type = 5;
  state.units[0].fuel = 34;
  state.units[0].ammo = 4;
  render(
    <Board battle={state} selected={null} select={vi.fn()} yourSlot={1} />,
  );
  const tile = screen.getByRole("button", { name: /low fuel, 34 of 70/ });
  expect(tile).toHaveAttribute("data-low-fuel", "34/70");
  expect(tile.querySelector(".fuel-warning")).toHaveTextContent("F34");
  expect(tile.querySelector(".ammo-warning")).toBeInTheDocument();
});
