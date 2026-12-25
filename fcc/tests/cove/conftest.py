"""Offline test fixtures for Cove FCC extensions.

Every test uses private ASGI transports and an httpx2/httpx transport-level fake
for upstream provider responses. Socket connections are hard-disabled.
"""

import json
import os
from pathlib import Path
import socket

import httpx
import httpx2
import pytest
import pytest_asyncio

TOKEN = "cove-offline-test-token-abcdef123456"


def sse_chunks(model: str, text: str | None = None, tool_call: dict | None = None) -> bytes:
    delta: dict = {"role": "assistant"}
    finish = "stop"
    if tool_call is not None:
        delta["tool_calls"] = [
            {
                "index": 0,
                "id": "call_fixture_1",
                "type": "function",
                "function": {
                    "name": tool_call["name"],
                    "arguments": json.dumps(tool_call["arguments"]),
                },
            }
        ]
        finish = "tool_calls"
    elif text is not None:
        delta["content"] = text

    chunk1 = {
        "id": "gen-fixture-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
    }
    chunk2 = {
        "id": "gen-fixture-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
    }
    return (
        f"data: {json.dumps(chunk1)}\n\n"
        f"data: {json.dumps(chunk2)}\n\n"
        "data: [DONE]\n\n"
    ).encode("utf-8")


class FakeUpstream:
    """Stateful synthetic provider upstream keyed by requested model id."""

    def __init__(self) -> None:
        # model -> behavior name
        self.behavior: dict[str, str] = {}
        self.calls: list[dict] = []
        self.models_lists: dict[str, list[str]] = {}
        self.secret_markers: list[str] = []

    async def handle(self, request, response_cls=httpx2.Response):
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        model = str(body.get("model") or "")
        self.calls.append({"url": str(request.url), "model": model, "body": body})

        if request.url.path.endswith("/models"):
            return response_cls(200, json={"data": [{"id": m} for m in self.models_lists.get("default", [])]})

        behavior = self.behavior.get(model, "ok")
        if behavior == "transport_error":
            raise httpx2.ConnectError("synthetic connection refused (fixture)", request=request)
        if behavior == "quota429":
            # Simulate provider echoing a credential fragment inside an error message;
            # Cove must redact before browser/logging surfaces.
            leak = f"bad key {self.secret_markers[0]}" if self.secret_markers else ""
            return response_cls(
                429,
                headers={
                    "x-ratelimit-limit-requests": "20",
                    "x-ratelimit-remaining-requests": "0",
                    "x-ratelimit-reset-requests": "10s",
                    "content-type": "application/json",
                },
                json={
                    "error": {
                        "message": f"Rate limit exceeded for free tier. {leak}",
                        "type": "rate_limit_error",
                        "code": 429,
                    }
                },
            )
        if behavior == "bad400":
            return response_cls(
                400,
                json={"error": {"message": "Invalid request parameter", "type": "invalid_request_error"}},
            )
        if behavior == "auth401":
            return response_cls(
                401,
                json={"error": {"message": "Invalid API key provided", "type": "authentication_error"}},
            )
        if behavior == "ok":
            return response_cls(
                200,
                headers={
                    "content-type": "text/event-stream",
                    "x-ratelimit-limit-requests": "30",
                    "x-ratelimit-remaining-requests": "27",
                },
                content=sse_chunks(model, text="COVE-FIXTURE-OK"),
            )
        if behavior == "echo_model":
            return response_cls(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse_chunks(model, text=f"SERVED-BY {model}"),
            )
        if behavior == "tool_ok":
            return response_cls(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse_chunks(
                    model,
                    tool_call={"name": "cove_fixture_probe", "arguments": {"value": "ping"}},
                ),
            )
        if behavior == "no_tool":
            return response_cls(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse_chunks(model, text="I refuse to call the tool."),
            )
        if behavior == "wrong_text":
            return response_cls(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse_chunks(model, text="blue"),
            )
        raise AssertionError(f"Unhandled fake behavior {behavior} for {model}")



@pytest.fixture
def fake_upstream(monkeypatch):
    fake = FakeUpstream()

    async def fake_httpx2_handle(self, request):
        return await fake.handle(request, httpx2.Response)

    async def fake_httpx_handle(self, request):
        return await fake.handle(request, httpx.Response)

    def forbidden_socket(*args, **kwargs):
        raise AssertionError("Live socket connection attempted in offline test")

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", fake_httpx2_handle)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake_httpx_handle)
    monkeypatch.setattr(socket.socket, "connect", forbidden_socket)
    monkeypatch.setattr(socket.socket, "connect_ex", lambda *a, **k: (_ for _ in ()).throw(AssertionError("socket connect_ex")))
    return fake


@pytest_asyncio.fixture
async def fcc_env(tmp_path: Path, monkeypatch):
    cfg_dir = tmp_path / "fcc-config"
    monkeypatch.setenv("FCC_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("COVE_FCC_STATE_DIR", str(tmp_path / "cove-state"))
    monkeypatch.setenv("COVE_ADMIN_TOKEN", TOKEN)
    monkeypatch.delenv("COVE_LIVE_PROVIDERS", raising=False)

    from free_claude_code.config.loader import settings_from_env
    from free_claude_code.runtime.bootstrap import build_asgi_app

    settings = settings_from_env({
        "PROXY_AUTH_ENABLED": "true",
        "ANTHROPIC_AUTH_TOKEN": TOKEN,
        "MODEL": "open_router/default/primary:free",
        # Deliberately include a PAID model in global FCC fallbacks to prove Cove never uses it.
        "MODEL_FALLBACKS": json.dumps([{"model": "open_router/paid/expensive-1"}]),
        "PROVIDER_MAX_ATTEMPTS": "1",
        "OPENROUTER_API_KEY": "sk-test-fixture-dd79a9fe1402a7a9fc313177",
    })
    runtime_app = build_asgi_app(settings)
    app = runtime_app.app
    # Avoid lifespan side effects (messaging background services); native handlers work directly.
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 51000))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8082") as client:
        yield SimpleEnv(client=client, app=app, settings=settings, tmp_path=tmp_path, cfg_dir=cfg_dir)


class SimpleEnv:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)
        self.headers = {"Authorization": f"Bearer {TOKEN}"}
