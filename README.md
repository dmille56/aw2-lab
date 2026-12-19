# AW2 Lab

Python backend and game client for the emulator-backed AW2 platform.

## Start a local match

With your local ROM configured (`AW2_ROM_PATH`, and optionally
`AW2_SAVE_PROFILE_PATH` for unlocked maps), run these from `nix shell`:

```sh
aw2-lab play pvp
aw2-lab play ai-vs-player --human-slot 1 --model openai/gpt-6-luna
aw2-lab play ai-vs-ai --model-1 openai/gpt-6-luna --model-2 openai/gpt-6-luna
```

The helper creates a fresh private match, starts its own API and emulator on
available loopback ports, and opens authenticated player tabs or a read-only
watch tab. AI slots use external Pi model hosts, not the cartridge's CPU AI.
AI modes require Pi with built-in MCP support and an existing provider login;
`--model` defaults to your existing Pi provider/model setting. Each AI slot has
its own MCP configuration and conversation history. Provider login files are
shared with Pi in the same way as the [existing host launcher](examples/pi-host/README.md).
`--pi-bin` can select an unwrapped executable if your usual `pi` wrapper changes
global settings. Model calls use your configured provider account.

Use `--map rainy_haven`, `--co-1 lash`, `--co-2 max`, `--income 5000`,
`--day-limit none`, `--weather rain`, `--no-co-powers`, `--initial-funds 5000`
with optional `--initial-funds-slots slot_1,slot_3`, and
`--emulator-mode windowed` to choose supported game settings. Run
`aw2-lab play --help` for all options. Maps requiring unlocks need a suitable
local save profile. AI strategy and provider/model compatibility are host concerns.

Source-tree runs need a production browser build: set `AW2_CLIENT_DIST` or use
`--client-dist /path/to/dist` after building `.#client-web`. The Nix package sets
this path automatically. `--sprite-pack /path/to/extracted/pack` enables your
external game artwork; symbols work without a pack. No ROM or extracted artwork
is packaged or copied into the repository.

The launcher checks that the selected browser build supports automatic connection
before creating a match. If an older Nix shell loads current Python source via
`PYTHONPATH` but still uses an old `prototypes/client/dist` symlink, rebuild it:

```sh
nix build .#client-web --out-link prototypes/client/dist
```

Then start the launcher again. A fresh `nix shell` also supplies the current
packaged browser build. A running server keeps the build selected at startup;
rebuilding affects new launches. Stopping and starting this helper creates a new
match, while the previous match's checkpoints remain in its private run directory.

`--no-browser` writes private launch links to the printed run directory's
`views.json`. Links are one use and expire after five minutes; their fragment is
removed before exchanging it for a player credential. Credentials remain in
page memory, so reloading requires connecting again with the appropriate private
`slot_1.token`, `slot_2.token`, or `watch.token` file. Watch access is enforced
read-only by the server. Do not share these files or launch links.

The match helper currently targets Linux/NixOS.

Press Ctrl-C to stop the helper's server, emulator, and AI subprocesses. Data is
retained under `$XDG_STATE_HOME/aw2-lab/play/` (normally
`~/.local/state/aw2-lab/play/`), including checkpoints, private tokens, and AI logs.
`--run-dir` selects a new private directory. Existing directories are rejected
when starting a new match. `--max-ai-turns N` bounds AI execution for
short checks; `--ai-turn-timeout` bounds each host invocation. A failed host or
an unfinished turn stops the helper with the private log path instead of silently
repeating actions or model calls.

AI seats use the `compact` MCP profile by default: a smaller set of
model-facing MCP tools and shorter turn replies. Pass
`--ai-mcp-profile standard` to compare against the full tool set. Resumed runs
keep the profile recorded in their metadata.

Add `--sandbox-pi` to isolate AI seats with Bubblewrap on Linux. The sandboxed
launcher needs Nix Python, a Nix-installed Pi executable, and an explicit
`--model openai/MODEL`, `--model openai-codex/MODEL`, or `--model local/MODEL`
(or per-seat models). `openai` uses `OPENAI_API_KEY`. `openai-codex` uses your
existing Pi Codex subscription login. `local` uses a model server configured
with `AW2_PI_LOCAL_BASE_URL` and needs no host-side credential; local seats
are text-only unless listed in `AW2_PI_LOCAL_VISION`, and thinking levels
other than `off` are rejected for local seats.
`AW2_PI_LOCAL_CONTEXT_WINDOW` and `AW2_PI_LOCAL_MAX_TOKENS` optionally
replace the context and output limits Pi assumes for local servers. Use
`--pi-bin` to select the packaged binary if your usual
`pi` command wraps it and writes to your home directory. See the
[Pi sandbox policy and verification](docs/PI-SANDBOX.md).

