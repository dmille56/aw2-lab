"""Prepare or launch an isolated local Pi host for one AW2 player."""

import argparse
import asyncio
import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from aw2_lab.ai_host import prepare_pi
from aw2_lab.match_contract import PlayerSlot
from aw2_lab.pi_sandbox import PiSandbox, sandbox_model, sandbox_relay

ROOT = Path(__file__).resolve().parents[1]


async def run_sandboxed(
    sandbox: PiSandbox,
    command: list[str],
    directory: Path,
    url: str,
    token: str,
    model: str,
    *,
    check: bool,
) -> int:
    await sandbox.check_provider_auth()
    async with sandbox_relay(sandbox, mcp_url=url, token=token, model=model) as relay:
        process = await asyncio.create_subprocess_exec(
            *sandbox.command(command, directory, relay), env={}, start_new_session=True
        )
        try:
            return await asyncio.wait_for(process.wait(), 120 if check else None)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--match-id", type=UUID, required=True)
    parser.add_argument("--slot", choices=("slot_1", "slot_2"), required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--url", default="http://127.0.0.1:43127/mcp/")
    parser.add_argument("--model", help="Pi provider/model identifier; otherwise choose in Pi")
    parser.add_argument("--pi-bin", default="pi", help="Pi executable (version 1.5.0 verified)")
    parser.add_argument("--sandbox-pi", action="store_true", help="isolate Pi with Bubblewrap")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument(
        "--check", action="store_true", help="Discover MCP tools without a model call"
    )
    args = parser.parse_args()
    url = urlsplit(args.url)
    if (
        url.scheme != "http"
        or url.hostname not in {"127.0.0.1", "localhost", "::1"}
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or url.path.rstrip("/") != "/mcp"
    ):
        parser.error("--url must be a loopback HTTP /mcp endpoint without credentials or query")
    try:
        if args.token_file.stat().st_mode & 0o077:
            parser.error("player token file must be private (chmod 600)")
        token = args.token_file.read_text().strip()
    except OSError:
        parser.error("cannot read player token file")
    if not 32 <= len(token) <= 128 or any(c.isspace() for c in token):
        parser.error("player token must contain 32–128 non-whitespace characters")

    run_dir = ROOT / ".local" / "aw2-pi" / str(args.match_id) / args.slot
    if args.sandbox_pi:
        try:
            sandbox_model(args.model)
            assert args.model is not None
            model = args.model
        except ValueError as error:
            parser.error(str(error))
        run_dir /= "sandbox"
    mcp_url = f"http://{url.netloc}/mcp/" if args.sandbox_pi else args.url
    command, env = prepare_pi(
        run_dir,
        url=mcp_url,
        token=token,
        match_id=args.match_id,
        slot=PlayerSlot(args.slot),
        executable=args.pi_bin,
        model=args.model,
        prompt=(ROOT / "examples" / "pi-host" / "system.md").read_text(),
        # The example host demonstrates the full MCP surface; the launcher
        # profiles (compact default) apply to aw2-lab play and tournaments.
        mcp_profile="standard",
        sandboxed=args.sandbox_pi,
    )
    if args.prepare_only:
        print(f"Prepared Pi host: {run_dir}")
        return 0
    executable = shutil.which(args.pi_bin)
    if executable is None:
        parser.error("Pi executable not found; install Pi or pass --pi-bin")
    try:
        identity_url = f"http://{url.netloc}/v1/matches/{args.match_id}/identity"
        response = httpx.get(
            identity_url, headers={"Authorization": f"Bearer {token}"}, timeout=10, trust_env=False
        )
        response.raise_for_status()
        identity = response.json()
    except httpx.HTTPError, ValueError:
        parser.error("cannot verify player identity; check server, match ID, and token file")
    if (
        identity.get("role") != "player"
        or identity.get("match_id") != str(args.match_id)
        or identity.get("player_slot") != args.slot
    ):
        parser.error("token does not identify the assigned match/player slot")
    if args.sandbox_pi:
        try:
            sandbox = PiSandbox.load(executable, [model])
            command[0] = str(sandbox.executable)
            if args.check:
                command = [command[0], "mcp", "list", "--json"]
            return asyncio.run(
                run_sandboxed(sandbox, command, run_dir, mcp_url, token, model, check=args.check)
            )
        except (OSError, ValueError, TimeoutError) as error:
            parser.error(str(error))
    if args.check:
        return subprocess.run(
            [executable, "mcp", "list", "--json"], cwd=run_dir, env=env, check=False, timeout=120
        ).returncode
    command[0] = executable
    os.chdir(run_dir)
    os.execvpe(executable, command, env)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
