import { useState } from "react";
import { HistoryChart } from "./HistoryChart";
import type { Cost, TournamentRuntime as Runtime } from "./types";

function duration(seconds: number): string {
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  if (seconds < 3600)
    return `${Math.floor(seconds / 60)}m ${Math.floor(seconds % 60)}s`;
  return `${Math.floor(seconds / 3600)}h ${Math.floor(seconds / 60) % 60}m`;
}

function costLabel(cost: Cost): string {
  if (!cost.reported) return "Unavailable";
  const amount = Number(cost.usd);
  const dollars =
    amount > 0 && amount < 0.000001 ? "<$0.000001" : `$${amount.toFixed(6)}`;
  return `${dollars}${cost.incomplete ? " (partial)" : ""}`;
}

function costTick(value: number): string {
  return `$${Number(value.toPrecision(2))}`;
}

function minutesTick(value: number): string {
  return `${Number((value / 60).toPrecision(2))}m`;
}

function coverage(costed: number, responses: number): string {
  return responses ? `${costed} of ${responses}` : "Unavailable";
}

function statusLabel(status: string): string {
  return status.charAt(0).toUpperCase() + status.slice(1).replaceAll("_", " ");
}

function TurnTimings({ runtime }: { runtime: Runtime }) {
  const models = runtime.models.filter((row) => row.turns > 0);
  const responses = models.reduce((count, row) => count + row.responses, 0);
  const costed = models.reduce((count, row) => count + row.costed_responses, 0);
  return (
    <div className="analysis-results">
      <h3 id="timing-heading">AI turn timing and cost coverage</h3>
      <p className="muted">
        Cost reported for{" "}
        {responses
          ? `${coverage(costed, responses)} recorded assistant responses.`
          : "no recorded assistant responses."}
      </p>
      {runtime.attempts_without_timing > 0 && (
        <p className="muted">
          Attempts without timing or response counts ·{" "}
          {runtime.attempts_without_timing}
        </p>
      )}
      {models.length ? (
        <>
          <p className="muted">
            Times are averages per timed turn, including retries and interrupted
            turns.
          </p>
          <div
            className="games-panel"
            role="region"
            tabIndex={0}
            aria-labelledby="timing-heading"
          >
            <table className="turn-timing-table">
              <thead>
                <tr>
                  {[
                    "Model",
                    "Timed turns",
                    "Total",
                    "Pi startup",
                    "Inference",
                    "Tools",
                    "State check",
                    "Other",
                    "Cost reported",
                  ].map((label) => (
                    <th scope="col" key={label}>
                      {label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {models.map((row) => (
                  <tr key={row.model_id}>
                    <th scope="row">{row.model_id}</th>
                    <td>{row.turns}</td>
                    {[
                      row.seconds,
                      row.pi_startup,
                      row.model,
                      row.tools,
                      row.state_check,
                      row.pi_other + row.launcher,
                    ].map((seconds, index) => (
                      <td key={index}>{(seconds / row.turns).toFixed(2)}s</td>
                    ))}
                    <td>{coverage(row.costed_responses, row.responses)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      ) : (
        <p className="muted">No timed AI turns recorded.</p>
      )}
    </div>
  );
}

export function TournamentRuntime({ runtime }: { runtime: Runtime }) {
  const [inspected, setInspected] = useState<number | null>(null);
  const { attempts, unscored_costs: unscored } = runtime;
  const selected = Math.min(inspected ?? attempts.length, attempts.length);
  const attempt = attempts[selected - 1];
  const latest = attempts.at(-1);
  const costs = [
    0,
    ...attempts.map(({ cumulative_cost: cost }) =>
      cost.reported ? Number(cost.usd) : null,
    ),
  ];
  const times = [
    0,
    ...attempts.map(({ cumulative_seconds }) => cumulative_seconds),
  ];
  const selection = attempt
    ? `${attempt.game_id} · attempt ${attempt.number}`
    : "Before the first attempt";
  return (
    <details className="panel tournament-analysis">
      <summary>Cost and runtime</summary>
      {latest ? (
        <>
          <p className="muted">
            Elapsed attempt time excludes pauses between attempts. Partial
            totals show the recorded amounts.
          </p>
          <div className="runtime-charts">
            <div>
              <h3>Cumulative estimated spend</h3>
              {latest.cumulative_cost.reported ? (
                <HistoryChart
                  series={[costs]}
                  selected={selected}
                  axis="Game attempts"
                  label="Cumulative estimated spend by game attempt"
                  fromZero
                  format={costTick}
                />
              ) : (
                <p className="muted">No estimated costs reported.</p>
              )}
            </div>
            <div>
              <h3>Cumulative elapsed attempt time</h3>
              {latest.cumulative_seconds !== null ? (
                <HistoryChart
                  series={[times]}
                  selected={selected}
                  axis="Game attempts"
                  label="Cumulative elapsed time by game attempt"
                  fromZero
                  format={minutesTick}
                />
              ) : (
                <p className="muted">No attempt durations recorded.</p>
              )}
            </div>
          </div>
          <label>
            Game attempt{" "}
            <input
              type="range"
              min={0}
              max={attempts.length}
              value={selected}
              aria-valuetext={selection}
              onChange={(event) =>
                setInspected(
                  event.target.valueAsNumber === attempts.length
                    ? null
                    : event.target.valueAsNumber,
                )
              }
            />
          </label>
          <p>
            {selection}
            {attempt && ` · ${statusLabel(attempt.status)}`}
          </p>
          {attempt && (
            <div className="elo-readout">
              <span>
                Attempt · {costLabel(attempt.cost)} ·{" "}
                {attempt.seconds === null
                  ? "Duration unavailable"
                  : duration(attempt.seconds)}
              </span>
              <span>
                Cumulative · {costLabel(attempt.cumulative_cost)} ·{" "}
                {attempt.cumulative_seconds === null
                  ? "Duration unavailable"
                  : `${duration(attempt.cumulative_seconds)}${attempt.runtime_partial ? " (partial)" : ""}`}
              </span>
            </div>
          )}
          <div className="analysis-results">
            <h3>Spend on failed, timed-out, and interrupted attempts</h3>
            {unscored.length ? (
              <table>
                <thead>
                  <tr>
                    <th scope="col">Status</th>
                    <th scope="col">Attempts</th>
                    <th scope="col">Estimated cost</th>
                  </tr>
                </thead>
                <tbody>
                  {unscored.map((row) => (
                    <tr key={row.status}>
                      <th scope="row">{statusLabel(row.status)}</th>
                      <td>{row.attempts}</td>
                      <td>{costLabel(row.cost)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : (
              <p className="muted">No attempts ended in these statuses.</p>
            )}
          </div>
          <TurnTimings runtime={runtime} />
        </>
      ) : (
        <p className="muted">No game attempts recorded.</p>
      )}
    </details>
  );
}
