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
`openai/MODEL` for API-key authentication or `openai-codex/MODEL` for a
Codex subscription login.

```sh
aw2-lab play ai-vs-ai --sandbox-pi --model openai-codex/gpt-6-luna \
  --no-browser --max-ai-turns 2
```

`openai` uses `OPENAI_API_KEY` and `openai-codex` uses the existing login saved
by Pi’s `/login openai-codex`. Choose a Codex model available to that login.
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
API or Codex endpoint. The relay applies the assigned AW2 player token and the
OpenAI API key or Codex credentials on the host side. A host-side Pi helper in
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

## Future work

TODO: support local models for sandboxed Pi seats, such as models served by
strata or Ollama. Today the launcher only accepts `openai/MODEL` and
`openai-codex/MODEL`, and the relay forwards Responses requests only to the
OpenAI API or Codex endpoints. Supporting a local provider would require
accepting a local base URL/provider prefix, deciding credential policy for
unauthenticated local endpoints (likely no host-side key), and confirming the
sandbox network policy still blocks the host AW2 port and external IPs while
permitting the relay route to the local server.
