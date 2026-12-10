import { useEffect, useRef, useState } from "react";
import { eloSeries } from "./analysis";
import type { EloUpdate } from "./types";

const colors = ["#d8ed9e", "#8bcafd"];

function drawChart(
  canvas: HTMLCanvasElement,
  series: number[][],
  selected: number,
) {
  const { width, height } = canvas.getBoundingClientRect();
  if (width < 100 || !height) return;
  const context = canvas.getContext("2d");
  if (!context) return;
  const scale = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  context.scale(scale, scale);
  const left = 48;
  const top = 15;
  const bottom = height - 34;
  const right = width - 17;
  const scores = series.flat();
  const low = Math.min(...scores);
  const high = Math.max(...scores);
  const middle = (low + high) / 2;
  const step = Math.max(10, Math.ceil((high - low) / 60) * 10);
  const baseline = Math.round(middle / step) * step;
  const min = baseline - 4 * step;
  const max = baseline + 4 * step;
  const games = series[0].length - 1;
  const x = (game: number) =>
    left + (game / Math.max(1, games)) * (right - left);
  const y = (elo: number) =>
    bottom - ((elo - min) / (max - min)) * (bottom - top);

  context.font = "12px system-ui";
  context.textBaseline = "middle";
  context.textAlign = "right";
  for (const tick of [
    min,
    baseline - 2 * step,
    baseline,
    baseline + 2 * step,
    max,
  ]) {
    context.beginPath();
    context.strokeStyle = "#303c4a";
    context.moveTo(left, y(tick));
    context.lineTo(right, y(tick));
    context.stroke();
    context.fillStyle = "#adbaca";
    context.fillText(String(tick), left - 8, y(tick));
  }
  context.textAlign = "center";
  for (const tick of new Set([0, Math.round(games / 2), games])) {
    context.fillText(String(tick), x(tick), bottom + 14);
  }
  context.fillText("Completed games", (left + right) / 2, height - 6);
  context.beginPath();
  context.strokeStyle = "#7b899a";
  context.moveTo(x(selected), top);
  context.lineTo(x(selected), bottom);
  context.stroke();

  series.forEach((scores, index) => {
    const color = colors[index];
    context.strokeStyle = color;
    context.fillStyle = color;
    context.lineWidth = 2;
    context.setLineDash(index === 1 ? [6, 4] : []);
    context.beginPath();
    context.moveTo(x(0), y(scores[0]));
    scores.slice(1).forEach((value, offset) => {
      context.lineTo(x(offset + 1), y(scores[offset]));
      context.lineTo(x(offset + 1), y(value));
    });
    context.stroke();
    context.beginPath();
    context.arc(
      x(selected),
      y(scores[selected]),
      index === 0 ? 5 : 3,
      0,
      2 * Math.PI,
    );
    context.fill();
  });
}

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
  const canvas = useRef<HTMLCanvasElement>(null);
  const selected = Math.min(inspected ?? history.length, history.length);
  const models =
    comparison && comparison !== primary ? [primary, comparison] : [primary];
  const series = models.map((model) => eloSeries(model, initial, history));

  useEffect(() => {
    const element = canvas.current;
    if (!element) return;
    const paint = () => drawChart(element, series, selected);
    const observer = new ResizeObserver(paint);
    observer.observe(element);
    paint();
    return () => observer.disconnect();
  }, [series, selected]);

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
          <canvas
            ref={canvas}
            role="img"
            aria-label="Elo step chart. Use the completed game slider to inspect values."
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
