"""Resolve sandbox provider credentials on the host."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import SecretStr

LOGIN_REQUIRED = "Sign in to Codex using Pi's /login openai-codex"
AUTH_FAILED = "Pi could not resolve the Codex login. Check Pi's /login openai-codex and try again"


class PiAuthError(ValueError):
    """A credential could not be resolved safely."""


@dataclass
class CodexAuth:
    executable: Path
    auth_path: Path
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    @classmethod
    def load(cls, executable: Path) -> CodexAuth:
        agent = Path(os.environ.get("PI_CODING_AGENT_DIR", Path.home() / ".pi/agent"))
        auth_path = agent.expanduser().absolute() / "auth.json"
        if not auth_path.is_file():
            raise PiAuthError(LOGIN_REQUIRED)
        return cls(executable, auth_path)

    async def credential(self) -> tuple[SecretStr, str]:
        # Serialize the host helpers for this launcher. Pi also locks the shared store
        # during refresh, including when another launcher or an interactive Pi uses it.
        async with self._lock:
            return await self._resolve()

    async def _resolve(self) -> tuple[SecretStr, str]:
        with TemporaryDirectory(prefix="aw2-pi-auth-") as workspace:
            extension = Path(__file__).with_name("pi_codex_auth.js").resolve()
            process = await asyncio.create_subprocess_exec(
                str(self.executable),
                "--mode",
                "rpc",
                "--no-session",
                "--no-extensions",
                "--no-skills",
                "--no-prompt-templates",
                "--no-context-files",
                "--no-approve",
                "--no-themes",
                "--no-builtin-tools",
                "--extension",
                str(extension),
                cwd=workspace,
                env={
                    "HOME": workspace,
                    "PI_CODING_AGENT_DIR": workspace,
                    "AW2_PI_AUTH_PATH": str(self.auth_path),
                    "PI_OFFLINE": "1",
                    "PI_SKIP_VERSION_CHECK": "1",
                    "PI_TELEMETRY": "0",
                },
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                output, _ = await asyncio.wait_for(process.communicate(), timeout=30)
            except TimeoutError:
                raise PiAuthError("Timed out resolving Pi's Codex login") from None
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
        if process.returncode == 2:
            raise PiAuthError(LOGIN_REQUIRED)
        if process.returncode:
            raise PiAuthError(AUTH_FAILED)
        try:
            credential = json.loads(output)
        except ValueError, RecursionError:
            raise PiAuthError(AUTH_FAILED) from None
        if (
            not isinstance(credential, list)
            or len(credential) != 2
            or any(
                not isinstance(value, str)
                or not value
                or not all(33 <= ord(c) <= 126 for c in value)
                for value in credential
            )
        ):
            raise PiAuthError(AUTH_FAILED)
        token, account_id = credential
        return SecretStr(token), account_id
