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

from aw2_lab import pi_sandbox
from aw2_lab.ai_host import prepare_pi
from aw2_lab.match_contract import PlayerSlot
from aw2_lab.pi_auth import CodexAuth, PiAuthError
from aw2_lab.pi_sandbox import (
    CODEX_RESPONSES,
    LOCAL_BASE_URL_ENV,
    LOCAL_CONTEXT_WINDOW_ENV,
    LOCAL_MAX_TOKENS_ENV,
    LOCAL_VISION_ENV,
    OPENAI_RESPONSES,
    SANDBOX_URL,
    LocalProvider,
    PiSandbox,
    local_body,
    local_chat_completions_url,
    local_token_limits,
    local_vision_models,
    relay_app,
    resolve_seat_thinking,
    sandbox_model,
    sandbox_model_config,
    sandbox_relay,
    validate_local_server_config,
    validate_local_thinking,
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


def test_sandbox_model_accepts_local_provider():
    assert sandbox_model("local/llama3:70b") == ("local", "llama3:70b")
    config = sandbox_model_config("local", "llama3:70b")
    assert config["baseUrl"] == SANDBOX_URL + "/v1"
    assert config["api"] == "openai-completions"
    # Ollama reads max_tokens and ignores the max_completion_tokens that Pi
    # auto-detects from the relay URL.
    assert config["compat"] == {"maxTokensField": "max_tokens"}
    # Seats stay text-only unless the model is listed for image input.
    assert config["models"] == [{"id": "llama3:70b", "input": ["text"]}]
    vision = sandbox_model_config("local", "llama3:70b", local_vision=True)
    assert vision["models"] == [{"id": "llama3:70b", "input": ["text", "image"]}]
    # Operator-set limits replace Pi's assumed 128k/16k defaults; unset ones
    # keep the Pi defaults instead of inventing a limit.
    limited = sandbox_model_config("local", "llama3:70b", context_window=32768, max_tokens=4096)
    assert limited["models"] == [
        {"id": "llama3:70b", "input": ["text"], "contextWindow": 32768, "maxTokens": 4096}
    ]
    partial = sandbox_model_config("local", "llama3:70b", context_window=8192)
    assert partial["models"] == [{"id": "llama3:70b", "input": ["text"], "contextWindow": 8192}]
    for invalid in (None, "", "ollama/llama", "local/", "LOCAL/x", "local"):
        with pytest.raises(ValueError):
            sandbox_model(invalid)


def test_local_chat_completions_url_requires_http_base():
    assert (
        local_chat_completions_url("http://127.0.0.1:11434/v1")
        == "http://127.0.0.1:11434/v1/chat/completions"
    )
    assert (
        local_chat_completions_url("https://strata.example/v1/")
        == "https://strata.example/v1/chat/completions"
    )
    for invalid in (
        None,
        "",
        "ollama://host/v1",
        "http://",
        "http://user:pass@host/v1",
        "http://host/v1?key=1",
        "http://host/v1#fragment",
        "http://localhost:abc/v1",
        "http://localhost:99999/v1",
        "http://☃.localhost/v1",
        "relative/v1",
    ):
        with pytest.raises(ValueError, match=LOCAL_BASE_URL_ENV):
            local_chat_completions_url(invalid)


def test_local_vision_models_parses_env(monkeypatch):
    monkeypatch.delenv(LOCAL_VISION_ENV, raising=False)
    assert local_vision_models() == frozenset()
    monkeypatch.setenv(LOCAL_VISION_ENV, " llava:7b , qwen2.5-vl ,, ")
    assert local_vision_models() == frozenset({"llava:7b", "qwen2.5-vl"})


def test_local_token_limits_parse_env(monkeypatch):
    monkeypatch.delenv(LOCAL_CONTEXT_WINDOW_ENV, raising=False)
    monkeypatch.delenv(LOCAL_MAX_TOKENS_ENV, raising=False)
    assert local_token_limits() == (None, None)
    monkeypatch.setenv(LOCAL_CONTEXT_WINDOW_ENV, "32768")
    monkeypatch.setenv(LOCAL_MAX_TOKENS_ENV, "4096")
    assert local_token_limits() == (32768, 4096)
    for invalid in ("abc", "0", "-5", "12.5", ""):
        monkeypatch.setenv(LOCAL_CONTEXT_WINDOW_ENV, invalid)
        monkeypatch.delenv(LOCAL_MAX_TOKENS_ENV, raising=False)
        with pytest.raises(ValueError, match=LOCAL_CONTEXT_WINDOW_ENV):
            local_token_limits()
        monkeypatch.delenv(LOCAL_CONTEXT_WINDOW_ENV)
        monkeypatch.setenv(LOCAL_MAX_TOKENS_ENV, invalid)
        with pytest.raises(ValueError, match=LOCAL_MAX_TOKENS_ENV):
            local_token_limits()


def test_validate_local_server_config_checks_operator_env(monkeypatch):
    # Tournament preflight fails before saving a doomed report with the same
    # checks PiSandbox.load applies to the operator's local server settings.
    monkeypatch.delenv(LOCAL_BASE_URL_ENV, raising=False)
    with pytest.raises(ValueError, match=LOCAL_BASE_URL_ENV):
        validate_local_server_config()
    monkeypatch.setenv(LOCAL_BASE_URL_ENV, "http://127.0.0.1:11434/v1")
    monkeypatch.setenv(LOCAL_MAX_TOKENS_ENV, "0")
    with pytest.raises(ValueError, match=LOCAL_MAX_TOKENS_ENV):
        validate_local_server_config()
    monkeypatch.setenv(LOCAL_MAX_TOKENS_ENV, "4096")
    validate_local_server_config()


def test_local_thinking_rejected_for_sandbox_seats():
    # Hosted seats honor every thinking level; local seats are clamped to off.
    validate_local_thinking(["openai/model", "openai-codex/model"], "high")
    validate_local_thinking(["local/model"], "off")
    validate_local_thinking(["local/model"], None)
    validate_local_thinking([], "xhigh")
    with pytest.raises(ValueError, match="--thinking off"):
        validate_local_thinking(["openai/model", "local/model"], "medium")


def test_seat_resolver_defaults_local_seats_off_and_hosted_seats_to_the_launcher_default(caplog):
    # An unset level with sandboxed local seats records off for those seats
    # while the hosted seats beside them keep the medium default.
    with caplog.at_level("WARNING", logger="aw2_lab.pi_sandbox"):
        assert resolve_seat_thinking({"slot_1": "local/model", "slot_2": "openai/model"}, None) == {
            "slot_1": "off",
            "slot_2": "medium",
        }
    assert "record thinking off" in caplog.text
    with caplog.at_level("WARNING", logger="aw2_lab.pi_sandbox"):
        assert resolve_seat_thinking({"slot_1": "local/model"}, None) == {"slot_1": "off"}
        assert resolve_seat_thinking({"slot_1": "openai/model"}, None) == {"slot_1": "medium"}
        assert resolve_seat_thinking({}, None) == {}
    assert caplog.text.count("record thinking off") == 2


def test_seat_resolver_passes_explicit_levels_through_and_keeps_conflicts_loud():
    assert resolve_seat_thinking({"slot_1": "local/model"}, "off") == {"slot_1": "off"}
    assert resolve_seat_thinking({"slot_1": "openai/model"}, "high") == {"slot_1": "high"}
    with pytest.raises(ValueError, match="--thinking off"):
        resolve_seat_thinking({"slot_1": "local/model", "slot_2": "openai/model"}, "medium")


def test_seat_resolver_lets_inherited_levels_resolve_past_local_seats(caplog):
    # An inherited level is a saved run setting, not a request on this
    # invocation: local seats still record off while the other seats keep
    # the inherited level instead of failing like an explicit conflict.
    with caplog.at_level("WARNING", logger="aw2_lab.pi_sandbox"):
        assert resolve_seat_thinking(
            {"slot_1": "local/model", "slot_2": "openai/model"}, "high", inherited=True
        ) == {"slot_1": "off", "slot_2": "high"}
    assert "record thinking off" in caplog.text
    # Explicit invocations keep the loud conflict.
    with pytest.raises(ValueError, match="--thinking off"):
        resolve_seat_thinking({"slot_1": "local/model", "slot_2": "openai/model"}, "high")


@pytest.mark.anyio
async def test_local_provider_relay_forwards_without_host_credential():
    sent = []

    def upstream(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=b"data: local ok\n\n"
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        app = relay_app(
            client,
            "http://127.0.0.1:1/mcp/",
            "player-key",
            LocalProvider("http://127.0.0.1:11434/v1/chat/completions"),
            "model",
        )
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=app)
        ) as local:
            assert (
                await local.post("/v1/chat/completions", json={"model": "other"})
            ).status_code == 403
            assert (
                await local.post(
                    "/v1/chat/completions",
                    json={"model": "model", "prompt": "play"},
                )
            ).status_code == 403
            assert (
                await local.post(
                    "/v1/chat/completions",
                    json={
                        "model": "model",
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "image_url",
                                        "image_url": {"url": "https://example.com/image.png"},
                                    }
                                ],
                            }
                        ],
                    },
                )
            ).status_code == 403
            result = await local.post(
                "/v1/chat/completions",
                json={
                    "model": "model",
                    "messages": [{"role": "user", "content": "play"}],
                    "stream": True,
                },
                headers={"Authorization": "Bearer aw2-relay"},
            )
            assert result.status_code == 200
            assert result.content == b"data: local ok\n\n"
            # The Responses route belongs to the OpenAI providers, not the local one.
            assert (await local.post("/v1/responses", json={"model": "model"})).status_code == 404
    request = sent[0]
    assert str(request.url) == "http://127.0.0.1:11434/v1/chat/completions"
    assert "authorization" not in request.headers
    assert json.loads(request.content)["messages"] == [{"role": "user", "content": "play"}]


