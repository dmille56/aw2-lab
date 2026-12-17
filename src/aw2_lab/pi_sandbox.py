"""Bubblewrap policy and host-side HTTP relay for a local Pi player."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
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
from aw2_lab.play_resume import DEFAULT_THINKING, Thinking

_LOG = logging.getLogger(__name__)

SANDBOX_PORT = 43127
SANDBOX_URL = f"http://127.0.0.1:{SANDBOX_PORT}"
SANDBOX_WORK = Path("/work")
OPENAI_RESPONSES = "https://api.openai.com/v1/responses"
CODEX_RESPONSES = "https://chatgpt.com/backend-api/codex/responses"
MAX_RELAY_BODY = 16 * 1024 * 1024
MCP_HEADERS = ("mcp-session-id", "mcp-protocol-version", "last-event-id")
LOCAL_BASE_URL_ENV = "AW2_PI_LOCAL_BASE_URL"
LOCAL_VISION_ENV = "AW2_PI_LOCAL_VISION"
LOCAL_CONTEXT_WINDOW_ENV = "AW2_PI_LOCAL_CONTEXT_WINDOW"
LOCAL_MAX_TOKENS_ENV = "AW2_PI_LOCAL_MAX_TOKENS"

# Local-server error texts signaling context overflow: the ones Pi's
# isContextOverflow() recognizes (pi-ai dist/utils/overflow.js) plus newer
# runner wordings such as Ollama's llama-server prompt-too-long message.
# Translating a match into a fixed message keeps Pi's compact-and-retry
# recovery working behind the relay; the exclusion patterns mirror Pi's so
# rate limiting is never mistaken for overflow.
LOCAL_OVERFLOW_PATTERNS = (
    re.compile(r"exceeds the available context size", re.IGNORECASE),  # llama.cpp
    re.compile(r"prompt too long; exceeded (?:max )?context length", re.IGNORECASE),  # Ollama
    re.compile(r"longer than the context length", re.IGNORECASE),  # Ollama llama-server
    re.compile(r"greater than the context length", re.IGNORECASE),  # LM Studio
    re.compile(r"maximum context length is \d+ tokens", re.IGNORECASE),  # vLLM-style
    re.compile(r"context[_ ]length[_ ]exceeded", re.IGNORECASE),  # generic fallback
    re.compile(r"too many tokens", re.IGNORECASE),  # generic fallback
    re.compile(r"token limit exceeded", re.IGNORECASE),  # generic fallback
)
LOCAL_NON_OVERFLOW_PATTERNS = (
    re.compile(r"rate limit", re.IGNORECASE),
    re.compile(r"too many requests", re.IGNORECASE),
    re.compile(r"^(?:throttling error|service unavailable):", re.IGNORECASE),
)
# The read-disabled relay client (httpx.Timeout(30, read=None)) suits the
# streaming success path, so the error-body probe needs its own deadline;
# a stalled local server then falls back to the generic status reply.
LOCAL_ERROR_PROBE_SECONDS = 5


class LocalServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        # The launcher owns signal handling for its servers and children.
        yield


def sandbox_model(model: str | None) -> tuple[str, str]:
    provider, _, name = (model or "").partition("/")
    if provider not in ("openai", "openai-codex", "local") or not name:
        raise ValueError(
            "Sandboxed Pi requires an explicit openai/MODEL, openai-codex/MODEL, or local/MODEL"
        )
    return provider, name


def local_chat_completions_url(base_url: str | None) -> str:
    endpoint = urlsplit(base_url or "")
    invalid = (
        endpoint.scheme not in ("http", "https")
        or not endpoint.hostname
        or endpoint.username is not None
        or endpoint.password is not None
        or endpoint.query
        or endpoint.fragment
    )
    if not invalid:
        # urlsplit parses the port lazily and accepts hostnames httpx cannot
        # IDNA-encode; validate both here so a malformed server URL fails at
        # startup instead of raising httpx.InvalidURL inside the relay.
        try:
            _ = endpoint.port
            httpx.URL(endpoint.geturl())
        except ValueError, httpx.InvalidURL:
            invalid = True
    if invalid:
        raise ValueError(
            f"Set {LOCAL_BASE_URL_ENV} to an http(s) model server base URL "
            "without credentials, query, fragment, or an invalid host or port"
        )
    return endpoint.geturl().rstrip("/") + "/chat/completions"


def local_vision_models() -> frozenset[str]:
    """Local model names that accept inline images; every other seat stays text-only."""
    raw = os.environ.get(LOCAL_VISION_ENV, "")
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


def local_token_limits() -> tuple[int | None, int | None]:
    """Context window and output cap the local server honors, when the operator sets them.

    Without these, Pi assumes a 128,000-token window and 16,384-token output
    limit while Ollama and llama.cpp truncate far earlier, so compaction
    targets a window the server never had. Unset values keep the Pi defaults.
    """
    limits: list[int | None] = []
    for name in (LOCAL_CONTEXT_WINDOW_ENV, LOCAL_MAX_TOKENS_ENV):
        raw = os.environ.get(name)
        if raw is None:
            limits.append(None)
            continue
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"Set {name} to a positive token count") from None
        if value < 1:
            raise ValueError(f"Set {name} to a positive token count")
        limits.append(value)
    return limits[0], limits[1]


def validate_local_server_config() -> None:
    """Reject malformed operator local-server settings before a run starts.

    Tournament roster preflight runs the same checks PiSandbox.load performs,
    so an unset or invalid AW2_PI_LOCAL_BASE_URL or token limit fails before a
    doomed report is saved or a resume attempt is appended, not mid-match.
    """
    local_chat_completions_url(os.environ.get(LOCAL_BASE_URL_ENV))
    local_token_limits()


LOCAL_THINKING_CONFLICT = (
    "Local sandbox models are declared non-reasoning and Pi clamps their "
    "thinking level to off; use --thinking off when a seat uses local/MODEL"
)


def validate_local_thinking(models: Iterable[str], thinking: str | None) -> None:
    """Reject thinking levels a sandboxed local seat cannot honor.

    Generated local models are declared non-reasoning, and Pi clamps their
    thinking level to off, so any other level would be recorded without effect.

    off governs the recorded level, not the server: the relay sends no thinking
    control, so a model that reasons by default on its server keeps reasoning
    even at off. Choose a non-reasoning model variant, or disable thinking
    server-side, when a local seat must not reason.
    """
    if (
        thinking
        and thinking != "off"
        and any(sandbox_model(model)[0] == "local" for model in models)
    ):
        raise ValueError(LOCAL_THINKING_CONFLICT)


def is_local_model(model: str | None) -> bool:
    """Whether a Pi model string names the sandbox's local provider.

    Rosters may carry any Pi model string, so the provider prefix is read
    leniently; sandbox-only provider validation stays in sandbox_model and
    PiSandbox.load.
    """
    return (model or "").partition("/")[0] == "local"


def resolve_seat_thinking[Seat](
    models: Mapping[Seat, str], thinking: Thinking | None, *, inherited: bool = False
) -> dict[Seat, Thinking]:
    """Return the effective thinking level per seat, keyed like ``models``.

    An unset level keeps the launcher default for hosted seats, but a local
    seat is declared non-reasoning and Pi clamps it to off, so each local
    seat records off on its own instead of downgrading the whole run: a mixed
    hosted/local run keeps hosted seats at the launcher default. An explicit
    non-off level still fails loudly when a local seat is present, because a
    silent clamp would record a level the local seat never runs.

    An inherited level — one a saved run recorded rather than the current
    invocation requesting — resolves per seat even with local seats present:
    the local seats still record off while the other seats keep the inherited
    level.

    The local-seat check reads the provider prefix leniently; see
    is_local_model.
    """
    local = {seat for seat, model in models.items() if is_local_model(model)}
    if thinking is None:
        if local:
            _LOG.warning(
                "Local sandbox models are declared non-reasoning; those seats record "
                "thinking off while hosted seats keep the launcher default."
            )
        hosted: Thinking = DEFAULT_THINKING
    elif thinking == "off":
        hosted = "off"
    else:
        if local:
            if not inherited:
                raise ValueError(LOCAL_THINKING_CONFLICT)
            _LOG.warning(
                "Local sandbox models are declared non-reasoning; those seats record "
                "thinking off while the other seats keep the inherited level."
            )
        hosted = thinking
    return {seat: "off" if seat in local else hosted for seat in models}


def sandbox_model_config(
    provider: str,
    name: str,
    *,
    local_vision: bool = False,
    context_window: int | None = None,
    max_tokens: int | None = None,
) -> dict[str, object]:
    if provider == "openai":
        return {"baseUrl": SANDBOX_URL + "/v1"}
    if provider == "local":
        # A custom provider needs an explicit API. The dummy key makes the model
        # selectable in Pi; the relay drops it and holds no host-side credential.
        # Pi auto-detects request fields from the baseUrl, and the relay URL
        # looks like a standard OpenAI endpoint, but Ollama reads max_tokens and
        # ignores max_completion_tokens. Every supported local server honors
        # max_tokens, so pin the field instead of relying on auto-detection.
        # Only models listed in AW2_PI_LOCAL_VISION advertise image input; a
        # text-only seat receives image placeholders instead of failing turns.
        # Operator-set token limits replace Pi's assumed 128k/16k defaults so
        # compaction and output caps match what the server actually honors.
        model: dict[str, object] = {
            "id": name,
            "input": ["text", "image"] if local_vision else ["text"],
        }
        if context_window is not None:
            model["contextWindow"] = context_window
        if max_tokens is not None:
            model["maxTokens"] = max_tokens
        return {
            "baseUrl": SANDBOX_URL + "/v1",
            "api": "openai-completions",
            "apiKey": "aw2-relay",
            "compat": {"maxTokensField": "max_tokens"},
            "models": [model],
        }
    # Pi extracts an account claim before sending a Codex request. The unsigned
    # placeholder is only used on loopback. The relay supplies the actual credentials.
    claims = base64.b64encode(b'{"https://api.openai.com/auth":{"chatgpt_account_id":"aw2-relay"}}')
    return {"baseUrl": SANDBOX_URL, "apiKey": f"e30.{claims.decode()}.aw2-relay"}


@dataclass(frozen=True)
class LocalProvider:
    """A local OpenAI-compatible chat-completions server that needs no host-side key."""

    chat_completions_url: str
    vision_models: frozenset[str] = frozenset()


@dataclass(frozen=True)
class PiSandbox:
    bubblewrap: str
    executable: Path
    python: Path
    closure: tuple[str, ...]
    provider_auth: dict[str, SecretStr | CodexAuth | LocalProvider]

    @classmethod
    def load(cls, executable: str, models: Iterable[str]) -> PiSandbox:
        bubblewrap = shutil.which("bwrap")
        nix_store = shutil.which("nix-store")
        if sys.platform != "linux" or not bubblewrap or not nix_store:
            raise ValueError("Sandboxed Pi requires Linux, Bubblewrap, and Nix")
        pi = Path(executable).resolve(strict=True)
        providers = {sandbox_model(model)[0] for model in models}
        provider_auth: dict[str, SecretStr | CodexAuth | LocalProvider] = {}
        if "openai" in providers:
            api_key = os.environ.get("OPENAI_API_KEY")
            if not api_key or any(char.isspace() for char in api_key):
                raise ValueError("Set OPENAI_API_KEY in the launcher environment for sandboxed Pi")
            provider_auth["openai"] = SecretStr(api_key)
        if "openai-codex" in providers:
            provider_auth["openai-codex"] = CodexAuth.load(pi)
        if "local" in providers:
            provider_auth["local"] = LocalProvider(
                local_chat_completions_url(os.environ.get(LOCAL_BASE_URL_ENV)),
                local_vision_models(),
            )
            # Reject malformed limits at startup instead of mid-match.
            local_token_limits()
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


def ambiguous_keys(value: object) -> bool:
    """True when any object in value holds two keys differing only by case.

    Exact-key validation cannot police such bodies: Go-backed servers decode
    JSON case-insensitively, preferring exact matches but keeping the last
    duplicate, so a server can resolve a field the relay never validated.
    """
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            folded: set[str] = set()
            for key, child in item.items():
                fold = key.casefold()
                if fold in folded:
                    return True
                folded.add(fold)
                pending.append(child)
        elif isinstance(item, list):
            pending.extend(item)
    return False


# Field names the local request policy inspects. A server decoding JSON
# case-insensitively must never see another spelling of them, or it resolves
# content the relay's exact-spelling lookups skipped validating.
POLICY_KEYS = frozenset(
    (
        "model",
        "messages",
        "tools",
        "prompt",
        "functions",
        "function_call",
        "content",
        "type",
        "image_url",
        "url",
    )
)


def noncanonical_policy_key(value: object) -> bool:
    """True when any object in value spells a policy field name noncanonically.

    A lone "Tools" or "Content" passes the duplicate-key check, yet a Go-backed
    server still resolves it case-insensitively while the relay's
    exact-spelling lookups skip validating what it carries.
    """
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                fold = key.casefold()
                if fold in POLICY_KEYS and key != fold:
                    return True
                pending.append(child)
        elif isinstance(item, list):
            pending.extend(item)
    return False


def local_error_messages(text: str) -> list[str]:
    """Candidate error strings for the local-server overflow pattern checks.

    Local servers wrap errors in JSON ({"error": "..."} for Ollama or
    {"error": {"message": "..."}} for OpenAI-style servers); anchored
    exclusions must see the decoded message rather than the JSON wrapper.
    Plain text and JSON without message fields fall back to the raw text.
    """
    try:
        payload = json.loads(text)
    except ValueError:
        return [text]
    messages: list[str] = []
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, str):
            messages.append(error)
        elif isinstance(error, dict) and isinstance(error.get("message"), str):
            messages.append(error["message"])
        if isinstance(payload.get("message"), str):
            messages.append(payload["message"])
    return messages or [text]


def local_body(body: bytearray, model: str, allow_images: bool) -> bytes | None:
    payload = json.loads(body)
    if not isinstance(payload, dict) or payload.get("model") != model:
        return None
    # The server only ever sees the exact keys validated here: bodies with a
    # case-variant twin of any key, a noncanonical spelling of a policy field,
    # or a legacy field in any casing are refused instead of forwarded.
    if (
        ambiguous_keys(payload)
        or noncanonical_policy_key(payload)
        or any(name.casefold() in ("prompt", "functions", "function_call") for name in payload)
    ):
        return None
    tools = payload.get("tools", [])
    if not isinstance(tools, list) or any(
        not isinstance(tool, dict) or tool.get("type") != "function" for tool in tools
    ):
        return None
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return None
    # Text-only seats refuse images to mirror their declared capabilities. For
    # vision seats, inline screenshots are allowed; block references that make
    # the server fetch files or URLs.
    parts = [
        message.get("content")
        for message in messages
        if isinstance(message, dict) and isinstance(message.get("content"), (list, str))
    ]
    while parts:
        part = parts.pop()
        if isinstance(part, list):
            parts.extend(part)
        elif isinstance(part, dict):
            # Every structured part must declare a supported type: servers
            # accept type-less shorthands (vLLM parses a bare "image_url" as
            # media and fetches it), which would slip past both image gates.
            kind = part.get("type")
            if kind not in ("text", "image_url"):
                return None
            if kind == "image_url":
                if not allow_images:
                    return None
                image_url = part.get("image_url")
                url = image_url.get("url", "") if isinstance(image_url, dict) else image_url
                if not str(url).startswith("data:image/"):
                    return None
                # The validated interior is opaque; walking it would see the
                # "url" dict as an untyped part.
            else:
                # Text parts carry strings; the deep walk still catches media
                # hidden at unexpected depths.
                parts.extend(part.values())
    return json.dumps(payload, allow_nan=False).encode()


def relay_app(
    client: httpx.AsyncClient,
    mcp_url: str,
    token: str,
    provider_auth: SecretStr | CodexAuth | LocalProvider,
    model: str,
) -> Starlette:
    is_codex = isinstance(provider_auth, CodexAuth)
    is_local = isinstance(provider_auth, LocalProvider)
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
        # Local model servers are unauthenticated; the relay sends no key for them.
        credential: str | None = None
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
                provider_content = (
                    local_body(body, model, model in provider_auth.vision_models)
                    if isinstance(provider_auth, LocalProvider)
                    else provider_body(body, model)
                )
            except ValueError, RecursionError, EOFError, zstd.ZstdError:
                return Response(status_code=400)
            if provider_content is None:
                return Response(status_code=403)
            content = provider_content
            if isinstance(provider_auth, LocalProvider):
                url = provider_auth.chat_completions_url
            elif isinstance(provider_auth, CodexAuth):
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
        headers.update(codex_headers, **{"accept-encoding": "identity"})
        if credential is not None:
            headers["authorization"] = f"Bearer {credential}"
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
            source = "Local model server" if is_local else "OpenAI relay upstream"
            message = f"{source} returned HTTP {upstream.status_code}"
            # A 429 keeps the generic reply so Pi's native rate-limit handling
            # (the forwarded Retry-After) works instead of compacting on a
            # misleading overflow signal.
            if is_local and upstream.status_code != 429:
                # Pi detects context overflow from the error text and compacts-
                # and-retries; translate a recognized local overflow into a fixed
                # signal without echoing the server's raw error details. The read
                # runs under a short deadline, and an expired probe falls back to
                # the generic reply instead of stalling the relay.
                text = ""
                try:
                    async with asyncio.timeout(LOCAL_ERROR_PROBE_SECONDS):
                        error_body = bytearray()
                        async for chunk in upstream.aiter_bytes():
                            error_body.extend(chunk)
                            if len(error_body) >= 8192:
                                break
                        text = error_body.decode("utf-8", "replace")
                except httpx.HTTPError, TimeoutError:
                    pass
                error_messages = local_error_messages(text)
                if not any(
                    pattern.search(item)
                    for pattern in LOCAL_NON_OVERFLOW_PATTERNS
                    for item in error_messages
                ) and any(
                    pattern.search(item)
                    for pattern in LOCAL_OVERFLOW_PATTERNS
                    for item in error_messages
                ):
                    message = f"{source} context length exceeded"
            await upstream.aclose()
            response_headers.pop("content-type", None)
            return JSONResponse(
                {"error": {"message": message}},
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
            Route(
                "/v1/chat/completions"
                if is_local
                else "/codex/responses"
                if is_codex
                else "/v1/responses",
                forward,
                methods=["POST"],
            ),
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
