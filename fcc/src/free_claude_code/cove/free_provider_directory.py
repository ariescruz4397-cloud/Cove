"""Reviewed provider expansion (2026-12-26); candidate, never approval.

A documented free offering is not proof a particular paid account is free.
Unimplemented/ambiguous services are listed separately and cannot accept keys.
"""
import json
import re
import threading
import time
from urllib.request import ProxyHandler, Request, build_opener
from .openrouter_catalog import _NoRedirect, _zero, MAX_BYTES

KILO_BASE = "https://api.kilo.ai/api/gateway"
ADDITIONAL_FIXED_MODELS = {
    "groq": frozenset({"openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"}),
    "sambanova": frozenset({"gpt-oss-120b", "gemma-4-31B-it"}),
}
PROVIDER_RESEARCH = (
    ("NVIDIA NIM", "https://build.nvidia.com/explore", "Free developer endpoints; evaluation only; verify exact free endpoints and privacy terms."),
    ("Cohere", "https://docs.cohere.com/docs/rate-limits", "Free trial keys, 1,000 calls/month; personal evaluation only; verify trial-key type before activation."),
    ("ModelScope", "https://modelscope.cn/docs/model-service/API-Inference/intro", "Free selected first-party inference, daily account/model limits; verify region and exclude linked paid API-Provider routes."),
    ("CLōD", "https://app.clod.io/docs/free-usage", "50 text requests and 200K tokens/day; require verified $0 sandbox key because oversized requests can be billed."),
    ("Pollinations", "https://github.com/pollinations/pollinations/blob/main/gen.pollinations.ai/src/docs/models.md", "Official free text catalog; require Quest-only key, no paid balance or surcharge."),
    ("AI Horde", "https://oai.aihorde.net/docs", "Volunteer-run free endpoints; manual, non-sensitive prompts only; variable queues and models."),
    ("Gonka Broker", "https://docs.gonkabroker.com/guides/billing-and-deposits/", "Monthly free grant where available; phone verification; paid balance takes over, so must verify hard no-spend."),
    ("Zro / MoonMath", "https://zro.moonmath.ai/pricing", "Daily DeepSeek allowance; verify no-spend account and disable paid tools; free prompts may be retained."),
    ("BazaarLink", "https://bazaarlink.ai/en/faq", "Dynamic free models; paid overflow possible; verify hard cap and exact IDs."),
    ("Inpherio", "https://inpherio.co.uk/free-models", "Free models with 2FA; zero-credit account only, paid overflow disabled; volunteer hosts handle prompts."),
    ("TryFlama", "https://ai.tryflama.com/docs", "Advertises free API; verify upstream authorization, privacy, and rate limits before onboarding."),
)
DIRECT_PROVIDER_DETAILS = {
    "groq": ("https://console.groq.com/docs/rate-limits", "Use a Free plan account, no billing or payment method."),
    "sambanova": ("https://docs.sambanova.ai/docs/en/models/rate-limits", "Free tier without payment method; developer evaluation only, not production."),
    "kilo": ("https://kilo.ai/docs/gateway/usage-and-billing", "Exact zero-price models only; no BYOK, credits, paid tools or automatic top-ups. Free prompts may be logged."),
    "routeway": ("https://docs.routeway.ai/getting-started/chat-uis", "Exact free models only; no paid credits, subscription, or top-up."),
}

