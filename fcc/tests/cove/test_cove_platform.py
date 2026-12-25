"""Offline integration tests for FCC Cove free-only routing, quotas and testing."""

import json
import os
from pathlib import Path

import pytest

TOKEN = "cove-offline-test-token-abcdef123456"
OR_BASE = "https://openrouter.ai/api/v1"


def _seed_openrouter_cache(cove_app, models: list[str]) -> None:
    """Seed FCC's real ProviderRuntimeManager model cache (no network)."""
    from free_claude_code.application.model_metadata import ProviderModelInfo

    services = cove_app.state.services
    infos = [ProviderModelInfo(model_id=m) for m in models]
    services.requests.cache_model_infos("open_router", infos)


@pytest.mark.asyncio
async def test_auth_and_loopback_enforced(fcc_env):
    c = fcc_env.client
    # No token -> 401
    assert (await c.get("/cove/admin/status")).status_code == 401
    # Bad token -> 401
    assert (await c.get("/cove/admin/status", headers={"Authorization": "Bearer wrong"})).status_code == 401
    # Non-loopback Origin -> 403 even with valid token
    r = await c.get("/cove/admin/status", headers={**fcc_env.headers, "Origin": "https://evil.example"})
    assert r.status_code == 403
    # Non-loopback Host (DNS rebinding) -> 403
    r = await c.get("/cove/admin/status", headers={**fcc_env.headers, "Host": "evil.example"})
    assert r.status_code == 403
    # Valid -> 200 with no-store
    r = await c.get("/cove/admin/status", headers=fcc_env.headers)
    assert r.status_code == 200
    assert r.headers.get("cache-control") == "no-store"
    assert r.json()["freeOnly"] is True


