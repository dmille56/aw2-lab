import { useEffect, useState } from "react";
import { RunComparison } from "./RunComparison";
import { TournamentAnalysis } from "./TournamentAnalysis";
import { TournamentRuntime } from "./TournamentRuntime";
import type {
  ComparisonSnapshot,
  Game,
  GameStatus,
  TournamentSnapshot,
} from "./types";

const stages = {
  groups: "Group stage",
  quarterfinal: "Quarterfinals",
  semifinal: "Semifinals",
  medals: "Medal matches",
};
const gameStatuses: GameStatus[] = [
  "live",
  "scheduled",
  "completed",
  "failed",
  "timed_out",
  "interrupted",
];
const privateLinkMessage =
  "Open the private link printed by aw2-lab tournament view.";

function title(value: string): string {
  return value.charAt(0).toUpperCase() + value.slice(1).replaceAll("_", " ");
}

function age(timestamp: string, now: number): number {
  return Math.max(0, (now - Date.parse(timestamp)) / 1000);
}

function elapsed(timestamp: string, now: number): string {
  const seconds = Math.floor(age(timestamp, now));
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  return `${Math.floor(seconds / 3600)}h ${Math.floor(seconds / 60) % 60}m`;
}

async function request<T>(
  path: string,
  token: string,
  signal?: AbortSignal,
  method = "GET",
): Promise<T> {
  const response = await fetch(path, {
    method,
    signal,
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!response.ok) {
    const error: unknown = await response.json();
    throw new Error(
      typeof error === "object" &&
        error !== null &&
        "detail" in error &&
        typeof error.detail === "string"
        ? error.detail
        : "Request failed.",
    );
  }
  return (await response.json()) as T;
}

function useSnapshot(token: string | null) {
  const [snapshot, setSnapshot] = useState<{
    data: TournamentSnapshot | ComparisonSnapshot;
    receivedAt: number;
  }>();
  const [error, setError] = useState("");
  useEffect(() => {
    if (!token || !/^[A-Za-z0-9_-]{32,128}$/.test(token)) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function refresh(key: string) {
      try {
        const data = await request<TournamentSnapshot | ComparisonSnapshot>(
          "/tournament/snapshot",
          key,
          controller.signal,
        );
        if (controller.signal.aborted) return;
        setSnapshot({ data, receivedAt: Date.now() });
        setError("");
      } catch (error) {
        if (controller.signal.aborted) return;
        setError(
          `${error instanceof Error ? error.message : "Could not refresh."} Retrying…`,
        );
      }
      timer = setTimeout(() => void refresh(key), 2000);
    }
    void refresh(token);
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [token]);
  return { snapshot, error };
}

function TournamentProgress({
  data,
  now,
}: {
  data: TournamentSnapshot;
  now: number;
}) {
  const game = data.games.find((candidate) => candidate.id === data.next_game);
  const active = data.active;
  const heartbeat = data.heartbeat_at;
  const lastAction = active?.last_action_at;
  const since = lastAction || active?.ready_at;
  const stale = heartbeat && age(heartbeat, now) >= data.stale_after;
  const idle = since && age(since, now) >= data.idle_after;
  return (
    <section id="overview" className="panel" aria-label="Tournament progress">
      <div className="progress-heading">
        <h2>{stages[data.stage]}</h2>
        <span id="progress-label">
          {data.completed} of {data.total} games complete
        </span>
      </div>
      <progress
        max={data.total}
        value={data.completed}
        aria-labelledby="progress-label"
      />
      {game && (
        <p id="current-game">
          {active ? "Now playing" : "Next game"} · {game.models.join(" vs. ")} ·{" "}
          {game.map}
        </p>
      )}
      <div id="activity">
        <span>
          AI thinking level ·{" "}
          {data.thinking_label ?? data.thinking ?? "Unavailable"}
        </span>
        <span>AI tool profile · {data.ai_mcp_profile}</span>
        {data.status === "running" && (
          <span className={stale ? "warning" : undefined}>
            {heartbeat
              ? `Heartbeat ${elapsed(heartbeat, now)} ago${stale ? " · stale" : ""}`
              : "Heartbeat unavailable"}
          </span>
        )}
        {active?.day && active.active_slot && game && (
          <span>
            Day {active.day} · {game.models[active.active_slot - 1]} to play
          </span>
        )}
        {active?.started_at && (
          <span>Elapsed {elapsed(active.started_at, now)}</span>
        )}
        {active && (
          <span className={idle ? "warning" : undefined}>
            {lastAction
              ? `Last action ${elapsed(lastAction, now)} ago`
              : "No action recorded yet"}
            {idle && " · exceeds AI turn timeout"}
          </span>
        )}
      </div>
    </section>
  );
}

function Standings({ groups }: Pick<TournamentSnapshot, "groups">) {
  return (
    <section aria-labelledby="standings-heading">
      <h2 id="standings-heading">Group standings</h2>
      <div className="group-grid">
        {Object.entries(groups).map(([group, rows]) => (
          <div className="group panel" key={group}>
            <h3>Group {group}</h3>
            <table>
              <thead>
                <tr>
                  {["Model", "W", "D", "L", "Pts"].map((label) => (
                    <th scope="col" key={label}>
                      {label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <tr key={row.model}>
                    <td>{row.model}</td>
                    <td>{row.wins}</td>
                    <td>{row.draws}</td>
                    <td>{row.losses}</td>
                    <td>{row.points}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ))}
      </div>
    </section>
  );
}

function Bracket({
  groups,
  bracket,
  podium,
}: Pick<TournamentSnapshot, "groups" | "bracket" | "podium">) {
  const rounds = [
    {
      stage: "quarterfinal",
      ids: [
        "quarterfinal-1",
        "quarterfinal-2",
        "quarterfinal-3",
        "quarterfinal-4",
      ],
    },
    { stage: "semifinal", ids: ["semifinal-1", "semifinal-2"] },
    { stage: "medals", ids: ["final", "bronze"] },
  ] as const;
  return (
    <section aria-labelledby="bracket-heading">
      <h2 id="bracket-heading">Playoff bracket</h2>
      <div className="bracket">
        {rounds
          .slice(Object.keys(groups).length === 4 ? 0 : 1)
          .map(({ stage, ids }) => (
            <div className="round" key={stage}>
              <h3>{stages[stage]}</h3>
              {ids.map((id) => {
                const series = bracket.find((match) => match.id === id);
                return (
                  <div className="series panel" key={id}>
                    <p>{title(id.replace("-", " "))}</p>
                    {series ? (
                      <>
                        <ul>
                          {series.models.map((model, index) => (
                            <li
                              className={
                                model === series.winner ? "winner" : undefined
                              }
                              key={model}
                            >
                              <span>{model}</span>
                              <span>{series.score[index]}</span>
                            </li>
                          ))}
                        </ul>
                        {series.decided_by_seed && (
                          <p>{series.winner} advanced on group-stage seed</p>
                        )}
                      </>
                    ) : (
                      <p>Awaiting qualifiers</p>
                    )}
                  </div>
                );
              })}
            </div>
          ))}
      </div>
      {podium.first && (
        <p id="podium" className="winner">
          {Object.entries(podium)
            .map(([place, model]) => `${title(place)} · ${model}`)
            .join("   /   ")}
        </p>
      )}
    </section>
  );
}

function GameList({
  games,
  openViewer,
}: {
  games: Game[];
  openViewer: (path: string) => void;
}) {
  const [search, setSearch] = useState("");
  const [map, setMap] = useState("");
  const [status, setStatus] = useState("");
  const maps = [...new Set(games.map((game) => game.map))].sort();
  const selectedMap = maps.includes(map) ? map : "";
  const query = search.toLowerCase().trim();
  const filtered = games.filter(
    (game) =>
      (!selectedMap || selectedMap === game.map) &&
      (!status || status === game.status) &&
      [game.id, game.pairing, ...game.models]
        .join(" ")
        .toLowerCase()
        .includes(query),
  );
  return (
    <section aria-labelledby="games-heading">
      <div className="section-heading">
        <h2 id="games-heading">Games</h2>
        <span className="muted">
          {filtered.length} of {games.length}
        </span>
      </div>
      <div className="filters">
        <label>
          Search games{" "}
          <input
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            type="search"
            placeholder="Model, game or round"
          />
        </label>
        <label>
          <span id="map-label">Map</span>
          <select
            value={selectedMap}
            onChange={(event) => setMap(event.target.value)}
            aria-labelledby="map-label"
          >
            <option value="">All maps</option>
            {maps.map((name) => (
              <option key={name}>{name}</option>
            ))}
          </select>
        </label>
        <label>
          <span id="status-label">Status</span>
          <select
            value={status}
            onChange={(event) => setStatus(event.target.value)}
            aria-labelledby="status-label"
          >
            <option value="">All statuses</option>
            {gameStatuses.map((name) => (
              <option value={name} key={name}>
                {title(name)}
              </option>
            ))}
          </select>
        </label>
      </div>
      <div
        className="panel games-panel"
        role="region"
        tabIndex={0}
        aria-label="Scrollable game list"
      >
        <table id="games">
          <thead>
            <tr>
              {["Game", "Matchup", "Map", "Result", "Viewer"].map((label) => (
                <th scope="col" key={label}>
                  {label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {!filtered.length && (
              <tr>
                <td colSpan={5}>No games match the current filters.</td>
              </tr>
            )}
            {filtered.map((game) => {
              const route = `/tournament/games/${encodeURIComponent(game.id)}`;
              const result =
                game.status === "completed"
                  ? game.winner
                    ? `${game.winner} won`
                    : "Draw"
                  : title(game.status);
              return (
                <tr key={game.id}>
                  <td className="game-id">{game.id}</td>
                  <td className="matchup">{game.models.join(" vs. ")}</td>
                  <td>{game.map}</td>
                  <td>
                    {result}
                    {game.final_day && ` · day ${game.final_day}`}
                  </td>
                  <td>
                    <div className="game-actions">
                      {game.watch && (
                        <button
                          className="watch"
                          type="button"
                          aria-label={`Watch live · ${game.id}`}
                          onClick={() => openViewer(`${route}/watch`)}
                        >
                          Watch live
                        </button>
                      )}
                      {game.replays.map((number) => (
                        <button
                          type="button"
                          key={number}
                          aria-label={`Replay ${number} · ${game.id}`}
                          onClick={() =>
                            openViewer(`${route}/replays/${number}`)
                          }
                        >
                          Replay {number}
                        </button>
                      ))}
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}

export function TournamentDashboard({ token }: { token: string | null }) {
  const { snapshot, error } = useSnapshot(token);
  const view = snapshot?.data;
  const comparison = view && "comparison" in view ? view.comparison : undefined;
  const data = view && "status" in view ? view : undefined;
  const [viewerError, setViewerError] = useState("");

  async function openViewer(path: string) {
    if (!token) return;
    setViewerError("");
    const tab = window.open("about:blank", "_blank");
    if (!tab) {
      setViewerError("Allow pop-ups from this page to open the viewer.");
      return;
    }
    tab.opener = null;
    try {
      const { url } = await request<{ url: string }>(
        path,
        token,
        undefined,
        "POST",
      );
      tab.location.replace(new URL(url, window.location.href));
    } catch (error) {
      tab.close();
      setViewerError(
        error instanceof Error ? error.message : "Could not open the viewer.",
      );
    }
  }

  return (
    <main>
      <header>
        <h1>{comparison ? "Tournament comparison" : "AW2 Lab Tournament"}</h1>
        {data && <span className="muted">{title(data.status)}</span>}
      </header>
      <p id="notice" role="status">
        {viewerError ||
          error ||
          (!token || !/^[A-Za-z0-9_-]{32,128}$/.test(token)
            ? privateLinkMessage
            : "")}
      </p>
      {comparison && <RunComparison runs={comparison} />}
      {snapshot && data && (
        <>
          <TournamentProgress data={data} now={snapshot.receivedAt} />
          <Standings groups={data.groups} />
          <Bracket
            groups={data.groups}
            bracket={data.bracket}
            podium={data.podium}
          />
          <TournamentAnalysis data={data} />
          <TournamentRuntime runtime={data.runtime} />
          <GameList
            games={data.games}
            openViewer={(path) => void openViewer(path)}
          />
        </>
      )}
    </main>
  );
}
