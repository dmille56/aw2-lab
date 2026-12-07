"""Bubblewrap policy and host-side HTTP relay for a local Pi player."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
from collections.abc import AsyncIterator, Iterable, Iterator
from compression import zstd
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx
import uvicorn
from pydantic import SecretStr
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from aw2_lab.pi_auth import CodexAuth, PiAuthError

SANDBOX_PORT = 43127
SANDBOX_URL = f"http://127.0.0.1:{SANDBOX_PORT}"
SANDBOX_WORK = Path("/work")
OPENAI_RESPONSES = "https://api.openai.com/v1/responses"
CODEX_RESPONSES = "https://chatgpt.com/backend-api/codex/responses"
MAX_RELAY_BODY = 16 * 1024 * 1024
MCP_HEADERS = ("mcp-session-id", "mcp-protocol-version", "last-event-id")


class LocalServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        # The launcher owns signal handling for its servers and children.
        yield


def sandbox_model(model: str | None) -> tuple[str, str]:
    provider, _, name = (model or "").partition("/")
    if provider not in ("openai", "openai-codex") or not name:
        raise ValueError("Sandboxed Pi requires an explicit openai/MODEL or openai-codex/MODEL")
    return provider, name


def sandbox_model_config(provider: str) -> dict[str, str]:
    if provider == "openai":
        return {"baseUrl": SANDBOX_URL + "/v1"}
    # Pi extracts an account claim before sending a Codex request. The unsigned
    # placeholder is only used on loopback. The relay supplies the actual credentials.
    claims = base64.b64encode(b'{"https://api.openai.com/auth":{"chatgpt_account_id":"aw2-relay"}}')
    return {"baseUrl": SANDBOX_URL, "apiKey": f"e30.{claims.decode()}.aw2-relay"}


@dataclass(frozen=True)
class PiSandbox:
    bubblewrap: str
    executable: Path
    python: Path
    closure: tuple[str, ...]
    provider_auth: dict[str, SecretStr | CodexAuth]

    @classmethod
    def load(cls, executable: str, models: Iterable[str]) -> PiSandbox:
        bubblewrap = shutil.which("bwrap")
        nix_store = shutil.which("nix-store")
        if sys.platform != "linux" or not bubblewrap or not nix_store:
            raise ValueError("Sandboxed Pi requires Linux, Bubblewrap, and Nix")
        pi = Path(executable).resolve(strict=True)
        providers = {sandbox_model(model)[0] for model in models}
        provider_auth: dict[str, SecretStr | CodexAuth] = {}
        if "openai" in providers:
            api_key = os.environ.get("OPENAI_API_KEY")
            if not api_key or any(char.isspace() for char in api_key):
                raise ValueError("Set OPENAI_API_KEY in the launcher environment for sandboxed Pi")
            provider_auth["openai"] = SecretStr(api_key)
        if "openai-codex" in providers:
            provider_auth["openai-codex"] = CodexAuth.load(pi)
        # Use the base interpreter. A development Python wrapper can reference every package.
        python_root = Path(asyncio.__file__).resolve().parents[3]
        python = python_root / "bin" / f"python{sys.version_info.major}.{sys.version_info.minor}"
        if any(path.parts[:3] != ("/", "nix", "store") for path in (pi, python)):
            raise ValueError("Sandboxed Pi requires a Pi executable and Python from the Nix store")
        roots = sorted({str(Path(*path.parts[:4])) for path in (pi, python)})
        try:
            result = subprocess.run(
                [nix_store, "--query", "--requisites", *roots],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise ValueError(
                "Timed out resolving the Nix runtime closure for sandboxed Pi"
            ) from error
        closure = tuple(result.stdout.splitlines())
        if result.returncode or not set(roots).issubset(closure):
            raise ValueError("Cannot resolve the Nix runtime closure for sandboxed Pi")
        return cls(bubblewrap, pi, python, closure, provider_auth)

    async def check_provider_auth(self) -> None:
        for credential in self.provider_auth.values():
            if isinstance(credential, CodexAuth):
                await credential.credential()

    def command(self, command: list[str], directory: Path, relay_socket: Path) -> list[str]:
        arguments = [
            self.bubblewrap,
            "--unshare-all",
            "--unshare-user",
            "--disable-userns",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--tmpfs",
            "/home/pi",
            "--setenv",
            "HOME",
            "/home/pi",
            "--setenv",
            "PATH",
            f"{self.executable.parent}:{self.python.parent}",
            "--setenv",
            "PI_CODING_AGENT_DIR",
            str(SANDBOX_WORK / "agent"),
            "--setenv",
            "OPENAI_API_KEY",
            "aw2-relay",
            "--setenv",
            "PI_SKIP_VERSION_CHECK",
            "1",
            "--setenv",
            "PI_TELEMETRY",
            "0",
            "--tmpfs",
            str(SANDBOX_WORK / "agent"),
            "--bind",
            str(directory / "sessions"),
            str(SANDBOX_WORK / "sessions"),
            "--ro-bind",
            str(relay_socket),
            "/relay.sock",
            "--chdir",
            str(SANDBOX_WORK),
        ]
        for name in ("aw2-tool-pacing.js", "mcp.json", "models.json", "settings.json"):
            arguments.extend(
                ("--ro-bind", str(directory / "agent" / name), str(SANDBOX_WORK / "agent" / name))
            )
        for path in self.closure:
            arguments.extend(("--ro-bind", path, path))
        return [
            *arguments,
            "--ro-bind",
            str(Path(__file__).with_name("pi_bridge.py").resolve()),
            "/bridge.py",
            "--",
            str(self.python),
            "-IS",
            "/bridge.py",
            str(SANDBOX_PORT),
            *command,
        ]


def provider_body(body: bytearray, model: str) -> bytes | None:
    payload = json.loads(body)
    if not isinstance(payload, dict) or payload.get("model") != model:
        return None
    if any(name in payload for name in ("prompt", "conversation", "previous_response_id")):
        return None
    tools = payload.get("tools", [])
    if not isinstance(tools, list) or any(
        not isinstance(tool, dict) or tool.get("type") != "function" for tool in tools
    ):
        return None
    # Inline screenshots are allowed. Block references that make OpenAI fetch files or URLs.
    parts = [payload.get("input")]
    while parts:
        part = parts.pop()
        if isinstance(part, list):
            parts.extend(part)
        elif isinstance(part, dict):
            if part.get("type") in ("input_file", "item_reference") or (
                part.get("type") == "input_image"
                and not str(part.get("image_url", "")).startswith("data:image/")
            ):
                return None
            parts.extend(part.values())
    payload["store"] = False
    return json.dumps(payload, allow_nan=False).encode()


def relay_app(
    client: httpx.AsyncClient,
    mcp_url: str,
    token: str,
    provider_auth: SecretStr | CodexAuth,
    model: str,
) -> Starlette:
    is_codex = isinstance(provider_auth, CodexAuth)
    endpoint = urlsplit(mcp_url)
    if (
        endpoint.scheme != "http"
        or endpoint.hostname not in {"localhost", "127.0.0.1", "::1"}
        or endpoint.path != "/mcp/"
        or endpoint.username is not None
        or endpoint.query
        or endpoint.fragment
    ):
        raise ValueError("Sandboxed Pi requires a local /mcp/ endpoint")
    # Avoid host DNS resolution even when the example was configured with localhost.
    if endpoint.hostname == "localhost":
        endpoint = endpoint._replace(netloc=f"127.0.0.1:{endpoint.port or 80}")

    async def forward(request: Request) -> Response:
        if request.scope["query_string"]:
            return Response(status_code=400)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_RELAY_BODY:
                return Response(status_code=413)
            body.extend(chunk)

        request_headers: tuple[str, ...] = ("accept", "content-type")
        codex_headers = {}
        is_mcp = request.scope["path"] == "/mcp/"
        if is_mcp:
            if request.method == "HEAD":
                return Response(status_code=405, headers={"allow": "GET, POST, DELETE"})
            url, credential = endpoint.geturl(), token
            request_headers += MCP_HEADERS
            content = bytes(body)
        else:
            try:
                encoding = request.headers.get("content-encoding", "identity")
                if is_codex and encoding == "zstd":
                    with zstd.ZstdFile(
                        BytesIO(body), options={zstd.DecompressionParameter.window_log_max: 24}
                    ) as compressed:
                        body = bytearray(compressed.read(MAX_RELAY_BODY + 1))
                    if len(body) > MAX_RELAY_BODY:
                        return Response(status_code=413)
                elif encoding != "identity":
                    return Response(status_code=415)
                provider_content = provider_body(body, model)
            except ValueError, RecursionError, EOFError, zstd.ZstdError:
                return Response(status_code=400)
            if provider_content is None:
                return Response(status_code=403)
            content = provider_content
            if isinstance(provider_auth, CodexAuth):
                url = CODEX_RESPONSES
                try:
                    access, account_id = await provider_auth.credential()
                except OSError, PiAuthError:
                    return JSONResponse(
                        {
                            "error": {
                                "message": "Codex login unavailable. Recheck Pi's /login openai-codex."
                            }
                        },
                        status_code=401,
                    )
                credential = access.get_secret_value()
                codex_headers = {
                    "chatgpt-account-id": account_id,
                    "openai-beta": "responses=experimental",
                    "originator": "pi",
                }
            else:
                url, credential = OPENAI_RESPONSES, provider_auth.get_secret_value()

        headers = {
            name: request.headers[name] for name in request_headers if name in request.headers
        }
        headers.update(
            codex_headers, authorization=f"Bearer {credential}", **{"accept-encoding": "identity"}
        )
        try:
            upstream = await client.send(
                client.build_request(request.method, url, headers=headers, content=content),
                stream=True,
                follow_redirects=False,
            )
        except httpx.HTTPError:
            return Response(status_code=502)
        response_headers = {
            name: upstream.headers[name]
            for name in ("content-type", "mcp-session-id", "retry-after", "x-request-id")
            if name in upstream.headers
        }
        if not is_mcp and upstream.is_error:
            # Provider auth errors can echo credential details. Surface status and request ID.
            await upstream.aclose()
            response_headers.pop("content-type", None)
            return JSONResponse(
                {
                    "error": {
                        "message": f"OpenAI relay upstream returned HTTP {upstream.status_code}"
                    }
                },
                upstream.status_code,
                headers=response_headers,
            )

        async def stream() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream.aiter_bytes():
                    yield chunk
            finally:
                await upstream.aclose()

        return StreamingResponse(stream(), upstream.status_code, headers=response_headers)

    app = Starlette(
        routes=[
            Route("/mcp/", forward, methods=["GET", "POST", "DELETE"]),
            Route("/codex/responses" if is_codex else "/v1/responses", forward, methods=["POST"]),
        ]
    )
    app.router.redirect_slashes = False
    return app


@asynccontextmanager
async def sandbox_relay(
    sandbox: PiSandbox, *, mcp_url: str, token: str, model: str
) -> AsyncIterator[Path]:
    provider, model_name = sandbox_model(model)
    # Keep the socket path short even when a saved run is deeply nested.
    with TemporaryDirectory(prefix="aw2-pi-", dir="/tmp") as directory:
        path = Path(directory) / "relay.sock"
        async with httpx.AsyncClient(
            trust_env=False, timeout=httpx.Timeout(30, read=None)
        ) as client:
            app = relay_app(client, mcp_url, token, sandbox.provider_auth[provider], model_name)
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(path))
                path.chmod(0o600)
                server = LocalServer(
                    uvicorn.Config(
                        app,
                        access_log=False,
                        log_level="warning",
                        lifespan="off",
                        ws="none",
                        proxy_headers=False,
                        timeout_graceful_shutdown=1,
                    )
                )
                task = asyncio.create_task(server.serve(sockets=[listener]))
                try:
                    while not server.started:
                        if task.done():
                            task.result()
                            raise OSError("Pi sandbox relay failed to start")
                        await asyncio.sleep(0.01)
                    yield path
                finally:
                    server.should_exit = True
                    await task