Add `--ai-log` to an AI match to follow tool calls, outcomes, and durations
in the launcher's terminal. Each event line identifies the AI player, game
day, turn, and retry attempt. The turn summary splits total elapsed time
across all attempts into launcher work (including log drain), Pi startup,
model activity, tool execution, other Pi time, and the final state checks.
Concurrent tools count once in the summary. Both log modes show the last
provider and model ID reported by Pi during the turn, or label the configured
model when Pi supplies no model identity. Use
`--ai-log details` to include bounded tool arguments, results, assistant text,
and response durations. The log also shows thinking text when the model provider
exposes it to Pi.
Pi event timings are estimates based on when the follower reads the log.
Model time covers the observed assistant response, including its streamed
output. Other Pi time includes gaps between events and time spent exiting.
Both modes also show the estimated USD inference cost for the turn, including
retries, and a running total across all AI players in this match launch.
The cost line uses Pi's reported totals. Missing usage and zero estimates
without a provider-reported total are treated as unknown. A total with both
reported and unknown costs is labeled `partial`.
Terminal prefixes are colored by player. Set `NO_COLOR` for plain text.
Redirected output is always plain.
Both modes keep the full private `slot_N/turn-N.jsonl` log in the run directory
for later inspection.

## Resume a match

```sh
aw2-lab play resume /path/to/run
```

Use the same ROM and compatible mGBA build. The launcher restores the committed
board, reconciles interrupted commands, and issues fresh browser links for the
original human seats. AI seats start fresh conversations from the restored board
with their saved models and settings. Previous logs and conversations stay in
the run directory. Estimated USD inference costs shown during play and in the
post-match summary start over on resume: totals cover only the resumed session,
while costs incurred before the interruption remain in the run directory's turn
logs.
The new server uses a fresh local port. Stop any earlier launcher for that run
before resuming.

Sandboxed matches retain `--sandbox-pi` when resumed. You can also pass the
flag when resuming an older AI match.

For older AI runs without saved launcher settings, pass `--model` or
`--model-N` for the AI seats. Older mixed runs also require the original
`--human-slot`. Use `aw2-lab replay` for finished matches.

## Review a saved match

With `AW2_ROM_PATH` configured, open the private run directory printed by
`aw2-lab play` or a game attempt directory from a tournament:

```sh
aw2-lab replay /path/to/run
```

The browser opens the board viewer with a read-only timeline. Choose a day and
player in the turn picker, then select an action from that turn. Use Left and
Right to step by action, or hold Shift to step by turn. The Rejections menu jumps
to a rejected command and shows its reason and targeted board when saved.
Open **AI log for this action** to see recorded assistant text and thinking
from the response that issued the selected command when the saved Pi log links
them. **AI log for this turn** shows recorded assistant text and thinking for
the selected turn.

When available, **AI models and inference costs** shows each AI player's
reported models (or the saved configured model), configured thinking level,
and estimated USD spending. Replay labels known costs as partial when data is
missing and shows an unavailable thinking level when the setting was not saved.
Live play and tournament boards show the configured models and thinking levels
under **AI match settings**. Tournament summaries and run comparisons show the
recorded tournament setting.

Replay reads the saved journal and checkpoints and uses the ROM's lookup
tables to decode each selected position. It runs without mGBA or Pi and leaves
the saved run untouched. Use `--no-browser` to print the private link or
`--client-dist` to select a current browser build. Press Ctrl-C to close the
viewer.

## Compare AI tactics from saved positions

The tactical benchmark covers missed captures, a poor purchase, and an
unsupported attack from the recorded December 1 Little Island match. It
uses the existing private `aw2-lab play` run with match ID
`2ae079ad-39c1-48c2-8412-ccd753678777`. Pass `--source-run` if the run is stored
outside the default play directory. `list` and `plan` make no model calls.

```sh
aw2-lab benchmark list
aw2-lab benchmark plan --case missed-captures
aw2-lab benchmark run --case missed-captures --repeats 1 \
  --model provider/model --run-dir /path/to/new-benchmark
```

