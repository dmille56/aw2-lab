"""Exercise the Pi relay without a provider account and opt in to real namespaces."""

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from aw2_lab.ai_host import prepare_pi
from aw2_lab.match_contract import PlayerSlot
from aw2_lab.pi_sandbox import OPENAI_RESPONSES, SANDBOX_URL, PiSandbox, relay_app, sandbox_relay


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
        app = relay_app(client, "http://localhost:39212/mcp/", "player-key", "api-key", "model-a")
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
        app = relay_app(client, "http://127.0.0.1:1/mcp/", "token", "secret API key", "model")
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=app)
        ) as local:
            response = await local.post("/v1/responses", json={"model": "model"})
    assert response.status_code == 401
    assert "secret API key" not in response.text


@pytest.mark.skipif(
    os.environ.get("AW2_RUN_PI_SANDBOX_TESTS") != "1",
    reason="opt in to Bubblewrap user and network namespaces with Nix Python",
)
@pytest.mark.anyio
async def test_bubblewrap_reaches_relay_and_isolates_slot(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "host-only-key")
    monkeypatch.setenv("AW2_HOST_ONLY", "host-only-environment")
    sandbox = PiSandbox.load(shutil.which(sys.executable))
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
            sandbox, mcp_url=url, token="player-secret", model="model"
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
