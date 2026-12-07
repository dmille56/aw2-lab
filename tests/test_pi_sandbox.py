"""Exercise the Pi relay without a provider account and opt in to real namespaces."""

import asyncio
import base64
import json
import os
import shutil
import sys
import time
from compression import zstd
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from aw2_lab.ai_host import prepare_pi
from aw2_lab.match_contract import PlayerSlot
from aw2_lab.pi_auth import CodexAuth, PiAuthError
from aw2_lab.pi_sandbox import (
    CODEX_RESPONSES,
    OPENAI_RESPONSES,
    SANDBOX_URL,
    PiSandbox,
    relay_app,
    sandbox_relay,
)


@pytest.mark.anyio
async def test_relay_targets_only_aw2_and_selected_model():
    sent = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "mcp-session-id": "session"},
            content=b"data: allowed\n\n",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        app = relay_app(
            client, "http://localhost:39212/mcp/", "player-key", SecretStr("api-key"), "model-a"
        )
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=app)
        ) as local:
            mcp = await local.post(
                "/mcp/",
                json={"method": "tools/call"},
                headers={
                    "Authorization": "Bearer client-supplied",
                    "MCP-Session-ID": "old-session",
                    "X-Forwarded-Host": "example.com",
                },
            )
            assert mcp.headers["mcp-session-id"] == "session"
            assert mcp.content == b"data: allowed\n\n"
            assert (await local.get("/v1/matches")).status_code == 404
            assert (await local.get("/mcp/?target=elsewhere")).status_code == 400
            assert (await local.delete("/v1/responses")).status_code == 405
            for payload in (
                {"model": "other"},
                {
                    "model": "model-a",
                    "tools": [{"type": "mcp", "server_url": "https://example.com"}],
                },
                {"model": "model-a", "prompt": {"id": "saved-prompt"}},
                {
                    "model": "model-a",
                    "input": [{"type": "input_image", "image_url": "https://example.com/image"}],
                },
            ):
                assert (await local.post("/v1/responses", json=payload)).status_code == 403
            result = await local.post(
                "/v1/responses",
                json={"model": "model-a", "input": "test", "stream": True, "store": True},
            )
            assert result.headers["content-type"] == "text/event-stream"
            assert result.content == b"data: allowed\n\n"

    mcp_request, provider_request = sent
    assert str(mcp_request.url) == "http://127.0.0.1:39212/mcp/"
    assert mcp_request.headers["authorization"] == "Bearer player-key"
    assert mcp_request.headers["mcp-session-id"] == "old-session"
    assert "x-forwarded-host" not in mcp_request.headers
    assert str(provider_request.url) == OPENAI_RESPONSES
    assert provider_request.headers["authorization"] == "Bearer api-key"
    assert json.loads(provider_request.content)["store"] is False


@pytest.mark.anyio
async def test_provider_error_does_not_return_credential_details():
    upstream = httpx.MockTransport(lambda _: httpx.Response(401, text="secret API key"))
    async with httpx.AsyncClient(transport=upstream) as client:
        app = relay_app(
            client, "http://127.0.0.1:1/mcp/", "token", SecretStr("secret API key"), "model"
        )
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=app)
        ) as local:
            response = await local.post("/v1/responses", json={"model": "model"})
    assert response.status_code == 401
    assert "secret API key" not in response.text


@pytest.mark.anyio
async def test_codex_auth_applies_only_to_valid_inference_requests(monkeypatch, tmp_path):
    refreshed_tokens = iter(("first-token", "second-token"))
    sent = []

    async def resolve(_):
        try:
            return SecretStr(next(refreshed_tokens)), "host-account"
        except StopIteration:
            raise PiAuthError("private refresh error") from None

    def upstream(request):
        sent.append(request)
        return httpx.Response(200)

    source = CodexAuth(Path("pi"), tmp_path / "auth.json")
    monkeypatch.setattr(CodexAuth, "_resolve", resolve)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        apps = [
            relay_app(client, "http://127.0.0.1:1/mcp/", f"seat-{seat}", source, "model")
            for seat in (1, 2)
        ]
        async with (
            httpx.AsyncClient(
                base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=apps[0])
            ) as a,
            httpx.AsyncClient(
                base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=apps[1])
            ) as b,
        ):
            assert (await a.post("/v1/responses", json={"model": "model"})).status_code == 404
            assert (await a.post("/codex/responses", json={"model": "other"})).status_code == 403
            assert (await a.get("/mcp/")).status_code == 200
            responses = await asyncio.gather(
                a.post("/codex/responses", json={"model": "model"}),
                b.post(
                    "/codex/responses",
                    content=zstd.compress(b'{"model":"model"}'),
                    headers={"content-encoding": "zstd", "chatgpt-account-id": "sandbox-account"},
                ),
            )
            assert [response.status_code for response in responses] == [200, 200]
            failed = await b.post("/codex/responses", json={"model": "model"})
            assert failed.status_code == 401
            assert "private refresh error" not in failed.text
    assert sent[0].headers["authorization"] == "Bearer seat-1"
    assert sorted(r.headers["authorization"] for r in sent[1:]) == [
        "Bearer first-token",
        "Bearer second-token",
    ]
    for request in sent[1:]:
        assert str(request.url) == CODEX_RESPONSES
        assert request.headers["chatgpt-account-id"] == "host-account"
        assert "content-encoding" not in request.headers