With `AW2_ROM_PATH` and compatible mGBA configured, `run` uses your Pi model
account. Each case compares three variants from the same checkpoint. The
baseline uses the current prompt and compact tools. The prompt variant adds
case-specific guidance, and the tool variant switches to the standard profile.
Use `--prompt-file` to supply different guidance or `--profile standard` to
reverse the tool comparison. The default is two repeats per variant. Omit
`--case` to run all three cases, or repeat `--model` to compare more than one
model under the same conditions. This uses eighteen model turns per model with
the default cases and repeats.

Each trial plays one AI turn followed by the recorded opponent turn. Commands
that the changed board makes illegal are recorded and skipped. `plan.json`
captures the checkpoint hashes, variants, and reply sequence. `results.jsonl`
records each trial’s voluntary turn completion, rejected and rolled-back
commands, latency, available inference cost, and board outcomes before and
after the reply. Compare target capture points and ownership for missed
captures, air-only spending for the purchase case, and the change in original
unit value after the reply for the unsupported attack.

## Run an AI model tournament

Create a TOML file with the exact number of distinct Pi `provider/model` IDs
you want to enter. Replace these example IDs with models available in your Pi
configuration.

```toml
size = 4
models = ["provider/model-a", "provider/model-b", "provider/model-c", "provider/model-d"]
seed = 42
map = "sabre_range"
co = "andy"
day_limit = 30
```

Only `size` and `models` are required. One entrant may also be the literal
`computer`, which seats the built-in AW2 computer AI in that competitor's
games; its turns resolve inside the emulator with no Pi model host, and its
inference cost is recorded as exactly zero beside the model-host costs. At
most one entrant can be the computer, and it competes for the same standings
and Elo as the hosted models. Every model uses the same CO, Andy by
default. Sabre Range is the default map. It has a compact 15×11 board with
mirrored terrain and property ownership. Omitting `seed` generates and records
a random one. The same roster and seed reproduce the group draw. Use any
supported two-player Versus map and a day limit from 5 to 99, with 30 as the
default. The rules use clear weather, fog off,
CO powers on, 1,000 income per property, and no capture limit.

```sh
aw2-lab tournament run tournament.toml --open-browser
aw2-lab tournament status /path/to/run
aw2-lab tournament status --watch /path/to/run
aw2-lab tournament status --history /path/to/run
aw2-lab tournament view /path/to/run
aw2-lab tournament view /path/to/run --compare /path/to/other-run
aw2-lab tournament resume /path/to/run
```

The 4-, 8-, and 16-model presets play 14, 20, and 40 games, respectively. Each
group has four models and plays a single round robin. Group standings award
3 points for a win and 1 for a draw. Ties use head-to-head points among the
tied models, then group wins, then the original draw order. All four models
qualify in the smallest preset. In the larger presets, the top two in each
group qualify. Playoff pairings play two games with swapped sides, including
the final and bronze match. Tied series go to the higher seed, ordered by
group finish, group points, group wins, then draw order.

For broader comparisons, set `maps = ["sabre_range", "bean_island"]` in place
of `map`. Every group pairing and playoff series then plays both seat
assignments on each map. Reports record the map per game and preserve the
schedule on resume. With two maps, the 4-, 8-, and 16-model presets schedule
40, 64, and 128 games respectively.

Each model starts at 1500 Elo for the tournament. Verified AW2 games update
Elo with K=32, using a score of 1, ½, or 0 for a win, draw, or loss. Seed-based
advancement affects the bracket only. The terminal and saved report show the
podium, every model's Elo and change, and their win/draw/loss record.

Games run one at a time through the local match launcher and your configured
Pi provider accounts. `--open-browser` opens the read-only viewer for each
game. You can also use the private link in the printed `views.json` path while
that game is running. The CLI prints the tournament directory, which defaults
to `$XDG_STATE_HOME/aw2-lab/tournaments/` (normally
`~/.local/state/aw2-lab/tournaments/`). `--run-dir` selects a new directory.
`tournament.json` holds the schedule and results. Each game attempt keeps
its own logs, checkpoints, and private view credentials.

Run `aw2-lab tournament status /path/to/run` during or after a tournament to
see estimated USD inference costs for each started game, each model, and the
whole tournament. These totals are saved in `tournament.json` as Pi reports
usage, with or without `--ai-log`. They include retries and prior attempts
when you resume. A total is partial when some costs are missing and unavailable
when none are known, including subscription usage when Pi supplies no price.
Attempts recorded before cost tracking was added are treated as missing cost data.

