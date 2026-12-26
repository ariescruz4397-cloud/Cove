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
    # Explicitly available NIM developer endpoints, excluding deprecated/partner routes.
    "nvidia_nim": frozenset({"nvidia/nemotron-3.5-lightning-30b-a3b", "nvidia/nemotron-3.5-bolt-e4b", "nvidia/nemotron-3-ultra-550b-a55b"}),
    # First-party API-Inference examples only; never :auto or linked paid API-Provider routes.
    "modelscope": frozenset({"zai-org/GLM-5.1", "MiniMax/MiniMax-M3"}),
    # Current documented trial Chat model IDs, not deprecated aliases or paid Model Vault.
    "cohere": frozenset({"command-a-plus-05-2026", "command-a-03-2025", "command-r7b-12-2024", "command-a-translate-08-2025", "command-a-reasoning-08-2025", "command-a-vision-07-2025", "command-r-08-2024", "command-r-plus-08-2024", "north-mini-code-1.0"}),
}
PROVIDER_RESEARCH = (
    ("Pollinations", "https://github.com/pollinations/pollinations/blob/main/gen.pollinations.ai/src/docs/models.md", "Official free text catalog; require Quest-only key, no paid balance or surcharge."),
    ("AI Horde", "https://oai.aihorde.net/docs", "Volunteer-run free endpoints; manual, non-sensitive prompts only; variable queues and models."),
    ("Gonka Broker", "https://docs.gonkabroker.com/guides/billing-and-deposits/", "Monthly free grant where available; phone verification; paid balance takes over, so must verify hard no-spend."),
    ("Zro / MoonMath", "https://zro.moonmath.ai/pricing", "Daily DeepSeek allowance; verify no-spend account and disable paid tools; free prompts may be retained."),
    ("BazaarLink", "https://bazaarlink.ai/en/faq", "Dynamic free models; paid overflow possible; verify hard cap and exact IDs."),
    ("Inpherio", "https://inpherio.co.uk/free-models", "Free models with 2FA; zero-credit account only, paid overflow disabled; volunteer hosts handle prompts."),
    ("TryFlama", "https://ai.tryflama.com/docs", "Advertises free API; verify upstream authorization, privacy, and rate limits before onboarding."),
)
# Each new connection requires an owner-confirmed credential kind. This is not
# a provider-reported account plan check: no key is usable before that confirmation.
BATCH_CREDENTIAL_KINDS = {
    "clod": ("sandbox_zero_usd", "I created a dedicated CLōD $0 sandbox API key; I verified its sandbox mode in the provider dashboard."),
    "modelscope": ("first_party_free", "I use the first-party free ModelScope API-Inference allowance, with no linked paid API-Provider route."),
    "nvidia_nim": ("developer_free", "I use a free NVIDIA Developer API key for development, research or evaluation only; no enterprise or paid endpoint."),
    "cohere": ("trial_only", "I use a free Cohere trial key for evaluation, not a paid production or Model Vault key."),
}
DIRECT_PROVIDER_DETAILS = {
    "clod": ("https://app.clod.io/docs/keys-and-usage", "Free text allowance only; a dedicated $0 sandbox key is required because excess use can be priced. No paid balance or billing."),
    "modelscope": ("https://modelscope.cn/docs/model-service/API-Inference/intro", "First-party free API-Inference for experimentation only; no paid API-Provider, :auto routing, or linked paid account."),
    "nvidia_nim": ("https://docs.api.nvidia.com/nim/docs/product", "Official hosted free developer endpoints for prototyping and evaluation, not production."),
    "cohere": ("https://docs.cohere.com/docs/rate-limits", "Free personal trial key only; documented limits, not paid production. Do not use for production."),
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


# CLōD marks allowance-eligible models with an explicit free boolean. Their
# normal per-token price may be nonzero; this is NOT an unlimited zero-price
# catalog. Only a separately confirmed sandbox credential is eligible.
CLOD_BASE = "https://api.clod.io/v1"
CLOD_CATALOG = "https://app.clod.io/models.json"

def parse_clod_models(payload):
    if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int or payload.get("schema_version") != 1 or payload.get("api_base_url") != CLOD_BASE or payload.get("currency") != "USD" or not isinstance(payload.get("models"), list):
        raise ValueError("CLoD catalog is not the documented model list")
    out, seen = {}, set()
    for row in payload["models"]:
        if not isinstance(row, dict):
            continue
        mid = row.get("id")
        if not isinstance(mid, str) or not re.fullmatch(r"clod/[A-Za-z0-9][A-Za-z0-9_.-]{0,149}", mid):
            continue
        if mid in seen:
            out.pop(mid, None)
            continue
        seen.add(mid)
        if row.get("free") is not True or row.get("deprecated") is not False:
            continue
        types = row.get("types")
        if not isinstance(types, list) or not any(isinstance(t, dict) and t.get("key") == "text-text" for t in types):
            continue
        if not isinstance(row.get("input_modalities"), list) or "text" not in row["input_modalities"]:
            continue
        # Require declared token prices to recognize the published schema. Do
        # not classify nonzero overflow pricing as free: the sandbox is mandatory.
        price = row.get("pricing")
        if not isinstance(price, dict) or price.get("currency") != "USD" or not isinstance(price.get("prices"), list):
            continue
        valid = {}
        for entry in price["prices"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("key"), str):
                valid = {}; break
            key = entry["key"]; amount = entry.get("price")
            if key not in {"input_per_1m_tokens", "cached_input_per_1m_tokens", "output_per_1m_tokens"} or key in valid or type(amount) not in (float, int) or not 0 <= amount < 1e6 or entry.get("unit") != "tokens" or type(entry.get("per_quantity")) is not int or entry.get("per_quantity") != 1000000:
                valid = {}; break
            valid[key] = amount
        if not {"input_per_1m_tokens", "output_per_1m_tokens"} <= valid.keys():
            continue
        caps = row.get("capabilities")
        if not isinstance(caps, dict) or type(caps.get("tools")) is not bool:
            continue
        out[mid] = caps["tools"]
    return out

_clod_lock = threading.Lock()
_clod_cache = {}
_clod_next = float("-inf")

def verified_clod_models():
    global _clod_cache, _clod_next
    with _clod_lock:
        if time.monotonic() >= _clod_next:
            try:
                opener = build_opener(ProxyHandler({}), _NoRedirect())
                with opener.open(Request(CLOD_CATALOG, headers={"Accept": "application/json"}), timeout=5) as response:
                    if response.status != 200 or response.geturl() != CLOD_CATALOG:
                        raise ValueError("Non-authoritative CLoD catalog")
                    data = response.read(MAX_BYTES + 1)
                    if len(data) > MAX_BYTES:
                        raise ValueError("CLoD catalog exceeded size limit")
                _clod_cache = parse_clod_models(json.loads(data))
                _clod_next = time.monotonic() + 60
            except Exception:
                _clod_cache = {}
                _clod_next = time.monotonic() + 15
        return dict(_clod_cache)
