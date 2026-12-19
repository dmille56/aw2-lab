import { useEffect, useRef, useState } from "react";
import { coName, computerSlots, humanSlot } from "./presentation";
import type { ViewState } from "./session";
import type { BattleState } from "./state";
import { actionLabel } from "./action_labels";
import { activePowerName } from "./co_power";
import "./GameNotifications.css";
export type Notice = {
  id: string;
  title: string;
  message: string;
  kind: "error" | "warning" | "turn" | "power";
};
type PowerNotice = Notice & {
  power: NonNullable<ReturnType<typeof activePowerName>>;
};

// Keep in sync with the power-overlay animation duration in GameNotifications.css.
const POWER_BANNER_DURATION_MS = 6000;

export function GameNotifications({
  view,
  onRefresh,
}: {
  view: ViewState;
  onRefresh?: () => void;
}) {
  const [notices, setNotices] = useState<Notice[]>([]);
  const [powerBanner, setPowerBanner] = useState<PowerNotice[]>([]);
  const enqueueBanners = (banners: PowerNotice[]) =>
    setPowerBanner((previous) => [...previous, ...banners]);
  const powerBaseline = useRef<{
    matchId: string;
    revision: number;
    players: BattleState["players"];
  } | null>(null);
  const seen = useRef(new Set<string>());
  const announced = useRef(new Set<string>());
  const match = useRef(view.snapshot?.summary.match_id);
  const turns = useRef(new Map<string, Set<string>>());
  const turnIdentity = useRef<string | null>(null);
  const battle = view.snapshot?.observation?.game_state.battle.value;
  const playerSlot = humanSlot(view.identity);
  const turnMatchId = view.snapshot?.summary.match_id;
  const playable = view.snapshot?.summary.lifecycle === "playable";
  const day = battle?.day;
  const activePlayer = battle?.active_player_slot;
  useEffect(() => {
    if (
      !view.connected ||
      !view.ready ||
      !turnMatchId ||
      day === undefined ||
      activePlayer === undefined ||
      !playerSlot ||
      !playable
    ) {
      setNotices((previous) => previous.filter((item) => item.kind !== "turn"));
      return;
    }
    const identity = `${turnMatchId}:${playerSlot}`;
    const key = `${identity}:${day}:${activePlayer}`;
    const ownTurn = activePlayer === playerSlot;
    if (turnIdentity.current !== identity) {
      turnIdentity.current = identity;
      setNotices((previous) => previous.filter((item) => item.kind !== "turn"));
    }
    setNotices((previous) =>
      previous.filter(
        (item) => item.kind !== "turn" || (ownTurn && item.id === key),
      ),
    );
    const observed = turns.current.get(identity);
    if (!observed) {
      // The initial connection establishes a baseline, not a new turn event.
      turns.current.set(identity, new Set([key]));
      return;
    }
    if (!ownTurn || observed.has(key)) return;
    observed.add(key);
    if (observed.size > 256) {
      const oldest = observed.values().next().value;
      if (oldest) observed.delete(oldest);
    }
    const notice: Notice = {
      id: key,
      kind: "turn",
      title: "Your turn",
      message: `Day ${day} · Player ${playerSlot}. Choose a unit on the board.`,
    };
    setNotices((previous) =>
      [...previous.filter((item) => item.kind !== "turn"), notice].slice(-4),
    );
  }, [
    view.connected,
    view.ready,
    turnMatchId,
    playable,
    day,
    activePlayer,
    playerSlot,
  ]);

  useEffect(() => {
    const matchId = view.snapshot?.summary.match_id;
    if (match.current !== matchId) {
      match.current = matchId;
      seen.current.clear();
      announced.current.clear();
      setNotices([]);
    }
    const command = view.command;
    if (!command) return;
    const requestId = command.request.request_id;
    if (command.phase === "completed") {
      setNotices((previous) =>
        previous.filter((item) => item.id !== `${requestId}:uncertain`),
      );
      return;
    }
    if (
      !["rejected", "rolled_back", "recovery_required", "uncertain"].includes(
        command.phase,
      )
    )
      return;
    const id = `${requestId}:${command.phase}`;
    if (seen.current.has(id)) return;
    seen.current.add(id);
    const action = actionLabel(command.request.action);
    const reason = command.result?.error?.message || view.error;
    const notice: Notice = {
      id,
      kind: command.phase === "uncertain" ? "warning" : "error",
      title:
        command.phase === "rolled_back"
          ? `${action} was rolled back`
          : command.phase === "recovery_required"
            ? `${action} needs recovery`
            : command.phase === "uncertain"
              ? `${action}: outcome unknown`
              : `${action} could not be executed`,
      message:
        command.phase === "rolled_back"
          ? `Changes were undone. ${reason || "The board has been restored."} Review the action before trying again.`
          : command.phase === "recovery_required"
            ? `${reason || "The game could not restore a safe state."} Ask the match operator to recover the match before continuing.`
            : command.phase === "uncertain"
              ? "The server may have accepted this action. Check its status or use the safe retry in action details."
              : `${reason || "The game rejected this action."} Review your selection and the current board.`,
    };
    setNotices((previous) =>
      [
        ...previous.filter((item) => !item.id.startsWith(requestId + ":")),
        notice,
      ].slice(-4),
    );
  }, [view.command, view.error, view.snapshot?.summary.match_id]);

  const snapshot = view.snapshot;
  useEffect(() => {
    if (!view.connected || !view.ready) {
      powerBaseline.current = null;
      setPowerBanner([]);
      setNotices((previous) =>
        previous.filter((item) => item.kind !== "power"),
      );
      return;
    }
    if (snapshot?.summary.lifecycle !== "playable") {
      // A finished match can still deliver its final power announcement; keep
      // the visible banners and let the display timeout clear them.
      powerBaseline.current = null;
      return;
    }
    const observation = snapshot.observation;
    const battle = observation?.game_state.battle;
    if (
      !snapshot.settled ||
      !observation ||
      battle?.status !== "available" ||
      !battle.value
    )
      return;

    const { match_id: matchId } = snapshot.summary;
    const { revision } = observation;
    const previous = powerBaseline.current;
    powerBaseline.current = {
      matchId,
      revision,
      players: battle.value.players,
    };
    // Connecting to a match with an active power establishes the initial HUD state.
    if (
      !previous ||
      previous.matchId !== matchId ||
      revision <= previous.revision
    )
      return;

    // Computer-seat activations arrive through live power.updated
    // announcements; a persisted active power in a committed snapshot would
    // otherwise announce the same activation twice.
    const computers = computerSlots(snapshot);
    const activations = battle.value.players
      .filter((player) => !computers.has(player.slot))
      .flatMap((player): PowerNotice[] => {
        const power = activePowerName(player.active_power);
        const before = previous.players.find(
          (entry) => entry.slot === player.slot,
        );
        if (!power || !before || before.co_id !== player.co_id) return [];
        // A state read can span both the end of a previous power and a new activation.
        const count = player.power_use_counter;
        const priorCount = before.power_use_counter;
        const usedAgain =
          count.status === "available" &&
          priorCount.status === "available" &&
          count.value !== null &&
          priorCount.value !== null &&
          count.value > priorCount.value;
        if (before.active_power !== 0 && !usedAgain) return [];
        return [
          {
            id: `power:${matchId}:${revision}:${player.slot}`,
            kind: "power",
            title: `${power} activated`,
            message: `${coName(player.co_id)} · Player ${player.slot}`,
            power,
          },
        ];
      });
    if (!activations.length) return;
    enqueueBanners(activations);
    setNotices((items) => [...items, ...activations].slice(-4));
  }, [snapshot, view.connected, view.ready]);

  // Computer seats resolve inside the server's uncommitted window, so their
  // activations arrive as live power.updated announcements rather than diffs.
  useEffect(() => {
    const fresh = view.powerAnnouncements.filter(
      (notice) => !announced.current.has(notice.event_id),
    );
    if (!fresh.length) return;
    for (const notice of fresh) announced.current.add(notice.event_id);
    const banners = fresh.map((notice): PowerNotice => {
      const { announcement } = notice;
      const power =
        announcement.power === "super_power" ? "Super Power" : "CO Power";
      return {
        id: `power:${notice.event_id}`,
        kind: "power",
        title: `${power} activated`,
        message: `${coName(announcement.co_id)} · Player ${announcement.slot.replace(/^slot_/, "")}`,
        power,
      };
    });
    enqueueBanners(banners);
    setNotices((items) => [...items, ...banners].slice(-4));
  }, [view.powerAnnouncements]);

  // Keyed on the front banner so its display window starts when it becomes
  // visible; enqueuing later announcements neither restarts nor shortens it.
  const activeBanner = powerBanner[0];
  useEffect(() => {
    if (!activeBanner) return;
    const timeout = window.setTimeout(
      () => setPowerBanner((previous) => previous.slice(1)),
      POWER_BANNER_DURATION_MS,
    );
    return () => window.clearTimeout(timeout);
  }, [activeBanner]);

  return (
    <>
      {powerBanner.length > 0 && (
        // Each display mounts fresh under its own key, so every announcement
        // runs the full overlay animation starting from its own enqueue time.
        <div
          className="power-activation-overlay"
          aria-hidden="true"
          key={powerBanner[0].id}
        >
          <div
            className="power-activation-banner"
            data-super={powerBanner[0].power === "Super Power"}
          >
            <span>{powerBanner[0].message}</span>
            <strong>{powerBanner[0].power}</strong>
          </div>
        </div>
      )}
      {notices.length > 0 && (
        <section className="game-notifications" aria-label="Notifications">
          {notices.map((notice) => (
            <article
              key={notice.id}
              className={`game-toast toast-${notice.kind}`}
              role={
                notice.kind === "error" || notice.kind === "warning"
                  ? "alert"
                  : "status"
              }
            >
              <div>
                <strong>{notice.title}</strong>
                <p>{notice.message}</p>
                {(notice.kind === "error" || notice.kind === "warning") && (
                  <a href="#command-feedback">Action details and recovery</a>
                )}
                {notice.kind === "error" && onRefresh && (
                  <button type="button" onClick={onRefresh}>
                    Refresh board
                  </button>
                )}
              </div>
              <button
                type="button"
                aria-label={`Dismiss ${notice.title}`}
                onClick={() =>
                  setNotices((previous) =>
                    previous.filter((item) => item.id !== notice.id),
                  )
                }
              >
                ×
              </button>
            </article>
          ))}
        </section>
      )}
    </>
  );
}