@pytest.mark.anyio
async def test_local_relay_enforces_declared_image_support():
    screenshot = {
        "role": "user",
        "content": [
            {"type": "text", "text": "play"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ],
    }

    def upstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"data: local ok\n\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        text_only = relay_app(
            client,
            "http://127.0.0.1:1/mcp/",
            "player-key",
            LocalProvider("http://127.0.0.1:11434/v1/chat/completions"),
            "model",
        )
        vision = relay_app(
            client,
            "http://127.0.0.1:1/mcp/",
            "player-key",
            LocalProvider("http://127.0.0.1:11434/v1/chat/completions", frozenset({"model"})),
            "model",
        )
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=text_only)
        ) as local:
            payload = {"model": "model", "messages": [screenshot]}
            assert (await local.post("/v1/chat/completions", json=payload)).status_code == 403
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=vision)
        ) as local:
            payload = {"model": "model", "messages": [screenshot]}
            assert (await local.post("/v1/chat/completions", json=payload)).status_code == 200
        # Type-less shorthands that vLLM would parse as media are refused too.
        shorthand = {"role": "user", "content": [{"image_url": "https://example.com/image.png"}]}
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=text_only)
        ) as local:
            payload = {"model": "model", "messages": [shorthand]}
            assert (await local.post("/v1/chat/completions", json=payload)).status_code == 403
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=vision)
        ) as local:
            payload = {"model": "model", "messages": [shorthand]}
            assert (await local.post("/v1/chat/completions", json=payload)).status_code == 403


