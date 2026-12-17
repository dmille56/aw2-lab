import { useEffect, useRef, useState } from "react";
import "./ReplayControls.css";
import { actionLabel } from "./action_labels";
import type { GameplayAction } from "./command_input";
import type { components } from "./generated/api";
import validateReplayThinking from "./generated/validate-replay-thinking.js";
import { MATCH_ID, validateState, type StateResponse } from "./state";

type ReplayStep = {
  label: string;
  revision: number;
  has_board: boolean;
  turn_boundary: boolean;
  turn?: {
    day: number | null;
    player: number | null;
    finished: boolean;
    has_thinking_log?: boolean;
  } | null;
  status: string | null;
  action: GameplayAction | null;
  player_slot: string | null;
  error: string | null;
  action_thinking_id?: string | null;
};

type Timeline = {
  contract_version: 1;
  match_id: string;
  steps: ReplayStep[];
  warnings: string[];
  ai_usage?: ReplayAIUsage | null;
};

type ReplayAIUsage = {
  players: {
    slot: components["schemas"]["PlayerSlot"];
    models: string[];
    configured_model: boolean;
    estimated_cost: string | null;
    thinking?: string | null;
  }[];
  estimated_cost: string | null;
};

export function ReplayAIUsagePanel({
  usage,
  heading = "AI models and inference costs",
}: {
  usage: ReplayAIUsage;
  heading?: string;
}) {
  return (
    <section
      className="card replay-ai-usage"
      aria-labelledby="replay-ai-heading"
    >
      <h2 id="replay-ai-heading">{heading}</h2>
      {usage.estimated_cost && (
        <p className="replay-ai-total">
          <span>Match total (estimated USD)</span>
          <strong className="replay-ai-amount">{usage.estimated_cost}</strong>
        </p>
      )}
      <ul>
        {usage.players.map((player) => (
          <li
            key={player.slot}
            className="replay-ai-player"
            data-player={player.slot.slice(-1)}
          >
            <h3>Player {player.slot.slice(-1)}</h3>
            {player.models.length > 0 && (
              <div className="replay-ai-models">
                {player.models.map((model, index) => (
                  <span className="replay-ai-model" key={index}>
                    {model}
                  </span>
                ))}
                {player.configured_model && (
                  <span className="replay-ai-label">Configured model</span>
                )}
              </div>
            )}
            {/* The level describes the newest launch; a resumed run may
                have replaced the seat's model or thinking setting. */}
            <p className="replay-ai-cost">
              <span className="replay-ai-label">
                Thinking level (latest launch)
              </span>
              <strong>{player.thinking ?? "Unavailable"}</strong>
            </p>
            {player.estimated_cost && (
              <p className="replay-ai-cost">
                <span className="replay-ai-label">Estimated USD</span>
                <strong className="replay-ai-amount">
                  {player.estimated_cost}
                </strong>
              </p>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}

function actionTitle(step: ReplayStep): string {
  if (step.turn?.finished) return "Match result";
  if (!step.action) return step.label;
  if (step.action.kind === "end_turn" && step.turn_boundary)
    return "Turn start";
  if (step.action.kind === "purchase") return `Buy ${step.action.unit_type}`;
  return actionLabel(step.action);
}

function actionContext(step: ReplayStep): string {
  const action = step.action;
  const tile =
    action && "path" in action
      ? action.path.at(-1)
      : action?.kind === "purchase"
        ? action.property
        : null;
  const unit = action && "unit_id" in action ? `Unit #${action.unit_id}` : "";
  const status =
    step.status && step.status !== "completed"
      ? step.status.replaceAll("_", " ")
      : "";
  return [
    step.turn?.finished && action && actionLabel(action),
    unit,
    tile && `(${tile.x}, ${tile.y})`,
    status,
  ]
    .filter(Boolean)
    .join(" · ");
}

function turnLabel(step: ReplayStep, index: number): string {
  if (step.turn?.finished) return "Match result";
  const day = step.turn?.day;
  const player = step.turn?.player;
  return [
    day !== null && day !== undefined ? `Day ${day}` : `Turn ${index + 1}`,
    player && `Player ${player}`,
  ]
    .filter(Boolean)
    .join(" · ");
}

async function request(
  path: string,
  token: string,
  signal: AbortSignal,
): Promise<unknown> {
  const response = await fetch(path, {
    headers: { Authorization: `Bearer ${token}` },
    cache: "no-store",
    credentials: "omit",
    redirect: "error",
    signal,
  });
  const data: unknown = await response.json();
  if (response.ok) return data;
  if (
    data &&
    typeof data === "object" &&
    "detail" in data &&
    typeof data.detail === "string"
  )
    throw new Error(data.detail);
  throw new Error(`Replay request failed (${response.status}).`);
}

function validateTimeline(value: unknown): Timeline {
  const timeline = value as Partial<Timeline> | null;
  if (
    timeline?.contract_version !== 1 ||
    typeof timeline.match_id !== "string" ||
    !MATCH_ID.test(timeline.match_id) ||
    !Array.isArray(timeline.steps) ||
    timeline.steps.length === 0 ||
    !Array.isArray(timeline.warnings)
  )
    throw new Error("Invalid saved match timeline.");
  return timeline as Timeline;
}

export function useReplay(token: string | null) {
  const [timeline, setTimeline] = useState<Timeline | null>(null);
  const [index, setIndex] = useState(0);
  const [timelineError, setTimelineError] = useState("");
  const [position, setPosition] = useState<{
    revision: number;
    snapshot: StateResponse | null;
    error: string;
  } | null>(null);

  useEffect(() => {
    if (token === null) return;
    const controller = new AbortController();
    void request("/replay/timeline", token, controller.signal)
      .then(validateTimeline)
      .then(setTimeline)
      .catch((error: unknown) => {
        if (!controller.signal.aborted) setTimelineError(String(error));
      });
    return () => controller.abort();
  }, [token]);

  const step = timeline?.steps[index];
  const revision = step?.has_board ? step.revision : null;
  const matchId = timeline?.match_id;
  useEffect(() => {
    if (token === null || revision === null) return;
    const controller = new AbortController();
    void request(`/replay/positions/${revision}`, token, controller.signal)
      .then(validateState)
      .then((snapshot) => {
        if (
          snapshot.summary.revision !== revision ||
          snapshot.summary.match_id !== matchId ||
          !snapshot.settled
        )
          throw new Error("Saved position does not match the timeline.");
        if (!controller.signal.aborted)
          setPosition({ revision, snapshot, error: "" });
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted)
          setPosition({ revision, snapshot: null, error: String(error) });
      });
    return () => controller.abort();
  }, [token, revision, matchId]);

  if (token === null) return null;
  const current = position?.revision === revision ? position : null;
  const loading =
    !timelineError && (!timeline || (revision !== null && !current));
  return {
    token,
    timeline,
    index,
    setIndex,
    snapshot: loading
      ? (position?.snapshot ?? null)
      : (current?.snapshot ?? null),
    error: timelineError || (current?.error ?? ""),
    loading,
  };
}

type ReplayThinking = components["schemas"]["ReplayThinking"];
type LegacyThinkingFields =
  "contract_version" | "blocks" | "truncated" | "unavailable";
type Thinking = Pick<ReplayThinking, LegacyThinkingFields> &
  Partial<ReplayThinking>;

function validateThinking(value: unknown): Thinking {
  if (!validateReplayThinking(value))
    throw new Error("Invalid saved AI log response.");
  return value as Thinking;
}

function AiLogPanel({
  target,
  scope,
  token,
}: {
  target: number | string;
  scope: "turn" | "action";
  token: string;
}) {
  const [open, setOpen] = useState(false);
  const [result, setResult] = useState<{
    target: number | string;
    thinking: Thinking | null;
  } | null>(null);
  const current = result?.target === target ? result : null;
  const loaded = current !== null;

  useEffect(() => {
    if (!open || loaded) return;
    const controller = new AbortController();
    void request(
      `/replay/${scope}s/${target}/thinking`,
      token,
      controller.signal,
    )
      .then(validateThinking)
      .then((thinking) => {
        if (!controller.signal.aborted) setResult({ target, thinking });
      })
      .catch(() => {
        if (!controller.signal.aborted) setResult({ target, thinking: null });
      });
    return () => controller.abort();
  }, [loaded, open, scope, target, token]);

  const thinking = current?.thinking;
  return (
    <details
      className="replay-thinking"
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>AI log for this {scope}</summary>
      {open && (
        <div className="replay-thinking-content" aria-busy={!loaded}>
          {!loaded ? (
            <p role="status">Loading recorded AI output…</p>
          ) : !thinking || thinking.unavailable ? (
            <p role="status">The AI log for this {scope} is unavailable.</p>
          ) : (
            <>
              {thinking.log_truncated && (
                <p>
                  The saved AI log reached its read limit. This view may be
                  incomplete.
                </p>
              )}
              <p>
                <strong>Assistant text</strong>
              </p>
              {thinking.assistant_blocks?.length ? (
                thinking.assistant_blocks.map((block, index) => (
                  <pre key={index}>{block}</pre>
                ))
              ) : (
                <p>No assistant text was found for this {scope}.</p>
              )}
              {thinking.assistant_truncated && (
                <p>The assistant text excerpt reached its size limit.</p>
              )}
              <p>
                <strong>Thinking</strong>
              </p>
              {thinking.blocks.length ? (
                thinking.blocks.map((block, index) => (
                  <pre key={index}>{block}</pre>
                ))
              ) : (
                <p>No thinking was found for this {scope}.</p>
              )}
              {(thinking.thinking_truncated ?? thinking.truncated) && (
                <p>The recorded thinking excerpt reached its size limit.</p>
              )}
            </>
          )}
        </div>
      )}
    </details>
  );
}

export function ReplayControls({
  replay,
}: {
  replay: NonNullable<ReturnType<typeof useReplay>>;
}) {
  const { timeline, index, setIndex } = replay;
  const panel = useRef<HTMLElement>(null);
  const rail = useRef<HTMLOListElement>(null);
  const currentAction = useRef<HTMLButtonElement>(null);
  const steps = timeline?.steps ?? [];
  const turns = steps
    .flatMap((step, i) => (i === 0 || step.turn_boundary ? [i] : []))
    .map((start, i) => ({
      start,
      label: turnLabel(steps[start], i),
      player: steps[start].turn?.player,
    }));
  const next = turns.findIndex((turn) => turn.start > index);
  const turnIndex = next === -1 ? turns.length - 1 : next - 1;
  const turn = turns[turnIndex];
  const previousTurn = turns[turnIndex - 1]?.start;
  const nextTurn = turns[turnIndex + 1]?.start;
  const lastAction = steps.length - 1;

  useEffect(() => {
    const list = rail.current;
    const action = currentAction.current;
    if (!list || !action) return;
    const revealAction = () => {
      const viewport = list.getBoundingClientRect();
      const item = action.getBoundingClientRect();
      if (item.left < viewport.left)
        list.scrollLeft += item.left - viewport.left - 6;
      else if (item.right > viewport.right)
        list.scrollLeft += item.right - viewport.right + 6;
    };
    revealAction();
    const observer = new ResizeObserver(revealAction);
    observer.observe(list);
    return () => observer.disconnect();
  }, [index, timeline]);

  useEffect(() => {
    if (!timeline) return;
    const handleKey = (event: KeyboardEvent) => {
      if (
        event.defaultPrevented ||
        event.altKey ||
        event.ctrlKey ||
        event.metaKey ||
        (event.key !== "ArrowLeft" && event.key !== "ArrowRight")
      )
        return;
      if (
        event.target instanceof HTMLElement &&
        (event.target.closest("input, select, textarea, [contenteditable]") ||
          (event.target !== document.body &&
            !panel.current?.contains(event.target)))
      )
        return;
      const forward = event.key === "ArrowRight";
      const destination = event.shiftKey
        ? forward
          ? nextTurn
          : previousTurn
        : index + (forward ? 1 : -1);
      if (
        destination === undefined ||
        destination < 0 ||
        destination > lastAction
      )
        return;
      event.preventDefault();
      setIndex(destination);
    };
    window.addEventListener("keydown", handleKey);
    return () => window.removeEventListener("keydown", handleKey);
  }, [index, lastAction, nextTurn, previousTurn, setIndex, timeline]);

  if (!timeline || !turn) return null;
  const step = steps[index];
  const stop = nextTurn ?? steps.length;
  const actions = steps.slice(turn.start, stop);
  const rejections = steps.flatMap((entry, i) =>
    entry.status === "rejected" ? [{ entry, i }] : [],
  );
  return (
    <section
      ref={panel}
      className="card replay-panel"
      aria-labelledby="replay-heading"
    >
      <div className="replay-heading">
        <h2 id="replay-heading" tabIndex={-1}>
          Match timeline
        </h2>
        <span className="replay-shortcuts">
          <kbd>←</kbd> <kbd>→</kbd> actions
          <span>
            <kbd>Shift</kbd> + <kbd>←</kbd> <kbd>→</kbd> turns
          </span>
        </span>
      </div>
      {timeline.warnings.map((warning) => (
        <p className="replay-warning" key={warning}>
          {warning}
        </p>
      ))}

      <div className="replay-turn">
        <div
          className="replay-turn-picker"
          data-player={turn.player ?? undefined}
        >
          <button
            type="button"
            aria-label="Previous turn"
            title="Previous turn (Shift + ←)"
            disabled={previousTurn === undefined}
            onClick={() => previousTurn !== undefined && setIndex(previousTurn)}
          >
            <span aria-hidden="true">‹</span>
          </button>
          <label>
            <span>Turn</span>
            <select
              value={turn.start}
              onChange={(event) => setIndex(Number(event.target.value))}
            >
              {turns.map((item) => (
                <option key={item.start} value={item.start}>
                  {item.label}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            aria-label="Next turn"
            title="Next turn (Shift + →)"
            disabled={nextTurn === undefined}
            onClick={() => nextTurn !== undefined && setIndex(nextTurn)}
          >
            <span aria-hidden="true">›</span>
          </button>
        </div>
        {rejections.length > 0 && (
          <select
            className="replay-jump"
            aria-label="Jump to a rejected command"
            value=""
            onChange={(event) => setIndex(Number(event.target.value))}
          >
            <option value="" disabled>
              Rejections ({rejections.length})
            </option>
            {rejections.map(({ entry, i }) => (
              <option key={i} value={i}>
                R{entry.revision} · {actionTitle(entry)}
                {entry.player_slot
                  ? ` · Player ${entry.player_slot.slice(-1)}`
                  : ""}
              </option>
            ))}
          </select>
        )}
      </div>

      <div className="replay-transport">
        <button
          type="button"
          className="replay-action-arrow"
          aria-label="Previous action"
          title="Previous action (←)"
          disabled={index === 0}
          onClick={() => setIndex(index - 1)}
        >
          <span aria-hidden="true">←</span>
        </button>
        <ol
          ref={rail}
          className="replay-actions"
          aria-label="Actions in this turn"
        >
          {actions.map((entry, i) => {
            const stepIndex = turn.start + i;
            const selected = stepIndex === index;
            const detail = actionContext(entry);
            return (
              <li key={stepIndex}>
                <button
                  type="button"
                  ref={selected ? currentAction : null}
                  aria-current={selected ? "step" : undefined}
                  data-rejected={entry.status === "rejected" || undefined}
                  onClick={() => setIndex(stepIndex)}
                >
                  <strong>{actionTitle(entry)}</strong>
                  {detail && <small>{detail}</small>}
                </button>
              </li>
            );
          })}
        </ol>
        <button
          type="button"
          className="replay-action-arrow"
          aria-label="Next action"
          title="Next action (→)"
          disabled={index === lastAction}
          onClick={() => setIndex(index + 1)}
        >
          <span aria-hidden="true">→</span>
        </button>
      </div>

      <div className="replay-footer">
        <p role="status">
          <strong>{actionTitle(step)}</strong>
          <span>
            {index - turn.start + 1} of {actions.length} in turn ·{" "}
            {step.status === "rejected" ? "Targeted revision" : "Revision"}{" "}
            {step.revision}
            {step.has_board ? "" : " · Board unavailable"}
            {replay.loading ? " · Loading board…" : ""}
          </span>
        </p>
        {step.action && (
          <details>
            <summary>Command details</summary>
            <pre>
              {JSON.stringify(
                step.action,
                (key, value: unknown) =>
                  key === "contract_version" ? undefined : value,
                2,
              )}
            </pre>
          </details>
        )}
      </div>
      {step.error && <p className="replay-rejection">{step.error}</p>}
      {step.action_thinking_id && (
        <AiLogPanel
          scope="action"
          target={step.action_thinking_id}
          token={replay.token}
        />
      )}
      {steps[turn.start].turn?.has_thinking_log && (
        <AiLogPanel
          scope="turn"
          target={steps[turn.start].revision}
          token={replay.token}
        />
      )}
    </section>
  );
}
