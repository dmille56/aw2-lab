import type { VersusOutcome } from "./BoardTurn";
import type { AICostReport, AIPlayer } from "./ai_settings";
import { PlayerMatchStats } from "./PlayerMatchStats";
import { playerName } from "./presentation";
import type { StateResponse } from "./state";
import { costLabel } from "./tournament/format";

const outcomeLabels: Record<VersusOutcome, string> = {
  win: "Victory",
  loss: "Defeat",
  draw: "Draw",
  unknown: "Unavailable",
};

function displayName(id: string) {
  return id
    .replaceAll("_", " ")
    .replace(/\b[a-z]/g, (letter) => letter.toUpperCase());
}

export function PostMatchSummary({
  snapshot,
  yourSlot,
  aiCosts,
  aiPlayers,
}: {
  snapshot: StateResponse;
  yourSlot: number | null;
  aiCosts?: AICostReport | null;
  aiPlayers?: AIPlayer[] | null;
}) {
  const { configuration } = snapshot.summary;
  const game = snapshot.observation?.game_state;
  const finalDay = game?.versus_final_day;
  const stats = configuration.rules.fog ? null : game?.versus_stats;
  return (
    <section
      className="card post-match-summary"
      aria-labelledby="post-match-title"
    >
      <h2 id="post-match-title">Match summary</h2>
      <dl>
        <div>
          <dt>Map</dt>
          <dd>{displayName(configuration.map_id)}</dd>
        </div>
        <div>
          <dt>Final day</dt>
          <dd>{finalDay && finalDay > 0 ? finalDay : "Unavailable"}</dd>
        </div>
        {snapshot.run_directory && (
          <div>
            <dt>Run directory</dt>
            <dd className="run-directory">{snapshot.run_directory}</dd>
          </div>
        )}
      </dl>
      <table aria-label="Player results">
        <thead>
          <tr>
            <th scope="col">Player</th>
            <th scope="col">CO</th>
            <th scope="col">Team</th>
            <th scope="col">Result</th>
          </tr>
        </thead>
        <tbody>
          {configuration.players.map((player) => {
            const slot = Number(player.slot.slice(5));
            const outcome = game?.versus_result?.find(
              (entry) => entry.slot === player.slot,
            )?.outcome;
            return (
              <tr key={player.slot}>
                <th scope="row">
                  Player {slot} ·{" "}
                  {player.control === "computer"
                    ? "Computer"
                    : playerName(snapshot, slot)}
                  {slot === yourSlot ? " · You" : ""}
                </th>
                <td>{displayName(player.co_id)}</td>
                <td>{player.team_id.toUpperCase()}</td>
                <td>{outcomeLabels[outcome ?? "unknown"]}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {aiCosts && aiCosts.players.length > 0 && (
        <>
          <h3>AI inference costs</h3>
          <dl>
            {aiCosts.players.map(({ slot, cost }) => (
              <div key={slot}>
                <dt>
                  Player {slot.slice(-1)} (estimated USD)
                  {aiPlayers?.some((player) => player.slot === slot) ? (
                    <span className="ai-thinking-level">
                      {" · Thinking: "}
                      {aiPlayers.find((player) => player.slot === slot)
                        ?.thinking ?? "Unavailable"}
                    </span>
                  ) : null}
                </dt>
                <dd>{costLabel(cost)}</dd>
              </div>
            ))}
            <div>
              <dt>Match total across AI slots (estimated USD)</dt>
              <dd>{costLabel(aiCosts.total)}</dd>
            </div>
          </dl>
        </>
      )}
      {stats?.length ? (
        <>
          <h3>Final match stats</h3>
          {configuration.players.map((player) => (
            <div key={player.slot} className="final-player-stats">
              <h4>Player {player.slot.slice(5)}</h4>
              <PlayerMatchStats
                includeFunds
                stats={stats.find((entry) => entry.slot === player.slot)}
              />
            </div>
          ))}
        </>
      ) : (
        <p className="hint">Match statistics unavailable.</p>
      )}
    </section>
  );
}