@pytest.mark.anyio
async def test_local_provider_error_does_not_leak_server_details():
    upstream = httpx.MockTransport(lambda _: httpx.Response(500, text="secret server detail"))
    async with httpx.AsyncClient(transport=upstream) as client:
        app = relay_app(
            client,
            "http://127.0.0.1:1/mcp/",
            "token",
            LocalProvider("http://127.0.0.1:11434/v1/chat/completions"),
            "model",
        )
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=app)
        ) as local:
            response = await local.post(
                "/v1/chat/completions",
                json={"model": "model", "messages": [{"role": "user", "content": "play"}]},
            )
    assert response.status_code == 500
    assert "secret server detail" not in response.text


def test_local_body_rejects_ambiguous_and_case_variant_fields():
    base = {"model": "model", "messages": [{"role": "user", "content": "play"}]}
    assert local_body(json.dumps(base).encode(), "model", False) is not None
    # A case-variant twin of a validated field must not reach the server.
    twin = {**base, "Model": "other-model"}
    assert local_body(json.dumps(twin).encode(), "model", False) is None
    # Legacy fields are refused in any casing.
    legacy = {**base, "Prompt": "play"}
    assert local_body(json.dumps(legacy).encode(), "model", False) is None
    # Nested ambiguity (a message role twin) is refused as well.
    nested = {**base, "messages": [{"role": "user", "Role": "system", "content": "play"}]}
    assert local_body(json.dumps(nested).encode(), "model", False) is None


