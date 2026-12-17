import { useState } from "react";
import { sharedMatchups } from "./analysis";
import type { Matchup } from "./analysis";
import { costLabel, duration } from "./format";
import type { ComparisonRun } from "./types";

const onOff = (value: boolean) => (value ? "On" : "Off");

function describeRun(run: ComparisonRun): Record<string, string> {
  const { rules, settings } = run;
  const podium = (["first", "second", "third"] as const)
    .map(
      (place, index) =>
        run.podium[place] && `${index + 1}. ${run.podium[place]}`,
    )
    .filter(Boolean);
  return {
    Status: run.status,
    "Games completed": `${run.completed} of ${run.total}`,
    Podium: podium.join("\n") || "Unavailable",
    "Elapsed attempt time":
      run.runtime === null
        ? "Unavailable"
        : `${duration(run.runtime)}${run.runtime_partial ? " (partial)" : ""}`,
    "Estimated spend (USD)": costLabel(run.cost),
    Roster: run.roster.join("\n"),
    Seed: run.seed,
    Maps: run.maps.map((map) => map.name).join("\n"),
    CO: run.co,
    "Day limit": String(rules.day_limit ?? "None"),
    "Capture limit": String(rules.capture_limit ?? "None"),
    Weather: rules.weather,
    Fog: onOff(rules.fog),
    "CO powers": onOff(rules.co_powers),
    "Income per property": String(rules.income_per_property),
    "AI thinking level":
      settings.thinking_label ?? settings.thinking ?? "Unavailable",
    "AI tool profile": settings.ai_mcp_profile,
    "Pi sandbox": onOff(settings.sandbox_pi),
    "AI turn timeout (s)": String(settings.ai_turn_timeout),
    "AI turn attempts": String(settings.ai_turn_attempts),
    "Game timeout (s)": String(settings.game_timeout),
  };
}

function MatchupRecord({ wins, draws, losses }: Matchup) {
  const games = wins + draws + losses;
  return (
    <>
      <strong>
        {wins}–{draws}–{losses}
      </strong>{" "}
      · {games} {games === 1 ? "game" : "games"}
    </>
  );
}

function rating(run: ComparisonRun, model: string): string {
  const row = run.ratings.find((rating) => rating.model === model);
  if (!row) return "Outside roster";
  return `${row.wins}–${row.draws}–${row.losses} · ${Math.round(row.elo)} Elo`;
}

export function RunComparison({
  runs: [first, second],
}: {
  runs: [ComparisonRun, ComparisonRun];
}) {
  const [map, setMap] = useState("");
  const commonMaps = first.maps.filter(({ id }) =>
    second.maps.some((map) => map.id === id),
  );
  const selectedMap = commonMaps.some(({ id }) => id === map) ? map : "";
  const matchups = sharedMatchups(first.games, second.games, selectedMap);
  const left = describeRun(first);
  const right = describeRun(second);
  const roster = [...new Set([...first.roster, ...second.roster])].sort();
  const headings = ["Run A", "Run B"];

  return (
    <>
      <section>
        <h2 id="comparison-overview">Run overview</h2>
        <div
          className="panel games-panel comparison-table"
          role="region"
          tabIndex={0}
          aria-labelledby="comparison-overview"
        >
          <table>
            <thead>
              <tr>
                <th scope="col">Detail</th>
                {[first, second].map((run, index) => (
                  <th scope="col" key={index}>
                    {headings[index]}
                    <small>{run.name}</small>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {Object.entries(left).map(([label, value]) => (
                <tr key={label}>
                  <th scope="row">{label}</th>
                  <td>{value}</td>
                  <td>{right[label]}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
      <section>
        <h2 id="shared-matchups-heading">Shared matchups</h2>
        <p className="muted">
          Win–draw–loss counts are from the first model’s perspective. Each
          run’s game count is shown separately. All maps uses each run’s full
          map mix.
        </p>
        <div className="filters">
          <label>
            <span id="comparison-map">Map</span>
            <select
              aria-labelledby="comparison-map"
              value={selectedMap}
              onChange={(event) => setMap(event.target.value)}
            >
              <option value="">All maps</option>
              {commonMaps.map(({ id, name }) => (
                <option value={id} key={id}>
                  {name}
                </option>
              ))}
            </select>
          </label>
        </div>
        {matchups.length ? (
          <div
            className="panel games-panel comparison-table"
            role="region"
            tabIndex={0}
            aria-labelledby="shared-matchups-heading"
          >
            <table>
              <thead>
                <tr>
                  <th scope="col">Matchup</th>
                  {headings.map((label) => (
                    <th scope="col" key={label}>
                      {label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {matchups.map(({ model, opponent, a, b }) => (
                  <tr key={JSON.stringify([model, opponent])}>
                    <th scope="row">
                      {model} vs. {opponent}
                    </th>
                    <td>
                      <MatchupRecord {...a} />
                    </td>
                    <td>
                      <MatchupRecord {...b} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="muted">
            No matchups have completed games in both runs for this selection.
          </p>
        )}
      </section>
      <section>
        <h2 id="comparison-results">Model results</h2>
        <p className="muted">Tournament-wide win–draw–loss counts and Elo.</p>
        <div
          className="panel games-panel comparison-table"
          role="region"
          tabIndex={0}
          aria-labelledby="comparison-results"
        >
          <table>
            <thead>
              <tr>
                <th scope="col">Model</th>
                {headings.map((label) => (
                  <th scope="col" key={label}>
                    {label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {roster.map((model) => (
                <tr key={model}>
                  <th scope="row">{model}</th>
                  <td>{rating(first, model)}</td>
                  <td>{rating(second, model)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </>
  );
}
