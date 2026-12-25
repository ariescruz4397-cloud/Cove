"""Regression tests for combined chat/code routing. No live provider calls."""
import pytest
from free_claude_code.cove.testing import run_capability_probe

@pytest.mark.asyncio
async def test_code_plan_rotates_once_skips_cooldowns_and_never_routes_paid(fcc_env, fake_upstream):
    c = fcc_env.client
    target = ["open_router/vendor/a:free", "open_router/vendor/b:free", "open_router/vendor/c:free"]
    assert (await c.post("/cove/admin/routing/combos", headers=fcc_env.headers, json={
        "id":"plan", "name":"Plan", "strategy":"round_robin", "targets": target, "fallback":True})).status_code == 200
    body = {"engine":"claude", "model":"cove:combo:plan"}
    validation = await c.post("/cove/admin/routing/validate", headers=fcc_env.headers, json=body)
    assert validation.json()["ok"] and "candidates" not in validation.json()
    async def plan():
        res = await c.post("/cove/admin/routing/validate",headers=fcc_env.headers,json={**body,"plan":True})
        assert res.status_code == 200
        return res.json()
    assert (await plan())["candidates"] == ["cove:model:"+m for m in target]
    assert (await plan())["candidates"] == ["cove:model:"+m for m in target[1:]+target[:1]]
    import time
    service=fcc_env.app.state.cove_service
    service._cooldowns[target[0]]=time.monotonic()+60
    assert "cove:model:"+target[0] not in (await plan())["candidates"]
    service._cooldowns.update({m:time.monotonic()+60 for m in target})
    unavailable=await plan()
    assert not unavailable["ok"] and unavailable["candidates"]==[]
    assert fake_upstream.calls == []

@pytest.mark.asyncio
async def test_code_plan_respects_fallback_toggle_and_pinned_selection(fcc_env,fake_upstream):
    c=fcc_env.client
    targets=["open_router/vendor/a:free","open_router/vendor/b:free"]
    await c.post("/cove/admin/routing/combos",headers=fcc_env.headers,json={"id":"single","name":"Single","targets":targets,"fallback":False})
    r=await c.post("/cove/admin/routing/validate",headers=fcc_env.headers,json={"engine":"codex","model":"cove:combo:single","plan":True})
    assert r.json()["candidates"]==["cove:model:"+targets[0]]
    r=await c.post("/cove/admin/routing/validate",headers=fcc_env.headers,json={"engine":"codex","model":"cove:model:open_router/vendor/b:free","plan":True})
    assert r.json()["candidates"]==["cove:model:"+targets[1]]
    r=await c.post("/cove/admin/routing/validate",headers=fcc_env.headers,json={"engine":"codex","model":"cove:model:open_router/paid/expensive","plan":True})
    assert not r.json()["ok"] and r.json()["candidates"]==[]
    assert fake_upstream.calls == []

@pytest.mark.asyncio
async def test_tool_probe_requires_expected_argument_and_provenance():
    def reply(value):
        async def runner(_):
            import json
            return 200,{"choices":[{"message":{"tool_calls":[{"function":{"name":"cove_fixture_probe","arguments":json.dumps({"value":value})}}]}}]},None
        return runner
    fail=await run_capability_probe("code","route",reply("wrong"),source="fixture")
    assert not fail["passed"] and fail["model"] is None and fail["requested_model"]=="route"
    passed=await run_capability_probe("code","route",reply("ping"),source="fixture")
    assert passed["passed"] and passed["source"]=="fixture" and passed["probe_kind"]=="function-call"
