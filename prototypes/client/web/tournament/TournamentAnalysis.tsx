import { useState } from "react";
import { headToHead, sameSeatWins } from "./analysis";
import type { Seat } from "./analysis";
import { EloChart } from "./EloChart";
import type { TournamentSnapshot } from "./types";

export function TournamentAnalysis({ data }: { data: TournamentSnapshot }) {
  const [map, setMap] = useState("");
  const [seat, setSeat] = useState<Seat>("either");
  const roster = Object.values(data.groups)
    .flatMap((rows) => rows.map(({ model }) => model))
    .sort();
  const maps = new Map(data.games.map((game) => [game.map_id, game.map]));
  const selectedMap = maps.has(map) ? map : "";
  const matrix = headToHead(data.games, selectedMap, seat);
  const flagged = sameSeatWins(data.games, selectedMap);

  return (
    <details className="panel tournament-analysis">
      <summary>Matchup and map analysis</summary>
      <h3 id="head-to-head-heading">Head-to-head</h3>
      <p className="muted">
        Each cell shows wins, draws, losses, and games played from the row
        model’s perspective.
      </p>
      <div className="filters">
        <label>
          <span id="analysis-map">Map</span>
          <select
            aria-labelledby="analysis-map"
            value={selectedMap}
            onChange={(event) => setMap(event.target.value)}
          >
            <option value="">All maps</option>
            {[...maps]
              .sort(([, name], [, other]) => name.localeCompare(other))
              .map(([id, name]) => (
                <option value={id} key={id}>
                  {name}
                </option>
              ))}
          </select>
        </label>
        <label>
          <span id="analysis-seat">Row model seat</span>
          <select
            aria-labelledby="analysis-seat"
            value={seat}
            onChange={(event) => {
              const value = event.target.value;
              if (value === "either" || value === "1" || value === "2")
                setSeat(value);
            }}
          >
            <option value="either">Either seat</option>
            <option value="1">Seat 1</option>
            <option value="2">Seat 2</option>
          </select>
        </label>
      </div>
      {matrix.size === 0 ? (
        <p className="muted">No completed games match these filters.</p>
      ) : (
        <div
          className="games-panel matrix-panel"
          role="region"
          tabIndex={0}
          aria-labelledby="head-to-head-heading"
        >
          <table aria-label="Head-to-head matchup matrix">
            <thead>
              <tr>
                <th scope="col">Model / Opponent</th>
                {roster.map((opponent) => (
                  <th scope="col" key={opponent}>
                    {opponent}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {roster.map((model) => (
                <tr key={model}>
                  <th scope="row">{model}</th>
                  {roster.map((opponent) => {
                    const cell = matrix.get(model)?.get(opponent);
                    const count = cell
                      ? cell.wins + cell.draws + cell.losses
                      : 0;
                    return cell ? (
                      <td
                        key={opponent}
                        aria-label={`${cell.wins} wins, ${cell.draws} draws, ${cell.losses} losses, ${count} games`}
                      >
                        <strong>
                          {cell.wins}–{cell.draws}–{cell.losses}
                        </strong>
                        <small>n={count}</small>
                      </td>
                    ) : (
                      <td
                        key={opponent}
                        className="muted"
                        aria-label={
                          model === opponent ? "Same model" : "No games"
                        }
                      >
                        —
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <div className="analysis-results">
        <h3>Same-seat wins in mirrored pairs</h3>
        <p className="muted">
          Each flagged pair uses the same map and swaps the models between
          seats. Both games must be complete.
        </p>
        {flagged.length ? (
          <ul>
            {flagged.map(({ first, second, seat }) => (
              <li key={first.id}>
                <strong>Seat {seat} won both</strong> · {first.map} ·{" "}
                {first.models.join(" vs. ")}
                <small>
                  {first.id} / {second.id}
                </small>
              </li>
            ))}
          </ul>
        ) : (
          <p className="muted">
            No same-seat wins in completed mirrored pairs on the selected maps.
          </p>
        )}
      </div>
      <EloChart
        roster={roster}
        initial={data.initial_elo}
        history={data.elo_history}
      />
    </details>
  );
}