@pytest.mark.asyncio
async def test_non_loopback_client_rejected_on_gateway():
    from free_claude_code.config.loader import settings_from_env
    from free_claude_code.runtime.bootstrap import build_asgi_app
    import httpx

    s = settings_from_env({
        "PROXY_AUTH_ENABLED": "true",
        "ANTHROPIC_AUTH_TOKEN": TOKEN,
    })
    app = build_asgi_app(s).app
    transport = httpx.ASGITransport(app=app, client=("203.0.113.10", 4444))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8082") as c:
        r = await c.get("/cove/v1/models", headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 403


@pytest.mark.asyncio
async def test_paid_and_unsupported_models_rejected_before_provider_call(fcc_env, fake_upstream):
    c = fcc_env.client
    fake_upstream.behavior["vendor/paid-x"] = "echo_model"
    fake_upstream.behavior["vendor/free-x:free"] = "echo_model"

    for model in (
        "open_router/vendor/paid-x",
        "openai/gpt-4o",
        "anthropic/claude-3-5-sonnet",
        "ollama_cloud/gpt-oss",
        "sonnet",  # bare alias could map to paid settings.model
    ):
        r = await c.post(
            "/cove/v1/chat/completions",
            headers=fcc_env.headers,
            json={"model": model, "stream": False, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r.status_code in (400, 422), (model, r.status_code, r.text)
    assert fake_upstream.calls == []


@pytest.mark.asyncio
async def test_provider_connect_guards_and_secret_never_returned(fcc_env):
    c = fcc_env.client
    # Unsupported paid provider rejected
    r = await c.post("/cove/admin/providers/connect", headers=fcc_env.headers, json={"provider": "openai", "key": "sk-test", "freeConfirmed": True})
    assert r.status_code == 400
    # Remote requires free confirmation
    r = await c.post("/cove/admin/providers/connect", headers=fcc_env.headers, json={"provider": "gemini", "key": "AIzaSyFixture12345678901234567890", "freeConfirmed": False})
    assert r.status_code == 400
    # Cloudflare account id must be 32 hex
    r = await c.post("/cove/admin/providers/connect", headers=fcc_env.headers, json={"provider": "cloudflare", "key": "cf-token", "account": "short", "freeConfirmed": True})
    assert r.status_code == 422
    # Local URL must be loopback (reject LAN and cloud)
    for url in ("http://192.168.1.50:11434", "https://ollama.com"):
        r = await c.post("/cove/admin/providers/connect", headers=fcc_env.headers, json={"provider": "ollama", "base_url": url})
        assert r.status_code == 422

    secret = "sk-test-fixture-9963bf3a35469f1aa414ba6d"
    fake_marker_before = secret
    r = await c.post(
        "/cove/admin/providers/connect",
        headers=fcc_env.headers,
        json={"provider": "openrouter", "key": secret, "freeConfirmed": True},
    )
    # normalize_public_provider accepts 'open_router', not 'openrouter' -> test explicit alias too below
    if r.status_code == 400:
        r = await c.post(
            "/cove/admin/providers/connect",
            headers=fcc_env.headers,
            json={"provider": "open_router", "key": secret, "freeConfirmed": True},
        )
    assert r.status_code == 200, r.text
    assert secret not in r.text
    assert fake_marker_before not in r.text

    # Inspect all other browser-facing surfaces for the key
    for path in ("/cove/admin/status", "/cove/admin/providers", "/cove/admin/routing", "/cove/admin/quotas", "/cove/admin/activity"):
        resp = await c.get(path, headers=fcc_env.headers)
        assert resp.status_code == 200
        assert secret not in resp.text, path

    # Cove state.json must not contain the secret; FCC managed .env must hold it inside tmp_path.
    from free_claude_code.config.paths import managed_env_path

    cove_state_files = list(Path(os.environ["COVE_FCC_STATE_DIR"]).rglob("*.json"))
    for f in cove_state_files:
        assert secret not in f.read_text(encoding="utf-8")
    # Upstream tests/conftest.py redirects config_dir_path() to tmp_path/.fcc.
    managed_env = managed_env_path()
    assert managed_env.is_file()
    assert managed_env.is_relative_to(fcc_env.tmp_path)
    assert secret in managed_env.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_priority_failover_on_quota_and_cooldown_and_no_paid_fallback(fcc_env, fake_upstream):
    c = fcc_env.client
    # Add a free OpenRouter key via managed config connect
    r = await c.post("/cove/admin/providers/connect", headers=fcc_env.headers, json={"provider": "open_router", "key": "sk-or-cove-free-key-111122223333", "freeConfirmed": True})
    assert r.status_code == 200, r.text

    models = ["vendor/a:free", "vendor/b:free", "paid/expensive"]
    _seed_openrouter_cache(fcc_env.app, models)
    fake_upstream.behavior = {"vendor/a:free": "quota429", "vendor/b:free": "echo_model", "paid/expensive": "echo_model"}

    # Save combo with paid target -> rejected 422
    r = await c.post("/cove/admin/routing/combos", headers=fcc_env.headers, json={"id": "bad", "name": "bad", "targets": ["open_router/vendor/a:free", "open_router/paid/expensive"]})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "PAID_OR_UNSUPPORTED_TARGET"

    # Save valid priority combo
    r = await c.post("/cove/admin/routing/combos", headers=fcc_env.headers, json={"id": "free", "name": "Free Pool", "strategy": "priority", "targets": ["open_router/vendor/a:free", "open_router/vendor/b:free"], "fallback": True})
    assert r.status_code == 200, r.text

    fake_upstream.calls.clear()
    r = await c.post("/cove/v1/chat/completions", headers=fcc_env.headers, json={"model": "cove:combo:free", "stream": False, "messages": [{"role": "user", "content": "ping"}]})
    assert r.status_code == 200, r.text
    assert "vendor/b:free" in r.text
    # Header reports actual serving model
    served = r.headers.get("x-cove-served-model")
    assert served == "open_router/vendor/b:free", served
    # Never called paid global fallback, and no model outside combo called
    called_models = [x["model"] for x in fake_upstream.calls]
    assert "paid/expensive" not in called_models
    assert "vendor/b:free" in called_models

    # Cooldown now active for a:free -> next priority request prefers b:free first (a skipped)
    fake_upstream.calls.clear()
    r2 = await c.post("/cove/v1/chat/completions", headers=fcc_env.headers, json={"model": "cove:combo:free", "stream": False, "messages": [{"role": "user", "content": "ping2"}]})
    assert r2.status_code == 200
    called2 = [x["model"] for x in fake_upstream.calls]
    assert called2 == ["vendor/b:free"], called2


@pytest.mark.asyncio
async def test_pinned_model_never_silently_fails_over(fcc_env, fake_upstream):
    c = fcc_env.client
    _seed_openrouter_cache(fcc_env.app, ["vendor/a:free", "vendor/b:free"])
    fake_upstream.behavior = {"vendor/a:free": "quota429", "vendor/b:free": "echo_model"}
    fake_upstream.calls.clear()

    r = await c.post("/cove/v1/chat/completions", headers=fcc_env.headers, json={"model": "cove:model:open_router/vendor/a:free", "stream": False, "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 429
    called = {x["model"] for x in fake_upstream.calls}
    assert "vendor/b:free" not in called
    assert "paid/expensive" not in called


@pytest.mark.asyncio
async def test_non_failover_on_400_or_401(fcc_env, fake_upstream):
    c = fcc_env.client
    for behavior, expected in (("bad400", 400), ("auth401", 401)):
        fake_upstream.behavior = {"vendor/a:free": behavior, "vendor/b:free": "echo_model"}
        fake_upstream.calls.clear()
        combo = {"id": f"c-{behavior}", "name": behavior, "strategy": "priority", "targets": ["open_router/vendor/a:free", "open_router/vendor/b:free"]}
        await c.post("/cove/admin/routing/combos", headers=fcc_env.headers, json=combo)
        r = await c.post("/cove/v1/chat/completions", headers=fcc_env.headers, json={"model": f"cove:combo:c-{behavior}", "stream": False, "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == expected, (r.status_code, r.text)
        assert "vendor/b:free" not in {x["model"] for x in fake_upstream.calls}


@pytest.mark.asyncio
async def test_round_robin_strategy_rotates_primary(fcc_env, fake_upstream):
    c = fcc_env.client
    fake_upstream.behavior = {"vendor/a:free": "echo_model", "vendor/b:free": "echo_model"}
    await c.post("/cove/admin/routing/combos", headers=fcc_env.headers, json={"id": "rr", "name": "RR", "strategy": "round_robin", "targets": ["open_router/vendor/a:free", "open_router/vendor/b:free"], "fallback": True})

    served = []
    for i in range(4):
        r = await c.post("/cove/v1/chat/completions", headers=fcc_env.headers, json={"model": "cove:combo:rr", "stream": False, "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200, r.text
        served.append(r.headers.get("x-cove-served-model"))
    assert served == [
        "open_router/vendor/a:free",
        "open_router/vendor/b:free",
        "open_router/vendor/a:free",
        "open_router/vendor/b:free",
    ], served


@pytest.mark.asyncio
async def test_capability_testing_classification_and_idempotency(fcc_env, fake_upstream):
    c = fcc_env.client
    _seed_openrouter_cache(fcc_env.app, ["good/chat:free", "broken/chat:free", "limited/chat:free", "tool/chat:free"])
    fake_upstream.behavior = {
        "good/chat:free": "ok",
        "broken/chat:free": "wrong_text",
        "limited/chat:free": "quota429",
        "tool/chat:free": "tool_ok",
    }

    # Model defect: HTTP 200 but wrong semantic output
    r = await c.post("/cove/admin/testing/run?wait=true", headers=fcc_env.headers, json={"kind": "model", "id": "open_router/broken/chat:free", "capability": "chat", "operation_id": "op-broken-1"})
    assert r.status_code == 200, r.text
    res = r.json()["result"]["results"]["open_router/broken/chat:free"]
    assert res["status"] == "failed"
    assert res["category"] == "model_defect"
    assert res["source"] == "fixture"

    # Quota error classified separately from model defect
    r = await c.post("/cove/admin/testing/run?wait=true", headers=fcc_env.headers, json={"kind": "model", "id": "open_router/limited/chat:free", "capability": "chat", "operation_id": "op-limited-1"})
    res = r.json()["result"]["results"]["open_router/limited/chat:free"]
    assert res["category"] == "quota"
    assert res["status"] == "failed"

    # Code/tool test passed with tool call
    r = await c.post("/cove/admin/testing/run?wait=true", headers=fcc_env.headers, json={"kind": "model", "id": "open_router/tool/chat:free", "capability": "code", "operation_id": "op-tool-1"})
    res = r.json()["result"]["results"]["open_router/tool/chat:free"]
    assert res["status"] == "passed" and res["category"] is None

    # Idempotency: repeat operation_id with the IDENTICAL payload does not run again
    before_calls = len(fake_upstream.calls)
    r = await c.post("/cove/admin/testing/run?wait=true", headers=fcc_env.headers, json={"kind": "model", "id": "open_router/broken/chat:free", "capability": "chat", "operation_id": "op-broken-1"})
    assert r.status_code == 200
    assert r.json().get("duplicate") is True
    assert len(fake_upstream.calls) == before_calls

    # Same operation_id with different payload -> 409
    r = await c.post("/cove/admin/testing/run?wait=true", headers=fcc_env.headers, json={"kind": "model", "id": "open_router/good/chat:free", "capability": "chat", "operation_id": "op-tool-1"})
    assert r.status_code == 409


@pytest.mark.asyncio
async def test_quota_dashboard_explicitness_and_header_observation(fcc_env):
    from free_claude_code.cove.quotas import QuotaCollector, parse_rate_headers

    q = QuotaCollector()
    headers = {
        "x-ratelimit-limit-requests": "60",
        "x-ratelimit-remaining-requests": "55",
        "x-ratelimit-reset-requests": "12s",
    }
    q.record_headers("open_router", headers)
    parsed = q._observed["open_router"]
    assert parsed["rpm"]["limit"] == 60
    assert parsed["rpm"]["remaining"] == 55
    assert parsed["rpd"] is None  # RPD never fabricated from RPM
    assert parsed["resetAt"] is None  # relative reset never invented as clock time
    assert parsed["resetRaw"] == "12s"

    # Browser endpoint shows disconnected without estimates
    r = await fcc_env.client.get("/cove/admin/quotas", headers=fcc_env.headers)
    assert r.status_code == 200
    for item in r.json()["quotas"]:
        if item["kind"] in {"disconnected", "dashboard", "unsupported", "unavailable", "unknown"}:
            assert item["limit"] is None and item["used"] is None


@pytest.mark.asyncio
async def test_engine_eligibility_validation_and_explicit_pairing(fcc_env, fake_upstream):
    c = fcc_env.client
    _seed_openrouter_cache(fcc_env.app, ["tool/model:free", "text-embedding-3-small:free"])
    fake_upstream.behavior = {"tool/model:free": "echo_model"}

    # chat engine accepts free chat model
    r = await c.post("/cove/admin/routing/validate", headers=fcc_env.headers, json={"engine": "chat", "model": "open_router/tool/model:free"})
    assert r.status_code == 200 and r.json()["ok"] is True

    # claude engine rejects non-tool embedding model with typed code, never substitutes
    r = await c.post("/cove/admin/routing/validate", headers=fcc_env.headers, json={"engine": "claude", "model": "open_router/text-embedding-3-small:free"})
    assert r.json()["ok"] is False
    assert r.json()["code"] in {"ENGINE_MODEL_UNSUPPORTED", "MODEL_CHAT_UNSUPPORTED"}
    assert r.json()["engine"] == "claude"

    # Paid model rejected by validate and by gateway
    r = await c.post("/cove/admin/routing/validate", headers=fcc_env.headers, json={"engine": "codex", "model": "open_router/paid/model"})
    assert r.json()["ok"] is False and r.json()["code"] == "MODEL_NOT_FREE"

    # Unknown engine rejected
    r = await c.post("/cove/v1/chat/completions", headers={**fcc_env.headers, "x-cove-engine": "bash"}, json={"model": "cove:model:open_router/tool/model:free", "stream": False, "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 422

    # Claude Code engine via X-Cove-Engine chat route: valid tool model executes on pinned model
    fake_upstream.calls.clear()
    r = await c.post(
        "/cove/v1/chat/completions",
        headers={**fcc_env.headers, "x-cove-engine": "claude"},
        json={"model": "cove:model:open_router/tool/model:free", "stream": False, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.status_code == 200, r.text
    called = {x["model"] for x in fake_upstream.calls if x["model"]}
    assert called == {"tool/model:free"}, called


@pytest.mark.asyncio
async def test_native_messages_and_responses_cove_endpoints(fcc_env, fake_upstream):
    c = fcc_env.client
    _seed_openrouter_cache(fcc_env.app, ["vendor/a:free"])
    fake_upstream.behavior = {"vendor/a:free": "echo_model"}

    # Native Anthropic Messages protocol via Cove
    r = await c.post(
        "/cove/v1/messages",
        headers=fcc_env.headers,
        json={"model": "cove:model:open_router/vendor/a:free", "max_tokens": 64, "stream": False, "messages": [{"role": "user", "content": "ping"}]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["type"] == "message"

    # Non-free model rejected on Messages too
    r = await c.post(
        "/cove/v1/messages",
        headers=fcc_env.headers,
        json={"model": "open_router/vendor/paid", "max_tokens": 64, "stream": False, "messages": [{"role": "user", "content": "ping"}]},
    )
    assert r.status_code in (400, 422)
    assert fake_upstream.calls[-1]["model"] == "vendor/a:free"

    # OpenAI Responses protocol via Cove (FCC native /responses is streaming-only)
    r = await c.post(
        "/cove/v1/responses",
        headers=fcc_env.headers,
        json={"model": "cove:model:open_router/vendor/a:free", "stream": True, "input": "ping"},
    )
    assert r.status_code == 200, r.text[:300]
    assert "response" in r.text  # Responses SSE event stream


@pytest.mark.asyncio
async def test_upstream_error_never_leaks_configured_secret(fcc_env, fake_upstream):
    c = fcc_env.client
    # Connect a managed key via Cove (not process env) so redaction knows it
    secret = "sk-test-fixture-198454a583dafaf164cfe475"
    r = await c.post("/cove/admin/providers/connect", headers=fcc_env.headers, json={"provider": "open_router", "key": secret, "freeConfirmed": True})
    assert r.status_code == 200, r.text
    # Inject the secret into this test's runtime ProviderSettings (frozen Pydantic model).
    svc = fcc_env.app.state.cove_service
    settings = svc.settings_of(fcc_env.app.state.services)
    ps = settings.providers.get("open_router")
    from pydantic import SecretStr
    object.__setattr__(ps, "api_keys", (SecretStr(secret),))
    _seed_openrouter_cache(fcc_env.app, ["vendor/a:free"])
    fake_upstream.secret_markers = [secret]
    fake_upstream.behavior = {"vendor/a:free": "quota429"}

    r = await c.post(
        "/cove/v1/chat/completions",
        headers=fcc_env.headers,
        json={"model": "cove:model:open_router/vendor/a:free", "stream": False, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.status_code in (429, 502), (r.status_code, r.text[:200])
    assert secret not in r.text
    act = await c.get("/cove/admin/activity", headers=fcc_env.headers)
    assert secret not in act.text
