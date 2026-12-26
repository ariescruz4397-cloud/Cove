"""Offline tests for strict, expiring OpenRouter free discovery."""
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from free_claude_code.cove.openrouter_catalog import OpenRouterFreeCatalog, parse_free_models
from free_claude_code.cove import policy


def model(id, pricing=None, inputs=None, outputs=None, parameters=None):
    return {"id": id, "pricing": {"prompt": "0", "completion": "0"} if pricing is None else pricing,
            "architecture": {"input_modalities": ["text"] if inputs is None else inputs,
                             "output_modalities": ["text"] if outputs is None else outputs},
            "supported_parameters": ["tools"] if parameters is None else parameters}


class CatalogTests(unittest.TestCase):
    def test_exact_free_zero_price_text_only(self):
        rows = [model("lab/chat:free"), model("lab/chat2:free", parameters=[]),
                model("lab/paid"), model("lab/nonzero:free", {"prompt": "0", "completion": "0.1"}),
                model("lab/extra:free", {"prompt": "0", "completion": "0", "request": "0.001"}),
                model("lab/unknown:free", {"prompt": "0"}),
                model("lab/tts:free", outputs=["audio"]), model("lab/dup:free"),model("lab/dup:free"),
                model("lab/invalid:free", {"prompt": "NaN", "completion": "0"})]
        self.assertEqual(parse_free_models({"data": rows}), {"lab/chat:free": True, "lab/chat2:free": False})
    def test_cache_refresh_and_failure_closes_admission(self):
        now = [0]
        payload = [{"data": [model("lab/first:free")]}]
        def fetch():
            if isinstance(payload[0], Exception):
                raise payload[0]
            return payload[0]
        c = OpenRouterFreeCatalog(fetch=fetch, clock=lambda: now[0])
        self.assertEqual(c.models(), {"lab/first:free": True})
        payload[0] = {"data": [model("lab/second:free")]}
        now[0] = 59
        self.assertEqual(c.models(), {"lab/first:free": True})
        now[0] = 60
        self.assertEqual(c.models(), {"lab/second:free": True})
        payload[0] = OSError("offline")
        now[0] = 120
        self.assertEqual(c.models(), {})
    def test_policy_rejects_paid_or_stale_and_requires_confirmed_official_connection(self):
        store = SimpleNamespace(provider_state=lambda key: {"free_confirmed": True}, test_results=lambda ref: {}, profiles=lambda: {})
        settings = SimpleNamespace(providers={"open_router": SimpleNamespace(base_url="https://openrouter.ai/api/v1")},
                                   custom_provider=lambda key: None)
        with patch.object(policy, "provider_configured", return_value=True), patch.object(policy, "verified_openrouter_models", return_value={"lab/chat:free": True, "lab/only-chat:free": False}):
            self.assertTrue(policy.evaluate_route(settings, "open_router/lab/chat:free", store=store).free)
            self.assertFalse(policy.evaluate_route(settings, "open_router/lab/only-chat:free", store=store).capabilities["code"])
            for mid in ("lab/paid", "lab/unknown:free"):
                self.assertFalse(policy.evaluate_route(settings, "open_router/"+mid, store=store).free)
            settings.providers["open_router"].base_url = "https://example.net/v1"
            self.assertFalse(policy.evaluate_route(settings, "open_router/lab/chat:free", store=store).free)
            settings.providers["open_router"].base_url = "https://openrouter.ai/api/v1"
            store.provider_state = lambda key: {"free_confirmed": False}
            self.assertFalse(policy.evaluate_route(settings, "open_router/lab/chat:free", store=store).free)

if __name__ == "__main__":
    unittest.main()