@pytest.mark.skipif(
    "AW2_TEST_PI_BIN" not in os.environ,
    reason="opt in to testing OAuth refresh with an installed Pi executable",
)
@pytest.mark.anyio
async def test_installed_pi_refreshes_shared_codex_login_once(tmp_path, monkeypatch):
    pi = Path(os.environ["AW2_TEST_PI_BIN"]).resolve(strict=True)
    monkeypatch.setenv("OPENAI_API_KEY", "host-api-key-must-not-be-used")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path))
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"openai": {"type": "api_key", "key": "unrelated-api-key"}}))
    auth.chmod(0o600)
    with pytest.raises(PiAuthError, match="/login openai-codex"):
        await CodexAuth.load(pi).credential()
    payload = base64.urlsafe_b64encode(
        b'{"https://api.openai.com/auth":{"chatgpt_account_id":"test-account"}}'
    ).decode()
    new_access = f"e30.{payload}.test-refresh"
    auth.write_text(
        json.dumps(
            {
                "openai-codex": {
                    "type": "oauth",
                    "access": "old-access",
                    "refresh": "old-refresh",
                    "expires": int((time.time() - 3600) * 1000),
                },
                "openai": {"type": "api_key", "key": "unrelated-api-key"},
            }
        )
    )
    calls = tmp_path / "token-requests"
    simulated_refresh = tmp_path / "simulate-refresh.js"
    simulated_refresh.write_text(
        """import { appendFileSync } from "node:fs";
export default function () {
  globalThis.fetch = async (url, options) => {
    if (new URL(url).hostname !== "auth.openai.com" ||
        options.body.get("grant_type") !== "refresh_token" ||
        options.body.get("refresh_token") !== "old-refresh") throw new Error("Unexpected fetch");
    appendFileSync(CALLS, "refresh\\n");
    await new Promise(resolve => setTimeout(resolve, 200));
    return Response.json({access_token: ACCESS, refresh_token: "new-refresh", expires_in: 3600});
  };
}
""".replace("CALLS", json.dumps(str(calls))).replace("ACCESS", json.dumps(new_access))
    )
    test_pi = tmp_path / "pi-with-test-refresh"
    test_pi.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        f"os.execv({str(pi)!r}, [{str(pi)!r}, '--extension', {str(simulated_refresh)!r}, *sys.argv[1:]])\n"
    )
    test_pi.chmod(0o700)
    first, second = CodexAuth.load(test_pi), CodexAuth.load(test_pi)
    assert await asyncio.gather(first.credential(), second.credential()) == [
        (SecretStr(new_access), "test-account"),
        (SecretStr(new_access), "test-account"),
    ]
    assert calls.read_text().splitlines() == ["refresh"]
    saved = json.loads(auth.read_text())
    assert saved["openai-codex"]["refresh"] == "new-refresh"
    assert saved["openai"]["key"] == "unrelated-api-key"


@pytest.mark.skipif(
    os.environ.get("AW2_RUN_PI_SANDBOX_TESTS") != "1",
    reason="opt in to Bubblewrap user and network namespaces with Nix Python",
)
@pytest.mark.anyio
async def test_bubblewrap_reaches_relay_and_isolates_slot(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "host-only-key")
    monkeypatch.setenv("AW2_HOST_ONLY", "host-only-environment")
    sandbox = PiSandbox.load(shutil.which(sys.executable), ["openai/model"])
    match_root = tmp_path / "saved-match"
    sibling = match_root / "slot_2" / "session.jsonl"
    sibling.parent.mkdir(parents=True)
    sibling.write_text("other player's history")
    directory = match_root / "slot_1"

    async def handle_mcp(reader, writer):
        headers = await reader.readuntil(b"\r\n\r\n")
        assert b"authorization: bearer player-secret" in headers.lower()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\nConnection: close\r\n\r\nallowed")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(handle_mcp, "127.0.0.1", 0) as upstream:
        port = upstream.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}/mcp/"
        _, environment = prepare_pi(
            directory,
            url=url,
            token="player-secret",
            match_id=uuid4(),
            slot=PlayerSlot.SLOT_1,
            executable=str(sandbox.executable),
            model="openai/model",
            prompt="",
            sandboxed=True,
        )
        async with sandbox_relay(
            sandbox, mcp_url=url, token="player-secret", model="openai/model"
        ) as path:
            probe = """
import os, socket, sys, urllib.request
from pathlib import Path
assert 'AW2_HOST_ONLY' not in os.environ
assert 'AW2_PLAYER_TOKEN' not in os.environ
assert os.environ['OPENAI_API_KEY'] == 'aw2-relay'
assert not Path(sys.argv[1]).exists()
assert os.readlink('/proc/self/ns/pid') != sys.argv[2]
assert os.readlink('/proc/self/ns/net') != sys.argv[3]
assert urllib.request.urlopen(sys.argv[4] + '/mcp/', timeout=2).read() == b'allowed'
for target in [('127.0.0.1', int(sys.argv[5])), ('192.0.2.1', 80)]:
    try:
        socket.create_connection(target, timeout=.2).close()
    except OSError:
        pass
    else:
        raise AssertionError(f'unexpected connection to {target}')
Path('/work/sessions/probe').write_text('own session')
try:
    Path('/work/agent/models.json').write_text('unexpected')
except OSError:
    pass
else:
    raise AssertionError('model configuration is writable from Pi')
"""
            command = [
                str(sandbox.python),
                "-IS",
                "-c",
                probe,
                str(sibling),
                os.readlink("/proc/self/ns/pid"),
                os.readlink("/proc/self/ns/net"),
                SANDBOX_URL,
                str(port),
            ]
            process = await asyncio.create_subprocess_exec(
                *sandbox.command(command, directory, path), env=environment
            )
            try:
                assert await asyncio.wait_for(process.wait(), 10) == 0
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
    assert (directory / "sessions" / "probe").read_text() == "own session"
    assert sibling.read_text() == "other player's history"