Use `status --watch` to follow the active matchup, map, AW2 day, player to
move, game elapsed time, and time since the last committed action. The runner
publishes a heartbeat every five seconds. The display flags a heartbeat as
stale after 15 seconds and reports when no action has committed within the
configured AI turn timeout. Watch exits when the tournament pauses or completes.
Ctrl-C exits the watcher independently of the tournament runner.

Use `status --history` to see each started game and its attempts, including
recorded durations, outcomes, and failure reasons. The history lists local
command journals and AI log directories where present, and prints an
`aw2-lab replay` command for attempts with saved checkpoints. Older attempts
and attempts abandoned by an unexpected runner exit may have no recorded duration.
Paused status and `resume` identify the first unscored game.

Use `tournament view` to open a private loopback dashboard for a running,
paused, or completed tournament. It refreshes the progress, group standings,
and playoff bracket every two seconds and marks series decided by group-stage
seed. Search games by model, game ID, or round, and filter by map or status.
**Watch live** opens the read-only board and **Replay** opens a saved attempt
in a separate tab. The dashboard ships in the production client build, and
replays use `AW2_ROM_PATH` or `--rom`. Use `--no-browser` to print the dashboard
link. Ctrl-C closes the dashboard and its replay views independently of the
tournament runner.

Expand **Matchup and map analysis** for head-to-head win, draw, loss, and
game counts. The seat filter applies to the row model. Flagged mirrored
pairs are completed games on the same map with swapped seats where the same
seat won both. The Elo chart follows all completed games in tournament order
and lets you compare two models and inspect their ratings after each game.

Expand **Cost and runtime** for cumulative estimated USD spend and time spent
in game attempts, including retries. Elapsed attempt time excludes pauses
between attempts. The dashboard separates spend on failed, timed-out, and
interrupted attempts and shows per-model AI turn timing averages. Cost
coverage counts recorded assistant responses with a usable price. Older
attempts retain their existing totals but may lack timing or response counts.

Pass `--compare /path/to/other-run` to `tournament view` to compare two saved
runs. The comparison shows their roster, seed, maps, settings, results, elapsed
attempt time, and estimated spend. It includes matchups with completed games
in both runs and shows a separate sample size for each. Filter to a common map
when the runs use different map mixes.

Ctrl-C, a host or emulator error, a timeout, or an unverified AW2 result pauses
the run. `resume` starts the first unscored game over and preserves previous
attempts and scores. The game timeout defaults to four hours and can be set
with `--game-timeout` when starting the tournament. Resume keeps the recorded
game and AI settings. Pass any machine-specific launcher options again when
resuming if you supplied them on the command line. `status` reads the saved
report without starting a game or calling a provider.


## Launch the client prototype

The React client supports board inspection and gameplay through the local API.
Use the match helper above for automatic setup, or launch the prototype server
for manual setup and existing API workflows.
Run these commands from the repository root on Nix/NixOS.

In one terminal, start the prototype server with your own supported AW2 ROM
stored outside the repository:

```sh
nix shell
PYTHONPATH="$PWD/src" python prototypes/client/serve.py --rom-path /path/to/aw2.gba
```

Alternatively, set `AW2_ROM_PATH` and omit `--rom-path`:

```sh
export AW2_ROM_PATH=/path/to/aw2.gba
PYTHONPATH="$PWD/src" python prototypes/client/serve.py
```

An explicit `--rom-path` takes precedence over `AW2_ROM_PATH`.

This starts the API and headless mGBA, serves the browser client, and enables the
native prototype's HTTP origin. Stop any existing AW2 Lab server first: the
prototype uses API port 43127 and bridge port 43128. Use this helper for the
client checks below; the normal server command does not serve the prototype.

