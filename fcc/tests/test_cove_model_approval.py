"""Tests for provider-wide scan completion and the live-pass/add gate."""
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from free_claude_code.cove import policy
from free_claude_code.cove.service import CoveService

REF = "open_router/lab/chat:free"


class ApprovalTests(unittest.TestCase):
    def test_live_pass_and_manual_add_are_both_required(self):
        data = {}
        profiles = {}
        st = SimpleNamespace(provider_state=lambda _: {"free_confirmed": True, "connected_at": "2026-12-26T10:00:00+00:00"},
                             test_results=lambda _: data, profiles=lambda: profiles)
        settings = SimpleNamespace(providers={"open_router": SimpleNamespace(base_url="https://openrouter.ai/api/v1")},
                                   custom_provider=lambda key: None)
        def eligible():
            return policy.evaluate_route(settings, REF, store=st)
        with patch.object(policy, "provider_configured", return_value=True), patch.object(policy, "verified_openrouter_models", return_value={"lab/chat:free": True}):
            self.assertTrue(eligible().free)
            self.assertFalse(eligible().ready)
            self.assertEqual(eligible().state, "test_required")
            self.assertFalse(policy.check_engine_model("chat", eligible())[0])
            token = policy.TEST_PROBE_REF.set(REF)
            try:
                self.assertTrue(eligible().ready)
                self.assertFalse(policy.evaluate_route(settings, "open_router/lab/paid", store=st).free)
            finally:
                policy.TEST_PROBE_REF.reset(token)
            self.assertFalse(eligible().ready)
            data["chat"] = {"status": "passed", "passed": True, "source": "fixture", "model": REF,
                            "tested_at": "2026-12-26T10:01:00+00:00", "requested_model": "cove:model:" + REF}
            self.assertFalse(policy.live_chat_passed(REF, st))
            data["chat"]["source"] = "live"
            self.assertTrue(policy.live_chat_passed(REF, st))
            self.assertEqual(eligible().state, "awaiting_add")
            self.assertFalse(eligible().ready)
            profiles[REF] = {}
            self.assertTrue(eligible().ready)
            data["chat"]["model"] = "open_router/lab/other:free"
            self.assertFalse(eligible().ready)
            data["chat"]["model"] = REF
            data["chat"]["tested_at"] = "2026-12-26T09:00:00+00:00"
            self.assertFalse(eligible().ready)


class FakeStore:
    def __init__(self):
        self.jobs = {}
        self.tests = {}
    def begin_job(self, id, operation, kind, payload_hash, label, mode):
        job = {"job": id, "status": "running"}
        self.jobs[id] = job
        return job, True
    def update_job(self, id, fields):
        self.jobs[id].update(fields)
    def get_job(self, id):
        return self.jobs.get(id)
    def record_activity(self, payload):
        pass
    def record_test_result(self, ref, capability, result):
        self.tests[ref] = result


class ScanTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_fourteen_attempted_even_after_quota_and_exception(self):
        store = FakeStore()
        refs = [f"open_router/lab/model-{i}:free" for i in range(14)]
        attempted = []
        async def probe(services, route, cap, *, store_ref):
            attempted.append(store_ref)
            if store_ref == refs[1]:
                raise OSError("simulated connection failure")
            failed = store_ref in {refs[0], refs[3]}
            return {"passed": not failed, "category": "quota" if store_ref == refs[0] else "model_defect" if failed else None,
                    "http_status": 429 if store_ref == refs[0] else 400 if failed else 200,
                    "model": store_ref, "detail": "test fixture"}
        fake = SimpleNamespace(store=store, settings_of=lambda svc: None, bind_settings=lambda settings: None,
                               free_models_for=lambda svc,p,s: ([{"id": ref, "candidateReady": True, "ready": False} for ref in refs], 0),
                               provider_mode="live", _running_targets=set(), _run_single_test=probe)
        out = await CoveService.run_test_job(fake, None, {"kind": "provider", "id": "open_router", "capability": "chat"}, wait=True)
        self.assertEqual(attempted, refs)
        job = out["result"]
        self.assertEqual(job["total"], 14)
        self.assertEqual(job["not_tested"], 0)
        self.assertEqual(len(job["results"]),14)
        self.assertEqual(job["results"][refs[0]]["category"], "quota")
        self.assertEqual(job["results"][refs[1]]["category"], "transport")
        self.assertEqual(sum(bool(r["passed"]) for r in job["results"].values()),11)


class CloudCandidateTests(unittest.TestCase):
    def test_catalog_candidates_are_not_grandfathered(self):
        settings = SimpleNamespace(
            providers={name: SimpleNamespace(base_url=None,proxy=None)
                       for name in ('gemini','cloudflare')},
            custom_provider=lambda key: None)
        st = SimpleNamespace(provider_state=lambda k: {"free_confirmed": True},
                             test_results=lambda ref: {}, profiles=lambda: {})
        with patch.object(policy, "provider_configured", return_value=True):
            for ref in policy.FREE_TIER_CANDIDATES_4274:
                el = policy.evaluate_route(settings, ref, store=st)
                self.assertTrue(el.free, ref)
                self.assertEqual(el.ready, ref in policy.EXISTING_4274_ROUTES, ref)
                if ref not in policy.EXISTING_4274_ROUTES:
                    self.assertEqual(el.state, "test_required")
            for ref in ("gemini/gemini-4-carbon", "gemini/gemini-4-neon",
                        "cloudflare/@cf/zai-org/glm-5.3",
                        "cloudflare/@cf/moonshotai/kimi-k2.7-code"):
                self.assertFalse(policy.evaluate_route(settings, ref, store=st).free, ref)
            st.provider_state = lambda k: {"free_confirmed": False}
            self.assertFalse(policy.evaluate_route(settings, "gemini/gemini-helium", store=st).free)
            self.assertFalse(policy.evaluate_route(settings, "cloudflare/@cf/openai/gpt-oss-20b", store=st).free)

if __name__ == "__main__":
    unittest.main()
