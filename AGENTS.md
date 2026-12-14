# Repository Guidelines

## Project Structure

- `src/aw2_lab/` contains the Python package. Keep the CLI in `cli.py` and HTTP handling
  in `api/`. Keep emulator transport, state decoding, match logic, the SDK, and MCP in
  their respective modules.
- `lua/` contains the mGBA bridge. `prototypes/client/` contains the React web client
  and Tauri desktop shell. Python tests live in `tests/`, and Lua tests in `tests/lua/`.
- Use [the project plan](docs/PLAN.md) for architecture and the `docs/MILESTONE-*.org`
  files for progress. For interface changes, consult the [HTTP API](docs/HTTP-API.md),
  [Python SDK](docs/PYTHON-SDK.md), or [MCP tools](docs/MCP-TOOLS.md) documentation.

AW2 running in mGBA is authoritative for gameplay outcomes, and the server owns command
execution.

## Development

- Use `nix shell` for the packaged tools and `nix develop` from the repository root for
  checkout development. The development shell puts `src/` on `PYTHONPATH` and provides
  Ruff and pytest.
- In the development shell, start the API with `python -m aw2_lab --rom /path/to/aw2.gba`.
  You can set `AW2_ROM_PATH` instead of passing `--rom`. The default address is
  `127.0.0.1:43127`, configurable with `--host` and `--port`.
- Use `pytest` for Python tests and `nix build` for the default package and its build
  checks.

Use four spaces for Python indentation, descriptive `snake_case` names for modules,
functions, and variables, and `PascalCase` for classes. Follow the Ruff settings in
`pyproject.toml` (100-character lines, Python 3.14 target) and prefer typed interfaces at
module boundaries.

## Verification

- Add Python tests as `tests/test_*.py`. Cover observable behavior and error paths when
  adding functionality. Keep default tests ROM-independent. Follow
  [the verification guide](docs/VERIFICATION.md) for opt-in tests using a local ROM and
  the pinned mGBA build. Report whether live mGBA behavior was verified.
- Before completing a change, run `pre-commit run --all-files`. If tools or libraries
  are missing, retry with `nix develop -c pre-commit run --all-files`. Fix failures and
  rerun the full command. Report any check that remains blocked.
- Run `nix run .#check-client` for client changes. When shared Python v1 models change,
  follow the [client README](prototypes/client/README.md#frontend-development-and-generated-contracts)
  to regenerate and review the client schemas, types, and validators.
- Git-backed Nix flakes and `pre-commit run --all-files` omit untracked files. Stage new
  files before relying on those checks to cover them. Run relevant checks directly
  for files still untracked and report any flake validation that could not include them.

## Commit & Pull Request Guidelines

Stage the changes for review and run pre-commit. After it passes, open a Plannotator
review of the staged diff with `plannotator-agent review` using the `plannotator-review`
skill. Apply every actionable annotation, stage the updated changes, rerun verification,
and open a new review until no actionable findings remain. Summarize the diff and
commit only after the user reviews and explicitly approves it. This applies to every
commit, including documentation-only and one-line changes.

Keep commits focused and use short, lowercase action-oriented summaries. Pull requests
should explain the change, list checks and results, link related issues when applicable,
and include screenshots for visual changes only. Call out behavior that remains planned
or unverified against mGBA.

## Security & Local Configuration

Keep ROMs, save states, credentials, and machine-specific paths out of Git and the Nix
store. Do not add secrets to flakes, tests, or documentation.
