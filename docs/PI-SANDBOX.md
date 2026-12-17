# Pi sandbox

`--sandbox-pi` enables Bubblewrap for AI seats in `aw2-lab play`,
`aw2-lab tournament run`, `aw2-lab benchmark run`, and `examples/pi_host.py`.
Play and tournament resumes retain the saved sandbox and model settings.
An existing play run can opt in on resume. The browser, match server, and mGBA
keep running in the launcher’s normal environment.

## Requirements

Use Linux with user and network namespaces enabled, Bubblewrap with
`--disable-userns` support, Nix Python, and a Nix-installed Pi executable with
built-in MCP (verified with Pi 1.5.2). The project Nix environment supplies
Python and Bubblewrap. Select the packaged Pi executable with `--pi-bin` if
your normal `pi` is a wrapper that accesses host paths. Choose an explicit
`openai/MODEL` for API-key authentication, `openai-codex/MODEL` for a Codex
subscription login, or `local/MODEL` for a local model server (see
[Local models](#local-models)).

```sh
aw2-lab play ai-vs-ai --sandbox-pi --model openai-codex/gpt-6-luna \
  --no-browser --max-ai-turns 2
```

`openai` uses `OPENAI_API_KEY` and `openai-codex` uses the existing login saved
by Pi’s `/login openai-codex`. `local` uses no host-side credential; set
`AW2_PI_LOCAL_BASE_URL` to the server’s base URL. Choose a Codex model available to that login.
The selected model’s provider determines which credential the relay uses.
A failed Codex login stops startup or reports an authentication error during
inference. The `openai` Sign in with ChatGPT option remains outside this implementation.

The launcher fails if it cannot start Bubblewrap. Enabling the flag does not
fall back to running Pi directly.

## Policy

Pi runs in separate user, PID, IPC, and network namespaces, with further user
namespace creation disabled. It starts with an allowlisted environment, a
temporary home, and a temporary Pi configuration directory seeded with
read-only files. It can read its Nix runtime dependencies and write to its own
session directory and temporary storage. It cannot see the host home, project,
ROM, checkpoints, or another seat’s session directory.

The sandbox has a loopback listener connected to a single Unix socket mounted
from the launcher. The relay accepts Streamable HTTP MCP requests to the local
AW2 endpoint and streaming Responses requests to the selected model’s OpenAI
API or Codex endpoint, and chat-completions requests to a configured local
model server. The relay applies the assigned AW2 player token and the OpenAI
API key or Codex credentials on the host side. A host-side Pi helper in
Codex mode uses the existing Pi `auth.json`, with Pi’s credential-store locking
and token refresh. The helper runs with its own temporary home and without the
normal extensions or project configuration. Sandboxed Pi receives a dummy
provider key and no player token.
The provider route disables Responses storage, allows function tools and inline
screenshots, and rejects provider-managed tools, saved prompts, and remote file
or image references. It does not follow upstream redirects.

Pi can submit actions within the assigned player’s AW2 permissions and make
billable requests for the selected model while the relay is running. Game data
sent for inference still reaches the provider. This policy relies on Bubblewrap
and the Linux kernel. It does not impose separate CPU, memory, or spending
quotas. Use the launcher’s turn count and timeout controls to bound a run.

## Verification

Run the relay checks and Linux namespace probe without a ROM or provider account.

```sh
AW2_RUN_PI_SANDBOX_TESTS=1 pytest -q tests/test_pi_sandbox.py
```

The probe verifies access to the relay and to a writable per-slot session
directory. It also checks that host environment markers and another seat’s
session are absent, configuration writes fail, and direct connections to the
host AW2 port and an external IP fail. Set `AW2_TEST_PI_BIN` to the packaged Pi
binary to also check Codex token refresh. That test runs two independent Pi
helpers against an expired fixture login, verifies that only one refresh occurs,
and checks that both receive the new access token. It uses a simulated token
endpoint and requires no sign-in.

On 2026-12-06, Pi 1.5.2 and `openai/gpt-6-luna` completed two sandboxed turns
in a headless Bean Island match. Slot 1 completed four purchases and an end
turn. The saved match was resumed without repeating `--sandbox-pi` and Slot 2
completed a purchase and an end turn. Both runs received streamed model output
and completed their AW2 commands through the relay using API-key authentication.

On 2026-12-07, Pi 1.5.2 with `openai-codex/gpt-6-luna` completed a sandboxed
turn in a headless Bean Island match, using Pi’s existing Codex subscription
login with `OPENAI_API_KEY` unset. The account’s Codex backend rejected
`gpt-5.4-mini` as unavailable. Model availability depends on the subscription.

## Local models

`local/MODEL` runs a seat against a local OpenAI-compatible chat-completions
server, such as Ollama or a strata router. Set `AW2_PI_LOCAL_BASE_URL` to the
server’s base URL, including its `/v1` path:

```sh
AW2_PI_LOCAL_BASE_URL=http://127.0.0.1:12082/v1 \
  aw2-lab play ai-vs-ai --sandbox-pi --model local/qwen4-35b-a3b-ud-iq4_xs \
  --thinking off --no-browser
```

With `--thinking` unset, hosted seats keep the launcher `medium` default while
each sandboxed `local/MODEL` seat records `off` on its own (see below); the
example passes `--thinking off` explicitly so the intent is recorded for every
seat without the per-seat warning.

The relay forwards validated chat-completions requests to
`AW2_PI_LOCAL_BASE_URL/chat/completions` and sends no Authorization header:
the local endpoint needs no host-side credential, and the dummy sandbox key
never leaves the relay. The base URL is validated at startup: an http(s) scheme
without credentials, query, or fragment, and a host and port that httpx itself
accepts — a URL that `urlsplit` parses but httpx cannot IDNA-encode (a
non-ASCII hostname, say) fails before a run saves any state, not mid-match. Pi is seeded with `max_tokens` for the output limit,
because Ollama ignores the `max_completion_tokens` field Pi would otherwise
auto-detect from the relay URL. Resume runs that use `local/MODEL` require the
same environment variable. The sandbox still cannot reach the server directly;
only the host-side relay routes to it, and the request policy (function tools
only, no remote file or image references, no legacy prompt or function fields)
still applies. The relay validates exact lowercase keys, and Go-backed servers
such as Ollama decode JSON case-insensitively while keeping the last duplicate,
a body with a key differing only by case (a `Model` twin of `model`, say) or a
lone noncanonical spelling of a policy field (`Tools`, `Content`, …) is
refused instead of forwarded, so the server cannot resolve a field the relay
did not validate. Pi reports no cost data for these models, so tournament and
match cost totals label them unavailable.

Local seats are text-only by default. List a vision-capable model, by name, in
the comma-separated `AW2_PI_LOCAL_VISION` to declare image input; only those
seats accept inline data-URL screenshots, and the relay refuses image parts
for every other local model. Structured content parts must declare a
supported type: vLLM accepts type-less shorthands such as `{"image_url": ...}`
as media and fetches them, so the relay refuses every untyped part instead of
letting the server resolve media the relay never validated. Local models are declared non-reasoning, so an
unset `--thinking` records `off` for each `local/MODEL` seat with a warning
while hosted seats keep the launcher default, instead of recording a level Pi
clamps to off for the whole run; an explicit non-`off` level is still rejected
before the run starts. A mixed hosted/local run therefore keeps its hosted
seats at the launcher default. The match and benchmark records carry the
effective level per seat (`HostSettings.seat_thinking` and the trial's
`seat_thinking`), so each seat keeps its natural default instead of the
launcher keeping a single run-level value honest. Resuming a play run keeps
each saved per-seat level for seats whose model is unchanged; a replaced seat
model re-resolves that seat, a seat that became a sandboxed local seat keeps
the policy level (`off`), and an explicit `--thinking` still takes
precedence.

Recorded levels are requested levels, not guarantees: Pi clamps any model it
declares non-reasoning, so a hosted model Pi's catalog marks non-reasoning
runs at `off` even when the record shows another level. aw2-lab does not track
Pi's per-model capabilities.

`off` governs the recorded level, not the server. The relay sends no thinking
control, so a model that reasons by default on its server keeps reasoning even
at `off`; `tournament run` and `resume` validate the local server settings
before they save a report or append an attempt — resume checks only the seats
of games that can still play, so an eliminated local entrant cannot block a
hosted-only playoff resume — but they cannot force a server to stop thinking. Choose a non-reasoning model variant, or disable thinking
server-side, when a local seat must not reason.

Otherwise Pi assumes a 128,000-token context window and a 16,384-token output
limit, while Ollama and llama.cpp truncate far earlier and silently shift the
prompt. Set `AW2_PI_LOCAL_CONTEXT_WINDOW` and `AW2_PI_LOCAL_MAX_TOKENS` to
the limits the server actually honors (positive integers) so compaction and
output caps match reality; both are validated at startup and seeded into the
generated model entry. Unset values keep the Pi defaults. The generated
compaction settings scale the reserve and recent-history target to the declared
window and keep the retained target 4096 tokens below the compaction threshold,
so the summary, system prompt, and tool definitions still fit the window after
a compaction. When a server still rejects an oversized prompt, the relay
translates recognized context-overflow errors — the llama.cpp, Ollama (both
the legacy runner wording and the llama-server "longer than the context
length" wording), LM Studio, and vLLM-style messages plus Pi's generic
fallbacks — into a fixed "context length exceeded" reply so Pi detects the
overflow, compacts, and retries; JSON-wrapped server errors are decoded
before matching so the anchored exclusions still apply, and the server's raw
error text stays suppressed, HTTP 429 and rate-limit messages keep the
generic status reply so Pi's native retry handling works, and the error probe
runs under a short deadline so a stalling server cannot hang the relay.

Relay unit tests and the opt-in namespace probe cover this path without a
server account. On 2026-12-11 the relay forwarded validated chat-completions
requests, including streaming, to a live strata router serving a Qwen model;
Ollama remains untested.
