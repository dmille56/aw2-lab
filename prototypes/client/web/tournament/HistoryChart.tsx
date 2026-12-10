import { useEffect, useRef } from "react";

const colors = ["#d8ed9e", "#8bcafd"];

type ChartProps = {
  series: (number | null)[][];
  selected: number;
  axis: string;
  label: string;
  fromZero?: boolean;
  format?: (value: number) => string;
};

function drawChart(
  canvas: HTMLCanvasElement,
  { series, selected, axis, fromZero, format = String }: ChartProps,
) {
  const { width, height } = canvas.getBoundingClientRect();
  if (width < 100 || !height) return;
  const context = canvas.getContext("2d");
  if (!context) return;
  const scale = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  context.scale(scale, scale);
  const left = fromZero ? 64 : 48;
  const top = 15;
  const bottom = height - 34;
  const right = width - 17;
  const scores = series.flat().filter((score) => score !== null);
  const low = Math.min(...scores);
  const high = Math.max(...scores);
  const middle = (low + high) / 2;
  const step = Math.max(10, Math.ceil((high - low) / 60) * 10);
  const baseline = Math.round(middle / step) * step;
  const min = fromZero ? 0 : baseline - 4 * step;
  const max = fromZero ? high || 1 : baseline + 4 * step;
  const games = series[0].length - 1;
  const x = (game: number) =>
    left + (game / Math.max(1, games)) * (right - left);
  const y = (elo: number) =>
    bottom - ((elo - min) / (max - min)) * (bottom - top);

  context.font = "12px system-ui";
  context.textBaseline = "middle";
  context.textAlign = "right";
  for (let index = 0; index <= 4; index++) {
    const tick = min + ((max - min) * index) / 4;
    context.beginPath();
    context.strokeStyle = "#303c4a";
    context.moveTo(left, y(tick));
    context.lineTo(right, y(tick));
    context.stroke();
    context.fillStyle = "#adbaca";
    context.fillText(format(tick), left - 8, y(tick));
  }
  context.textAlign = "center";
  for (const tick of new Set([0, Math.round(games / 2), games])) {
    context.fillText(String(tick), x(tick), bottom + 14);
  }
  context.fillText(axis, (left + right) / 2, height - 6);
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
    scores.forEach((value, offset) => {
      if (value === null) return;
      const previous = scores[offset - 1];
      if (previous === null || previous === undefined) {
        context.moveTo(x(offset), y(value));
      } else {
        context.lineTo(x(offset), y(previous));
        context.lineTo(x(offset), y(value));
      }
    });
    context.stroke();
    const current = scores[selected];
    if (current === null) return;
    context.beginPath();
    context.arc(x(selected), y(current), index === 0 ? 5 : 3, 0, 2 * Math.PI);
    context.fill();
  });
}

export function HistoryChart(props: ChartProps) {
  const canvas = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const element = canvas.current;
    if (!element) return;
    const paint = () => drawChart(element, props);
    const observer = new ResizeObserver(paint);
    observer.observe(element);
    paint();
    return () => observer.disconnect();
  }, [props]);
  return (
    <canvas
      className="history-chart"
      ref={canvas}
      role="img"
      aria-label={props.label}
    />
  );
}
