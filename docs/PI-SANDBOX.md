# Pi sandbox

`--sandbox-pi` enables Bubblewrap for AI seats in `aw2-lab play`,
`aw2-lab tournament run`, `aw2-lab benchmark run`, and `examples/pi_host.py`.
Play and tournament resumes retain the saved setting. An existing play run
can opt in on resume. The browser, match server, and mGBA keep running in the
launcher’s normal environment.

## Requirements

Use Linux with user and network namespaces enabled, Bubblewrap with
`--disable-userns` support, Nix Python, and a Nix-installed Pi executable with
built-in MCP (verified with Pi 1.5.2). The project Nix environment supplies
Python and Bubblewrap. Select the packaged Pi executable with `--pi-bin` if
your normal `pi` is a wrapper that accesses host paths. Supply `OPENAI_API_KEY`
to the launcher and explicitly choose an `openai/MODEL` that uses the Responses
API. Pi OAuth or subscription logins, custom endpoints, and other providers are
outside this implementation.

```sh
aw2-lab play ai-vs-ai --sandbox-pi --model openai/gpt-6-luna \
  --no-browser --max-ai-turns 2
```

The launcher fails if it cannot start Bubblewrap. Enabling the flag does not
fall back to running Pi directly.

## Policy

Pi runs in separate user, PID, IPC, and network namespaces, with further user
namespace creation disabled. It starts with an allowlisted environment, a
temporary home, and a temporary Pi configuration directory seeded with three
read-only files. It can read its Nix runtime dependencies and write to its own
session directory and temporary storage. It cannot see the host home, project,
ROM, checkpoints, or another seat’s session directory.

The sandbox has a loopback listener connected to a single Unix socket mounted
from the launcher. The relay accepts Streamable HTTP MCP requests to the local
AW2 endpoint and POST requests to the OpenAI Responses endpoint for the
selected model. The relay applies the assigned AW2 player token and the OpenAI
API key on the host side. Pi receives a dummy provider key and no player token.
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
host AW2 port and an external IP fail.

On 2026-12-06, Pi 1.5.2 and `openai/gpt-6-luna` completed two sandboxed turns
in a headless Bean Island match. Slot 1 completed four purchases and an end
turn. The saved match was resumed without repeating `--sandbox-pi` and Slot 2
completed a purchase and an end turn. Both runs received streamed model output
and completed their AW2 commands through the relay.