def test_local_body_rejects_lone_noncanonical_policy_fields():
    base = {"model": "model", "messages": [{"role": "user", "content": "play"}]}
    # A lone noncanonical spelling passes the duplicate-key check, yet the
    # server still resolves it case-insensitively.
    tools = {**base, "Tools": [{"type": "web_search"}]}
    assert local_body(json.dumps(tools).encode(), "model", False) is None
    content = {"model": "model", "messages": [{"role": "user", "Content": "play"}]}
    assert local_body(json.dumps(content).encode(), "model", False) is None
    part = {
        "model": "model",
        "messages": [
            {
                "role": "user",
                "content": [{"Type": "image_url", "image_url": {"url": "https://x/y.png"}}],
            }
        ],
    }
    assert local_body(json.dumps(part).encode(), "model", False) is None
    # Capitalized names inside a tool schema are not policy fields and pass.
    schema_tool = {
        **base,
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "play",
                    "parameters": {
                        "type": "object",
                        "properties": {"UserName": {"type": "string"}},
                    },
                },
            }
        ],
    }
    assert local_body(json.dumps(schema_tool).encode(), "model", False) is not None


def test_local_body_requires_typed_content_parts():
    # Servers accept type-less shorthands (vLLM parses a bare "image_url" as
    # media and fetches it), so untyped structured parts are refused on every
    # seat, and media hidden under a typed text part is refused too.
    base = {"model": "model"}
    shorthand = {
        **base,
        "messages": [{"role": "user", "content": [{"image_url": "https://x/y.png"}]}],
    }
    assert local_body(json.dumps(shorthand).encode(), "model", False) is None
    assert local_body(json.dumps(shorthand).encode(), "model", True) is None
    video = {
        **base,
        "messages": [{"role": "user", "content": [{"video_url": "https://x/y.mp4"}]}],
    }
    assert local_body(json.dumps(video).encode(), "model", True) is None
    hidden = {
        **base,
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": {"image_url": "https://x/y.png"}}],
            }
        ],
    }
    assert local_body(json.dumps(hidden).encode(), "model", True) is None
    # Typed parts keep working, including inline images on vision seats.
    typed = {
        **base,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "play"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                ],
            }
        ],
    }
    assert local_body(json.dumps(typed).encode(), "model", True) is not None


@pytest.mark.anyio
async def test_local_relay_rejects_case_variant_request_fields():
    def upstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"data: local ok\n\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        app = relay_app(
            client,
            "http://127.0.0.1:1/mcp/",
            "token",
            LocalProvider("http://127.0.0.1:11434/v1/chat/completions"),
            "model",
        )
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=app)
        ) as local:
            payload = {
                "model": "model",
                "Model": "other-model",
                "messages": [{"role": "user", "content": "play"}],
            }
            response = await local.post("/v1/chat/completions", json=payload)
    assert response.status_code == 403


