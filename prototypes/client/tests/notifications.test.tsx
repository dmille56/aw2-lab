import { afterEach, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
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
afterEach(cleanup);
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

it("shows computer-seat power announcements once across rerenders", () => {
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