For the **browser client**, open
[http://127.0.0.1:43127/client/](http://127.0.0.1:43127/client/).

For the **Linux desktop client**, open a second terminal in the repository root
and launch it in your graphical session:

```sh
nix shell
aw2-client-prototype
```

Both clients should display `Connected` and a health response with
`"emulator": "running"`. Use **Check connection** to retry. Close the desktop
window to stop that client; press Ctrl+C in the server terminal to stop the API
and its emulator.

The normal `nix shell` provides both the desktop client and Python with the
server's runtime dependencies. Re-enter it after updating the flake to pick up
the client command. `PYTHONPATH` above selects the server code from your checkout.

The default development shell also includes `aw2-client-prototype`, including
when loaded through lorri. After updating `.envrc`, run `direnv allow` and let
lorri rebuild the environment. If you need a fresh lorri shell immediately, run
`lorri shell --flake .`, then `aw2-client-prototype`.

See the [prototype instructions](prototypes/client/README.md) for the client
development shell, X11/Wayland smoke checks, and current compatibility limits.

## Development

Enter the Nix development shell and start the local API:

```sh
nix develop
python -m aw2_lab --rom /path/to/aw2.gba
```

The development environment includes `python-lsp-server` (`pylsp`) for editor integration. Install the Git hook once with `pre-commit install`. The hook runs Ruff linting with autofixes, Ruff formatting, Luacheck, Lua syntax checks, the Busted Lua bridge suite, mypy, and pytest. Run the Lua suite directly with `busted tests/lua`.

For ROM-independent checks, optional emulator integration checks, ROM/checkpoint handling, and verified-scope limits, see the [verification workflow](docs/VERIFICATION.md).

The server binds to `127.0.0.1:43127` by default. `GET /health` reports HTTP responsiveness and whether the managed mGBA process is running; it does not indicate that the Lua bridge or a match is ready. FastAPI's interactive API docs are available at `/docs`. The MCP server is available over Streamable HTTP at `/mcp` in the same process and exposes [typed lifecycle, gameplay, command, and checkpoint tools](docs/MCP-TOOLS.md) backed by the shared SDK and HTTP API. It requires a provisioned operator or claimed-player bearer credential; see [local MCP authorization](docs/MCP-AUTHORIZATION.md). MCP access is limited to loopback peers.

Starting the server requires your own legally obtained AW2 ROM. Provide it with `--rom /path/to/aw2.gba` or set `AW2_ROM_PATH=/path/to/aw2.gba`; the CLI option takes precedence, and the path must point to a file. To start with an unlocked profile, provide `--save-profile /path/to/all-unlocked.sps` or set `AW2_SAVE_PROFILE_PATH` to that `.sps` (an mGBA `.sav` is also accepted). The launcher checks the `.sps` against the configured ROM, converts it to a temporary `.sav`, and runs from a temporary ROM/save pair; it does not write to the `.sps`, adjacent saves, or the original ROM. The temporary save is discarded when the emulator stops, so each startup begins with the supplied profile. Select the emulator frontend with `--emulator-mode headless|windowed` or `AW2_EMULATOR_MODE=headless|windowed`; the CLI option takes precedence and the default is `headless`. The default executables are `mgba-headless` for headless and `mgba-qt` for windowed. Override them with `--mgba-headless PATH` or `--mgba-windowed PATH`. The launcher passes the bundled Lua bridge using mGBA's `--script` startup option; override the script with `--lua-bridge PATH`. The Nix environment supplies both frontends from a pinned upstream 0.11 development revision with Lua scripting enabled. The server starts mGBA when it starts and stops it when the server shuts down. ROMs are not included with the project; keep them outside the repository and the Nix store.

`nix shell` provides the packaged application, the desktop client prototype, Python with server runtime dependencies, Lua, Busted, mGBA, and mypy. `nix develop` also includes Ruff, pytest, pre-commit, mypy, and `pylsp`.

The mGBA source is pinned in `flake.nix` and `flake.lock` to upstream commit
[`fd9dc5c2cbf234365068855851107e762fc6211b`](https://github.com/mgba-emu/mgba/commit/fd9dc5c2cbf234365068855851107e762fc6211b).
The build explicitly enables the headless and Qt frontends, Lua 5.2, and scripting.
Package checks verify that both frontends advertise `--script`. The SDL frontend
(`mgba`) is not built; it is a windowed frontend and is unsuitable for headless mode.
The Qt frontend has a small patch that loads startup scripts without opening the
graphical scripting console by default. In windowed mode, use
`--scripting-console` or set `AW2_MGBA_SCRIPTING_CONSOLE=true` to open it at
startup; the setting defaults to false. The CLI option takes precedence, and
`--no-scripting-console` disables it even when the environment variable is true.
The console also remains available from mGBA's Tools menu for manual debugging.

The launcher sets `AW2_MGBA_FRAME_GATE=1` to enable the patch in
`nix/patches/mgba-frame-gate.patch`. Both frontends start paused and poll the
bridge every 5 ms without executing gameplay. Lua queues a budget through the
patch's `emu:requestFrames` method; native code runs it after the Lua callback
returns, then invokes `bridgeComplete` to send the result. Polling from ordinary
frame callbacks requires gameplay to run, and running the core recursively from
Lua callbacks hung the pinned build during integration checks. This patch keeps
idle requests responsive and bounds execution to explicit server requests.
In windowed mode, local controller input, resume, and frame-step controls are
ignored while gated. Audio/video synchronization waits are disabled so a frame
budget can complete while the window is paused. Running either patched frontend
without `AW2_MGBA_FRAME_GATE=1` retains its normal behavior.

Build the emulator separately with `nix build .#mgba`. After changing the flake,
enter a fresh `nix shell` or `nix develop` so the new executables are on PATH.
For example:

```sh
nix shell
aw2-lab --rom /path/to/aw2.gba --emulator-mode headless
```

The launcher waits for a versioned bridge handshake before the API server starts
serving. A missing bridge, unsupported handshake, or mGBA startup failure aborts
startup with a diagnostic. `LuaBridgeClient.read_memory_batch()` reads up to 64
ranges (4096 combined bytes) in one paused bridge callback. `save_state(path)`
and `load_state(path)` use mGBA's full state flags, including save RAM; keep
these build-specific state files outside the repository and Nix store.
`save_state_buffer()` and `load_state_buffer(bytes)` support in-memory
checkpoints up to 3 MiB. `reset()` releases all keys before resetting.
Startup was verified locally with an AW2 ROM on 2026-10-20 through both
`python -m aw2_lab` and the packaged `aw2-lab` command. Both emulator modes
reported a running emulator through `/health`, loaded the bridge automatically,
answered repeated Python connections, and returned ROM-header memory matching
the loaded file. Headless startup ran with display variables unset; windowed
startup produced exactly one mapped game window on the X display, without a
scripting console with the default setting. Server shutdown stopped each
emulator and released the bridge port. These checks used temporary configuration
and save directories outside the repository.

The bridge supports direct key-mask control with `LuaBridgeClient.set_keys(mask)`;
`set_keys(0)` releases every button. `press_keys(mask, frames)` applies the mask
for the requested number of emulated frames and releases it before returning.
Masks use mGBA's GBA key bit positions (`A=0`, `B=1`, `SELECT=2`, `START=3`,
`RIGHT=4`, `LEFT=5`, `UP=6`, `DOWN=7`, `R=8`, `L=9`). For example, mask `1`
holds A. A press is capped at 600 frames, matching bounded frame advancement.
On 2026-10-20, a live headless check held A for three frames: mGBA reported a
frame transition from 18574 to 18577 and confirmed that all keys were released.
On 2026-10-21, the same three-frame A press passed in windowed mode, from frame
259 to 262, with the bridge confirming release.

`LuaBridgeClient.advance_frames(count)` advances exactly 0–600 frames and returns
the ending frame number. Passing zero queries the current frame without running
the core. Held masks from `set_keys` persist across advances; `press_keys` replaces
the mask for its budget and then releases all keys. Frame counts are checked
against the emulator's counter, including its 32-bit wraparound.

ROM-independent bridge and launcher checks run by default. To run the frame gate
integration checks against your local ROM in both frontends:

```sh
nix develop
AW2_RUN_EMULATOR_TESTS=1 AW2_ROM_PATH=/path/to/aw2.gba \
  pytest tests/test_frame_gate_integration.py -v
```

Stop an existing AW2 Lab emulator first; the checks require bridge port 43128.
They use temporary configuration, save, and checkpoint directories, verify
bridge readiness, idle queries, coherent batched reads, state save/restore,
exact budgets through 600 frames, key presses and release, and shutdown.
Windowed mode requires a display; with X11 and `xdotool` available,
the checks also verify that resume and frame-step shortcuts leave the core idle.
Set `AW2_TEST_MGBA_HEADLESS` or `AW2_TEST_MGBA_WINDOWED` to test specific emulator
executables.

On 2026-10-21, live frame gate checks passed in both modes: startup remained at
frame 0, idle queries and memory reads left it unchanged, and explicit budgets
of 1, 3, 17, and 600 frames advanced exactly. After the held-input and press
checks, both modes stayed idle at frame 627. The X11 window's resume and
frame-step shortcuts also left the game paused. Follow-up checks in both modes
verified batched reads, save/restore of full state and save RAM flags, and reset.

Operator credentials and the shared match authorization service are configured
through `--operator-secret-file` or `AW2_OPERATOR_SECRET_FILE`. See
[authorization setup](docs/AUTHORIZATION.md) for provisioning, retry/revocation
semantics, and current transport limitations.

## AW2 Links
- https://strategywiki.org/wiki/Advance_Wars_2:_Black_Hole_Rising
- https://www.warsworldnews.com/wp/aw2/maps-aw2/advance-wars-2-maps/