@pytest.mark.anyio
@pytest.mark.parametrize(
    "detail",
    [
        "the request exceeds the available context size, try increasing it",
        "prompt too long; exceeded max context length by 512 tokens",
        (
            "the prompt is longer than the context length currently available to the "
            "model; shorten the prompt, adjust the context length in settings, or use "
            "a model with a longer context length"
        ),
    ],
)
async def test_local_relay_translates_context_overflow_errors(detail):
    upstream = httpx.MockTransport(lambda _: httpx.Response(400, text=detail))
    async with httpx.AsyncClient(transport=upstream) as client:
        app = relay_app(
            client,
            "http://127.0.0.1:1/mcp/",
            "token",
            LocalProvider("http://127.0.0.1:11434/v1/chat/completions"),
            "model",
        )
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=app)
        ) as local:
            response = await local.post(
                "/v1/chat/completions",
                json={"model": "model", "messages": [{"role": "user", "content": "play"}]},
            )
    assert response.status_code == 400
    assert "Local model server context length exceeded" in response.text
    assert detail not in response.text


@pytest.mark.anyio
async def test_local_relay_does_not_translate_rate_limit_errors():
    upstream = httpx.MockTransport(
        lambda _: httpx.Response(429, text="rate limit exceeded; too many tokens, please wait")
    )
    async with httpx.AsyncClient(transport=upstream) as client:
        app = relay_app(
            client,
            "http://127.0.0.1:1/mcp/",
            "token",
            LocalProvider("http://127.0.0.1:11434/v1/chat/completions"),
            "model",
        )
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=app)
        ) as local:
            response = await local.post(
                "/v1/chat/completions",
                json={"model": "model", "messages": [{"role": "user", "content": "play"}]},
            )
    assert response.status_code == 429
    assert "returned HTTP 429" in response.text
    assert "context length exceeded" not in response.text


@pytest.mark.anyio
async def test_local_relay_does_not_translate_rate_limit_statuses():
    # Overflow-shaped text on a 429 must not trigger compaction: the status
    # alone keeps Pi's native rate-limit handling in charge.
    upstream = httpx.MockTransport(
        lambda _: httpx.Response(429, text="Token limit exceeded for this minute.")
    )
    async with httpx.AsyncClient(transport=upstream) as client:
        app = relay_app(
            client,
            "http://127.0.0.1:1/mcp/",
            "token",
            LocalProvider("http://127.0.0.1:11434/v1/chat/completions"),
            "model",
        )
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=app)
        ) as local:
            response = await local.post(
                "/v1/chat/completions",
                json={"model": "model", "messages": [{"role": "user", "content": "play"}]},
            )
    assert response.status_code == 429
    assert "returned HTTP 429" in response.text
    assert "context length exceeded" not in response.text


@pytest.mark.anyio
async def test_local_relay_deadlines_stalled_error_bodies(monkeypatch):
    monkeypatch.setattr(pi_sandbox, "LOCAL_ERROR_PROBE_SECONDS", 0.05)

    async def stall():
        yield b"the request exceeds the available context size"
        await asyncio.sleep(30)

    transport = httpx.MockTransport(lambda _: httpx.Response(400, content=stall()))
    async with httpx.AsyncClient(transport=transport) as client:
        app = relay_app(
            client,
            "http://127.0.0.1:1/mcp/",
            "token",
            LocalProvider("http://127.0.0.1:11434/v1/chat/completions"),
            "model",
        )
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=app)
        ) as local:
            response = await local.post(
                "/v1/chat/completions",
                json={"model": "model", "messages": [{"role": "user", "content": "play"}]},
            )
    assert response.status_code == 400
    assert "returned HTTP 400" in response.text
    assert "context length exceeded" not in response.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("payload", "leaked"),
    [
        (
            {"error": {"message": "prompt too long; exceeded max context length by 512 tokens"}},
            "prompt too long",
        ),
        (
            {"error": "prompt too long; exceeded max context length by 512 tokens"},
            "prompt too long",
        ),
        (
            {"message": "prompt too long; exceeded max context length by 512 tokens"},
            "prompt too long",
        ),
        (
            {"error": "the prompt is longer than the context length available to the model"},
            "longer than the context length",
        ),
    ],
)
async def test_local_relay_translates_json_wrapped_overflow(payload, leaked):
    # Local servers wrap overflow errors in JSON; the patterns must see the
    # decoded message rather than the wrapper.
    upstream = httpx.MockTransport(lambda _: httpx.Response(400, text=json.dumps(payload)))
    async with httpx.AsyncClient(transport=upstream) as client:
        app = relay_app(
            client,
            "http://127.0.0.1:1/mcp/",
            "token",
            LocalProvider("http://127.0.0.1:11434/v1/chat/completions"),
            "model",
        )
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=app)
        ) as local:
            response = await local.post(
                "/v1/chat/completions",
                json={"model": "model", "messages": [{"role": "user", "content": "play"}]},
            )
    assert response.status_code == 400
    assert "Local model server context length exceeded" in response.text
    assert leaked not in response.text