def parse_kilo_models(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("Kilo catalog is not a model list")
    out, seen = {}, set()
    for row in payload["data"]:
        if not isinstance(row, dict):
            continue
        mid = row.get("id")
        if not isinstance(mid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.:-]{0,149}", mid):
            continue
        if mid in seen:
            out.pop(mid, None)
            continue
        seen.add(mid)
        if row.get("isFree") is not True or row.get("autoRouting", False) is not False or mid.lower().startswith(("kilo-auto/", "auto/")) or mid.lower().split("/")[1].split(":")[0] == "auto":
            continue
        pricing = row.get("pricing")
        if not isinstance(pricing, dict) or not {"prompt", "completion"} <= pricing.keys() or not all(_zero(v) for v in pricing.values()):
            continue
        arch = row.get("architecture")
        if not isinstance(arch, dict):
            continue
        ins, outs = arch.get("input_modalities"), arch.get("output_modalities")
        if not isinstance(ins, list) or not isinstance(outs, list) or "text" not in ins or "text" not in outs:
            continue
        params = row.get("supported_parameters")
        out[mid] = isinstance(params, list) and "tools" in params
    return out

_lock = threading.Lock()
_cache = {}
_next = float("-inf")
def verified_kilo_models():
    global _cache, _next
    with _lock:
        if time.monotonic() >= _next:
            try:
                url = KILO_BASE + "/models"
                opener = build_opener(ProxyHandler({}), _NoRedirect())
                with opener.open(Request(url, headers={"Accept":"application/json"}), timeout=5) as response:
                    if response.status != 200 or response.geturl() != url:
                        raise ValueError("Non-authoritative Kilo catalog")
                    body = response.read(MAX_BYTES + 1)
                    if len(body) > MAX_BYTES:
                        raise ValueError("Kilo catalog exceeded size limit")
                _cache = parse_kilo_models(json.loads(body))
                _next = time.monotonic() + 60
            except Exception:
                _cache = {}
                _next = time.monotonic() + 15
        return dict(_cache)

ROUTEWAY_BASE = "https://api.routeway.ai/v1"

def parse_routeway_models(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("Routeway catalog is not a model list")
    out, seen = {}, set()
    # Nested price objects contain a unit and a numeric price; reject unknown
    # price forms rather than assuming a missing cost is zero.
    def zero_price(value):
        if not isinstance(value, dict) or not value:
            return False
        if "price_per_million_t" in value:
            return set(value) <= {"unit","price_per_million_t"} and _zero(value["price_per_million_t"])
        return all(zero_price(v) for v in value.values())
    for row in payload["data"]:
        if not isinstance(row, dict):
            continue
        mid = row.get("id")
        if not isinstance(mid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,149}:free", mid):
            continue
        if mid in seen:
            out.pop(mid, None)
            continue
        seen.add(mid)
        if (row.get("available") is not True or row.get("sub", False) is not False
                or row.get("autoRouting", False) is not False or mid.lower().startswith(("auto:", "routeway-auto:"))):
            continue
        endpoints = row.get("endpoints")
        price = row.get("pricing")
        if not isinstance(endpoints, list) or "/v1/chat/completions" not in endpoints:
            continue
        if not isinstance(price, dict) or not {"input", "output"} <= price.keys() or not zero_price(price):
            continue
        params = row.get("supported_parameters")
        out[mid] = isinstance(params,list) and "tools" in params
    return out

_routeway_lock = threading.Lock()
_routeway_cache = {}
_routeway_next = float("-inf")
def verified_routeway_models():
    global _routeway_cache, _routeway_next
    with _routeway_lock:
        if time.monotonic() >= _routeway_next:
            try:
                url = ROUTEWAY_BASE + "/models"
                opener = build_opener(ProxyHandler({}), _NoRedirect())
                with opener.open(Request(url, headers={"Accept": "application/json"}), timeout=5) as response:
                    if response.status != 200 or response.geturl() != url:
                        raise ValueError("Non-authoritative Routeway catalog")
                    body = response.read(MAX_BYTES + 1)
                    if len(body) > MAX_BYTES:
                        raise ValueError("Routeway catalog exceeded size limit")
                _routeway_cache = parse_routeway_models(json.loads(body))
                _routeway_next = time.monotonic() + 60
            except Exception:
                _routeway_cache = {}
                _routeway_next = time.monotonic() + 15
        return dict(_routeway_cache)
