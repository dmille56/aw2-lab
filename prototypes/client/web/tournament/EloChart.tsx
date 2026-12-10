import { useState } from "react";
import { HistoryChart } from "./HistoryChart";
import { eloSeries } from "./analysis";
import type { EloUpdate } from "./types";

export function EloChart({
  roster,
  initial,
  history,
}: {
  roster: string[];
  initial: number;
  history: EloUpdate[];
}) {
  const [primary, setPrimary] = useState(roster[0]);
  const [comparison, setComparison] = useState(roster[1]);
  const [inspected, setInspected] = useState<number | null>(null);
  const selected = Math.min(inspected ?? history.length, history.length);
  const models =
    comparison && comparison !== primary ? [primary, comparison] : [primary];
  const series = models.map((model) => eloSeries(model, initial, history));

  return (
    <div className="elo-history">
      <h3>Elo history</h3>
      <p className="muted">Tournament-wide Elo after each completed game.</p>
      {history.length === 0 ? (
        <p className="muted">No games completed yet.</p>
      ) : (
        <>
          <div className="filters">
            <label>
              Model{" "}
              <select
                value={primary}
                onChange={(event) => setPrimary(event.target.value)}
              >
                {roster.map((model) => (
                  <option key={model}>{model}</option>
                ))}
              </select>
            </label>
            <label>
              Compare with{" "}
              <select
                value={comparison === primary ? "" : comparison}
                onChange={(event) => setComparison(event.target.value)}
              >
                <option value="">No comparison</option>
                {roster
                  .filter((model) => model !== primary)
                  .map((model) => (
                    <option key={model}>{model}</option>
                  ))}
              </select>
            </label>
          </div>
          <HistoryChart
            series={series}
            selected={selected}
            axis="Completed games"
            label="Elo step chart. Use the completed game slider to inspect values."
          />
          <label>
            Completed game{" "}
            <input
              type="range"
              min={0}
              max={history.length}
              value={selected}
              onChange={(event) =>
                setInspected(
                  event.target.valueAsNumber === history.length
                    ? null
                    : event.target.valueAsNumber,
                )
              }
            />
          </label>
          <div className="elo-readout">
            <span>
              {selected
                ? `After game ${selected} · ${history[selected - 1].game_id}`
                : "Before the first game"}
            </span>
            {models.map((model, index) => (
              <span className={`elo-series-${index}`} key={model}>
                {model} · {Math.round(series[index][selected])} Elo
              </span>
            ))}
          </div>
        </>
      )}
    </div>
  );
}