@pytest.mark.anyio
async def test_local_relay_applies_json_wrapped_rate_limit_exclusions():
    # The anchored service-unavailable exclusion must see the decoded message:
    # overload JSON must not read as context overflow.
    payload = {"error": {"message": "Service unavailable: too many tokens queued"}}
    upstream = httpx.MockTransport(lambda _: httpx.Response(503, text=json.dumps(payload)))
    async with httpx.AsyncClient(transport=upstream) as client:
        app = relay_app(
            client,
            "http://127.0.0.1:1/mcp/",
            "token",
            LocalProvider("http://127.0.0.1:11434/v1/chat/completions"),
            "model",
        )
        async with httpx.AsyncClient(
            base_url=SANDBOX_URL, transport=httpx.ASGITransport(app=app)
        ) as local:
            response = await local.post(
                "/v1/chat/completions",
                json={"model": "model", "messages": [{"role": "user", "content": "play"}]},
            )
    assert response.status_code == 503
    assert "returned HTTP 503" in response.text
    assert "context length exceeded" not in response.text


def test_prepare_pi_seeds_local_provider_config(tmp_path, monkeypatch):
    monkeypatch.delenv(LOCAL_VISION_ENV, raising=False)
    monkeypatch.delenv(LOCAL_CONTEXT_WINDOW_ENV, raising=False)
    monkeypatch.delenv(LOCAL_MAX_TOKENS_ENV, raising=False)
    directory = tmp_path / "slot_1"
    command, _ = prepare_pi(
        directory,
        url="http://127.0.0.1:1/mcp/",
        token="player-token",
        match_id=uuid4(),
        slot=PlayerSlot.SLOT_1,
        executable="/bin/true",
        model="local/llama3:70b",
        prompt="",
        sandboxed=True,
    )
    config = json.loads((directory / "agent" / "models.json").read_text())
    provider = config["providers"]["local"]
    assert provider["baseUrl"] == SANDBOX_URL + "/v1"
    assert provider["api"] == "openai-completions"
    assert provider["compat"] == {"maxTokensField": "max_tokens"}
    assert provider["models"] == [{"id": "llama3:70b", "input": ["text"]}]
    assert command[command.index("--model") + 1] == "local/llama3:70b"
    # No declared window: Pi keeps its default compaction settings.
    assert json.loads((directory / "agent" / "settings.json").read_text()) == {"transport": "sse"}

    monkeypatch.setenv(LOCAL_CONTEXT_WINDOW_ENV, "32768")
    monkeypatch.setenv(LOCAL_MAX_TOKENS_ENV, "4096")
    limited = tmp_path / "slot_3"
    prepare_pi(
        limited,
        url="http://127.0.0.1:1/mcp/",
        token="player-token",
        match_id=uuid4(),
        slot=PlayerSlot.SLOT_1,
        executable="/bin/true",
        model="local/llama3:70b",
        prompt="",
        sandboxed=True,
    )
    seeded_limits = json.loads((limited / "agent" / "models.json").read_text())
    assert seeded_limits["providers"]["local"]["models"] == [
        {"id": "llama3:70b", "input": ["text"], "contextWindow": 32768, "maxTokens": 4096}
    ]
    # A 32k window scales the reserve to a quarter of the window and keeps the
    # recent-history target at Pi's 20k default (32768 - 8192 - 4096 > 20000).
    assert json.loads((limited / "agent" / "settings.json").read_text()) == {
        "transport": "sse",
        "compaction": {"reserveTokens": 8192, "keepRecentTokens": 20000},
    }

    # A window below the defaults shrinks both values so the compaction
    # threshold stays positive and retained history still leaves room below it
    # for the summary, system prompt, and tool definitions (8192 - 2048 - 4096).
    monkeypatch.setenv(LOCAL_CONTEXT_WINDOW_ENV, "8192")
    monkeypatch.delenv(LOCAL_MAX_TOKENS_ENV)
    small = tmp_path / "slot_4"
    prepare_pi(
        small,
        url="http://127.0.0.1:1/mcp/",
        token="player-token",
        match_id=uuid4(),
        slot=PlayerSlot.SLOT_1,
        executable="/bin/true",
        model="local/llama3:70b",
        prompt="",
        sandboxed=True,
    )
    assert json.loads((small / "agent" / "settings.json").read_text()) == {
        "transport": "sse",
        "compaction": {"reserveTokens": 2048, "keepRecentTokens": 2048},
    }

    monkeypatch.delenv(LOCAL_CONTEXT_WINDOW_ENV)
    monkeypatch.setenv(LOCAL_VISION_ENV, "llama3:70b")
    vision = tmp_path / "slot_2"
    prepare_pi(
        vision,
        url="http://127.0.0.1:1/mcp/",
        token="player-token",
        match_id=uuid4(),
        slot=PlayerSlot.SLOT_2,
        executable="/bin/true",
        model="local/llama3:70b",
        prompt="",
        sandboxed=True,
    )
    seeded = json.loads((vision / "agent" / "models.json").read_text())
    assert seeded["providers"]["local"]["models"] == [
        {"id": "llama3:70b", "input": ["text", "image"]}
    ]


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


@pytest.mark.skipif(
    os.environ.get("AW2_RUN_PI_SANDBOX_TESTS") != "1",
    reason="opt in to Bubblewrap user and network namespaces with Nix Python",
)
@pytest.mark.anyio
async def test_bubblewrap_local_provider_needs_no_host_key(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    directory = tmp_path / "slot_1"

    async def handle_local_model(reader, writer):
        headers = await reader.readuntil(b"\r\n\r\n")
        assert b"authorization" not in headers.lower()
        length = next(
            (
                int(line.split(b":", 1)[1])
                for line in headers.splitlines()
                if line.lower().startswith(b"content-length:")
            ),
            0,
        )
        assert json.loads(await reader.readexactly(length))["model"] == "model"
        payload = b"data: local ok\n\n"
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: "
            + str(len(payload)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + payload
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(handle_local_model, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setenv(LOCAL_BASE_URL_ENV, f"http://127.0.0.1:{port}/v1")
        # Loading without OPENAI_API_KEY proves the local provider needs no host key.
        sandbox = PiSandbox.load(shutil.which(sys.executable), ["local/model"])
        _, environment = prepare_pi(
            directory,
            url="http://127.0.0.1:1/mcp/",
            token="player-secret",
            match_id=uuid4(),
            slot=PlayerSlot.SLOT_1,
            executable=str(sandbox.executable),
            model="local/model",
            prompt="",
            sandboxed=True,
        )
        async with sandbox_relay(
            sandbox, mcp_url="http://127.0.0.1:1/mcp/", token="player-secret", model="local/model"
        ) as path:
            probe = """
import json, socket, sys, urllib.request
try:
    socket.create_connection(('127.0.0.1', int(sys.argv[2])), timeout=.2).close()
except OSError:
    pass
else:
    raise AssertionError('sandbox reached the local model server directly')
request = urllib.request.Request(
    sys.argv[1] + '/v1/chat/completions',
    data=json.dumps(
        {'model': 'model', 'messages': [{'role': 'user', 'content': 'play'}], 'stream': True}
    ).encode(),
    headers={'content-type': 'application/json'},
)
assert urllib.request.urlopen(request, timeout=5).read() == b'data: local ok\\n\\n'
"""
            process = await asyncio.create_subprocess_exec(
                *sandbox.command(
                    [str(sandbox.python), "-IS", "-c", probe, SANDBOX_URL, str(port)],
                    directory,
                    path,
                ),
                env=environment,
            )
            try:
                assert await asyncio.wait_for(process.wait(), 10) == 0
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
