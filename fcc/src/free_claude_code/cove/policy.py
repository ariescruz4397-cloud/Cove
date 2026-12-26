"""Free-only provider/model and engine eligibility policy for Cove.

Nothing in this module estimates or assumes a paid route is usable. A model is a
Cove route only when its provider family is explicitly supported and configured
and the model passes a documented free-tier rule.
"""

import os
from contextvars import ContextVar
from datetime import datetime
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from free_claude_code.config.provider_catalog import PROVIDER_CATALOG
from free_claude_code.config.settings import Settings
from free_claude_code.core.model_capabilities import ModelInputModality
from .guarded_accounts import CUSTOM_ID, admitted_account
from .openrouter_catalog import OFFICIAL_BASE_URL, verified_openrouter_models
from .free_provider_directory import (
    ADDITIONAL_FIXED_MODELS, BATCH_CREDENTIAL_KINDS, KILO_BASE,
    ROUTEWAY_BASE, verified_clod_models, verified_kilo_models, verified_routeway_models,
)
from .free_credential import UNVERIFIED_PLANS, credential_binding_matches

# Cove public provider key -> FCC provider id.
PUBLIC_TO_FCC_PROVIDER: dict[str, str] = {
    "open_router": "open_router",
    "google": "gemini",
    "cloudflare": "cloudflare",
    "groq": "groq",
    "sambanova": "sambanova",
    "kilo": "kilo",
    "routeway": "routeway",
    "clod": "clod",
    "modelscope": "modelscope",
    "nvidia_nim": "nvidia_nim",
    "cohere": "cohere",
    "ollama": "ollama",
    "lmstudio": "lmstudio",
    "llamacpp": "llamacpp",
}
FCC_TO_PUBLIC_PROVIDER: dict[str, str] = {
    value: key for key, value in PUBLIC_TO_FCC_PROVIDER.items()
}
PROVIDER_LABELS: dict[str, str] = {
    "open_router": "OpenRouter (free models)",
    "google": "Google AI Studio (free tier)",
    "cloudflare": "Cloudflare Workers AI",
    "groq": "GroqCloud (free plan)",
    "sambanova": "SambaNova (developer evaluation)",
    "kilo": "Kilo Gateway (free models)",
    "routeway": "Routeway (free models)",
    "clod": "CLōD ($0 sandbox only)",
    "modelscope": "ModelScope (first-party free inference)",
    "nvidia_nim": "NVIDIA NIM (developer evaluation)",
    "cohere": "Cohere (trial evaluation)",
    "ollama": "Ollama (local loopback)",
    "lmstudio": "LM Studio (local loopback)",
    "llamacpp": "llama.cpp (local loopback)",
}
REMOTE_PROVIDERS = frozenset({"open_router", "google", "cloudflare", "groq", "sambanova", "kilo", "routeway", *BATCH_CREDENTIAL_KINDS})
LOCAL_PROVIDERS = frozenset({"ollama", "lmstudio", "llamacpp"})
SUPPORTED_ENGINES = frozenset({"chat", "claude", "codex", "opencode", "antigravity"})

# Model substrings that indicate embedding/audio-only endpoints without chat tools.
_NON_CHAT_HINTS = (
    "embed",
    "rerank",
    "tts",
    "whisper",
    "transcribe",
    "moderation",
    "image-gen",
    "-aqa",
)
_VISION_HINTS = (
    "vision",
    "vl",
    "llava",
    "gemini-1.5",
    "gemini-2",
    "gemma-3",
    "pixtral",
    "gpt-4o",
    "gpt-4.1",
    "4o-mini",
    "-omni",
    "qwen3.5",
)
_FILE_HINTS = (
    "gemini-",
    "claude",
    "gpt-4o",
    "gpt-4.1",
)


def normalize_public_provider(provider: str) -> str:
    """Map aliases like 'gemini' to canonical Cove public provider keys."""
    cleaned = provider.strip()
    if cleaned in {"gemini", "google_ai_studio"}:
        return "google"
    if cleaned == "openrouter":
        return "open_router"
    if cleaned in PUBLIC_TO_FCC_PROVIDER or CUSTOM_ID.fullmatch(cleaned):
        return cleaned
    raise ValueError(f"Provider '{provider}' is not supported by Cove free-only routing")


def fcc_to_public_provider(provider_id: str) -> str:
    return FCC_TO_PUBLIC_PROVIDER.get(provider_id, provider_id)


def public_to_fcc_provider(public_key: str) -> str:
    return PUBLIC_TO_FCC_PROVIDER.get(public_key, public_key)


def is_loopback_base_url(base_url: str | None) -> bool:
    if not base_url or not base_url.strip():
        return False
    try:
        parsed = urlsplit(base_url.strip())
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").strip("[]").lower()
    return host in {"localhost", "127.0.0.1", "::1"}


def sanitize_base_url(base_url: str | None) -> str | None:
    """Return scheme://host[:port]/path without userinfo, query or fragment."""
    if not base_url:
        return None
    try:
        parsed = urlsplit(base_url.strip())
        port = f":{parsed.port}" if parsed.port is not None else ""
    except ValueError:
        return None
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    return urlunsplit((parsed.scheme, f"{host}{port}", parsed.path.rstrip("/"), "", ""))


@dataclass(frozen=True, slots=True)
class RouteEligibility:
    ref: str
    provider_id: str
    public_provider: str
    model_id: str
    supported_provider: bool
    free: bool
    free_basis: str
    configured: bool
    ready: bool
    state: str
    reason: str
    capabilities: dict[str, bool | None] = field(default_factory=dict)
    capability_source: str = "heuristic-unverified"

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.ref,
            "model": self.model_id,
            "name": self.model_id.split("/", 2)[-1] if self.provider_id in GUARDED_RELAY_MODELS else self.model_id,
            "provider": self.public_provider,
            "fccProvider": self.provider_id,
            "free": self.free,
            "freeBasis": self.free_basis,
            "supportedProvider": self.supported_provider,
            "configured": self.configured,
            "ready": self.ready,
            "state": self.state,
            "reason": self.reason,
            "capabilities": self.capabilities,
            "code": bool(self.capabilities.get("code")),
            "codeEnabled": bool(self.capabilities.get("code")),
            "capabilitySource": self.capability_source,
        }


def _non_empty(value: object) -> bool:
    return value is not None and str(value).strip() != ""


def provider_configured(
    settings: Settings,
    fcc_provider_id: str,
    values: dict[str, object] | None = None,
) -> bool:
    """Return configuration presence without exposing any secret values.

    ``values`` maps field/env keys to objects having a ``.value`` attribute (FCC's
    ConfigValueState) or plain strings.
    """
    descriptor = PROVIDER_CATALOG.get(fcc_provider_id)
    if descriptor is not None:
        ps = settings.providers.get(fcc_provider_id)
        if ps is None:
            return False
        if descriptor.credential_env is not None:
            if not ps.api_keys or not any(
                k.get_secret_value().strip() for k in ps.api_keys
            ):
                return False
        for option in descriptor.options:
            if option.required and not (ps.options.get(option.name) or "").strip():
                return False
        if descriptor.local and not is_loopback_base_url(
            ps.base_url or descriptor.default_base_url
        ):
            return False
        return True
    custom = settings.custom_provider(fcc_provider_id)
    if custom is not None:
        return True
    return False


def model_capabilities(
    fcc_provider_id: str,
    model_id: str,
    cached_input_modalities: frozenset[ModelInputModality] | None = None,
) -> tuple[dict[str, bool | None], str]:
    low = model_id.casefold()
    non_chat = any(h in low for h in _NON_CHAT_HINTS)
    if cached_input_modalities is not None:
        vision: bool | None = ModelInputModality.IMAGE in cached_input_modalities
        source = "fcc-model-metadata"
    else:
        vision = True if any(h in low for h in _VISION_HINTS) else None
        source = "model-name-hint-unverified"
    code = not non_chat and (
        fcc_provider_id in SUPPORTED_FCC_PROVIDER_IDS
        or (fcc_provider_id.startswith("custom_") and fcc_provider_id != "custom_")
    )
    file_cap: bool | None = (
        True if any(h in low for h in _FILE_HINTS) and not non_chat else None
    )
    return (
        {"chat": not non_chat, "code": code, "image": vision, "file": file_cap},
        source,
    )


SUPPORTED_FCC_PROVIDER_IDS = frozenset(PUBLIC_TO_FCC_PROVIDER.values())

# Dot staging: exact free models through existing guarded local FCC relay.
GUARDED_RELAY_MODELS = {'custom_11111111111111111111111111111111': ['anthropic/custom_03abba3e74c7417d9cf483b0a80b005a/gemini-3.1-flash-lite', 'anthropic/custom_03abba3e74c7417d9cf483b0a80b005a/gemini-3.5-flash-lite', 'anthropic/custom_03abba3e74c7417d9cf483b0a80b005a/gemini-3-flash-preview', 'anthropic/custom_03abba3e74c7417d9cf483b0a80b005a/gemini-4-hydrogen', 'anthropic/custom_03abba3e74c7417d9cf483b0a80b005a/gemini-helium'], 'custom_22222222222222222222222222222222': ['anthropic/custom_0219474f1dc745da8fdbb022fb572f50/@cf/google/gemma-4-26b-a4b-it', 'anthropic/custom_0219474f1dc745da8fdbb022fb572f50/@cf/openai/gpt-oss-120b', 'anthropic/custom_0219474f1dc745da8fdbb022fb572f50/@cf/openai/gpt-oss-20b', 'anthropic/custom_0219474f1dc745da8fdbb022fb572f50/@cf/qwen/qwen3.8-27b', 'anthropic/custom_0219474f1dc745da8fdbb022fb572f50/@cf/zai-org/glm-4.7-flash'], 'custom_33333333333333333333333333333333': ['anthropic/custom_aaca341aaa1d40aaaa93d72fae29e366/google/gemma-4-26b-a4b-it:free', 'anthropic/custom_aaca341aaa1d40aaaa93d72fae29e366/nvidia/nemotron-3-ultra-550b-a55b:free', 'anthropic/custom_aaca341aaa1d40aaaa93d72fae29e366/nvidia/nemotron-3.5-lightning:free', 'anthropic/custom_aaca341aaa1d40aaaa93d72fae29e366/particle-ai/particle-1:free', 'anthropic/custom_aaca341aaa1d40aaaa93d72fae29e366/recursive/flint-v1.1:free']}
PROVIDER_LABELS.update({'custom_11111111111111111111111111111111': 'Google AI Studio (guarded free)', 'custom_22222222222222222222222222222222': 'Cloudflare Workers AI (guarded free)', 'custom_33333333333333333333333333333333': 'OpenRouter (guarded free)'})



# Private 4274 testing release. Never broaden admission from provider flags alone.
TESTED_4274 = frozenset({
    "gemini/gemini-3.5-flash-lite",
    "gemini/gemini-4-hydrogen",
    "cloudflare/@cf/openai/gpt-oss-120b",
})


# Candidate allowlist, verified 2026-12-26 against the connected provider catalogs,
# Google's free input/output pricing and Cloudflare's Workers Free plan plus absence
# of paid-plan requirements. These are NOT grandfathered routes: live pass + Add
# is still mandatory. Keep distinct from TESTED_4274 and never admit paid routes.
FREE_TIER_CANDIDATES_4274 = frozenset({
    "gemini/gemini-2.5-flash-lite",
    "gemini/gemini-3-flash-preview",
    "gemini/gemini-3.1-flash-lite",
    "gemini/gemini-3.5-flash-lite",
    "gemini/gemini-3.6-flash",
    "gemini/gemini-3.8-flash",
    "gemini/gemini-4-hydrogen",
    "gemini/gemini-helium",
    "cloudflare/@cf/aisingapore/gemma-sea-lion-v4-27b-it",
    "cloudflare/@cf/cloudflare/clairic",
    "cloudflare/@cf/cloudflare/clairic-flash",
    "cloudflare/@cf/cloudflare/clef",
    "cloudflare/@cf/cloudflare/clef-2",
    "cloudflare/@cf/cloudflare/clef-flash",
    "cloudflare/@cf/cloudflare/clef-omni",
    "cloudflare/@cf/google/gemma-4-26b-a4b-it",
    "cloudflare/@cf/ibm-granite/granite-4.0-h-micro",
    "cloudflare/@cf/meta/llama-3.2-11b-vision-instruct",
    "cloudflare/@cf/meta/llama-3.3-70b-instruct-fp8-fast",
    "cloudflare/@cf/meta/llama-4-scout-17b-16e-instruct",
    "cloudflare/@cf/mistralai/mistral-small-3.1-24b-instruct",
    "cloudflare/@cf/openai/gpt-oss-120b",
    "cloudflare/@cf/openai/gpt-oss-20b",
    "cloudflare/@cf/qwen/qwen2.5-coder-32b-instruct",
    "cloudflare/@cf/qwen/qwen3.8-27b",
    "cloudflare/@cf/swiss-ai/apertus-v1.5-8b",
    "cloudflare/@cf/utter-project/eurollm-9b-it",
    "cloudflare/@cf/zai-org/glm-4.7-flash",
})


# Preserve the four already deployed testing routes; newly discovered routes require
# an exact successful live chat test and explicit profile addition.
EXISTING_4274_ROUTES = TESTED_4274 | {"llamacpp/qwen3-4b-q4km"}
TEST_PROBE_REF: ContextVar[str | None] = ContextVar("cove_internal_test_probe_ref", default=None)


def live_chat_passed(ref: str, store) -> bool:
    test = store.test_results(ref).get("chat", {})
    if not (
        test.get("status") == "passed"
        and test.get("passed") is True
        and test.get("source") == "live"
        and test.get("model") == ref
        and test.get("requested_model") == "cove:model:" + ref
    ):
        return False
    # A changed provider connection requires a fresh test.
    provider = fcc_to_public_provider(ref.partition("/")[0])
    connected = store.provider_state(provider).get("connected_at")
    if connected:
        try:
            if datetime.fromisoformat(test["tested_at"]) < datetime.fromisoformat(connected):
                return False
        except (KeyError, TypeError, ValueError):
            return False
    return True


def normally_admitted(ref: str, store) -> bool:
    provider = fcc_to_public_provider(ref.partition("/")[0])
    return (ref in EXISTING_4274_ROUTES and not store.provider_state(provider).get("requires_reapproval")) or (
        live_chat_passed(ref, store) and ref in store.profiles()
    )


def openrouter_catalog_for(settings: Settings, store) -> dict[str, bool]:
    """Admit only a confirmed native OpenRouter connection to its official endpoint."""
    ps = settings.providers.get("open_router")
    if ps is None or not provider_configured(settings, "open_router"):
        return {}
    if store.provider_state("open_router").get("disconnected") or not store.provider_state("open_router").get("free_confirmed"):
        return {}
    base = str(ps.base_url or OFFICIAL_BASE_URL).rstrip("/")
    if base != OFFICIAL_BASE_URL or getattr(ps, "proxy", None):
        return {}
    return verified_openrouter_models()


def kilo_catalog_for(settings: Settings, store) -> dict[str, bool]:
    ps = settings.providers.get("kilo")
    if ps is None or not provider_configured(settings, "kilo"):
        return {}
    flags = store.provider_state("kilo")
    if flags.get("disconnected") or not flags.get("free_confirmed") or not flags.get("no_paid_fallback_confirmed"):
        return {}
    if str(ps.base_url or KILO_BASE).rstrip("/") != KILO_BASE or ps.proxy:
        return {}
    return verified_kilo_models()


def routeway_catalog_for(settings: Settings, store) -> dict[str, bool]:
    ps = settings.providers.get("routeway")
    flags = store.provider_state("routeway")
    if ps is None or not provider_configured(settings, "routeway") or flags.get("disconnected") or not flags.get("free_confirmed") or not flags.get("no_paid_fallback_confirmed"):
        return {}
    if str(ps.base_url or ROUTEWAY_BASE).rstrip("/") != ROUTEWAY_BASE or ps.proxy:
        return {}
    return verified_routeway_models()


def batch_credential_current(settings: Settings, provider: str, flags) -> bool:
    """Require the exact owner-attested credential and official direct endpoint."""
    requirement = BATCH_CREDENTIAL_KINDS.get(provider)
    ps = settings.providers.get(provider)
    desc = PROVIDER_CATALOG.get(provider)
    return bool(
        requirement and ps and desc and flags.get("free_confirmed") is True
        and flags.get("no_paid_fallback_confirmed") is True
        and flags.get("free_credential_kind") == requirement[0]
        and not flags.get("deleted") and not flags.get("pending_restart")
        and str(ps.base_url or desc.default_base_url).rstrip("/") == str(desc.default_base_url).rstrip("/")
        and not ps.proxy
        and credential_binding_matches(ps.api_keys, flags.get("credential_binding"))
    )


def clod_catalog_for(settings: Settings, store) -> dict[str, bool]:
    flags = store.provider_state("clod")
    if "clod" in UNVERIFIED_PLANS or flags.get("disconnected") or not batch_credential_current(settings, "clod", flags):
        return {}
    return verified_clod_models()


def evaluate_route(
    settings: Settings,
    ref: str,
    *,
    store,
    values: dict[str, object] | None = None,
) -> RouteEligibility:
    """Evaluate whether ``provider/model`` is an eligible free Cove route."""
    provider_id, sep, model_id = ref.partition("/")
    public_provider = fcc_to_public_provider(provider_id)
    custom_def = settings.custom_provider(provider_id) if sep else None
    raw_relay_url = os.environ.get("COVE_GUARDED_RELAY_BASE_URL", "").strip().rstrip("/")
    live_enabled = os.environ.get("COVE_LIVE_PROVIDERS", "false").strip().lower() == "true"
    # Never implicitly trust the occupied default relay port (8082) outside explicit live mode.
    expected_relay_url = raw_relay_url or ("http://127.0.0.1:8082/v1" if live_enabled else "")
    is_custom_local = (
        bool(expected_relay_url)
        and custom_def is not None
        and provider_id.startswith("custom_")
        and provider_id != "custom_"
        and bool(getattr(custom_def, "base_url", None))
        and provider_id in GUARDED_RELAY_MODELS
        and model_id in GUARDED_RELAY_MODELS[provider_id]
        and is_loopback_base_url(str(custom_def.base_url))
        and str(custom_def.base_url).rstrip("/") == expected_relay_url
    )
    is_custom_local = is_custom_local or (custom_def is not None and admitted_account(custom_def, store.provider_state(provider_id), model_id))
    supported = (provider_id in PUBLIC_TO_FCC_PROVIDER.values()) or is_custom_local
    if not sep or not model_id.strip() or not supported:
        return RouteEligibility(
            ref=ref,
            provider_id=provider_id,
            public_provider=public_provider,
            model_id=model_id,
            supported_provider=False,
            free=False,
            free_basis="none",
            configured=False,
            ready=False,
            state="unsupported_provider" if not supported else "ineligible",
            reason=(
                "Provider is not in Cove's reviewed free-only supported set."
            ),
        )

    capabilities, cap_source = model_capabilities(provider_id, model_id)
    configured = provider_configured(settings, provider_id, values)
    provider_state = store.provider_state(public_provider if not is_custom_local else provider_id)

    free = False
    free_basis = "none"
    reason = ""
    if provider_state.get("disconnected"):
        reason = "Provider is disconnected. Reconnect to use it."
    elif provider_id == "kilo":
        verified = kilo_catalog_for(settings, store)
        if model_id in verified:
            free, free_basis = True, "kilo-live-zero-price-exact-model"
            capabilities["code"] = capabilities["code"] and verified[model_id]
            cap_source = "kilo-live-model-metadata"
        else:
            reason = "Kilo requires a confirmed free account and a current exact zero-price text model."
    elif provider_id == "routeway":
        verified = routeway_catalog_for(settings, store)
        if model_id in verified:
            free, free_basis = True, "routeway-live-zero-price-free-variant"
            capabilities["code"] = capabilities["code"] and verified[model_id]
            cap_source = "routeway-live-model-metadata"
        else:
            reason = "Routeway requires an official confirmed-free connection and an exact zero-price text model."
    elif provider_id in UNVERIFIED_PLANS:
        free, free_basis, reason = False, "none", UNVERIFIED_PLANS[provider_id]
        capabilities = {name: False for name in capabilities}
    elif provider_id == "clod":
        verified = clod_catalog_for(settings, store)
        if model_id in verified:
            free, free_basis = True, "clod-free-allowance-sandbox-owner-confirmed"
            capabilities["code"] = capabilities["code"] and verified[model_id]
            # This reviewed integration is text-only; do not advertise paid media.
            capabilities["image"] = capabilities["file"] = False
            cap_source = "clod-live-free-text-catalog"
        else:
            reason = "CLoD requires a confirmed dedicated zero-dollar sandbox key and a current allowance-eligible text model."
    elif provider_id in ADDITIONAL_FIXED_MODELS:
        ps = settings.providers.get(provider_id)
        desc = PROVIDER_CATALOG[provider_id]
        if (ps is not None and provider_state.get("free_confirmed")
            and provider_state.get("no_paid_fallback_confirmed")
            and str(ps.base_url or desc.default_base_url).rstrip("/") == str(desc.default_base_url).rstrip("/")
            and not ps.proxy and model_id in ADDITIONAL_FIXED_MODELS[provider_id]
            and (provider_id not in BATCH_CREDENTIAL_KINDS or batch_credential_current(settings, provider_id, provider_state))):
            free, free_basis = True, provider_id + "-documented-free-plan-user-confirmed"
            if provider_id in BATCH_CREDENTIAL_KINDS:
                # Candidate text/Chat support only until live capability probes.
                capabilities["image"] = capabilities["file"] = False
        else:
            reason = "Requires official endpoint, confirmed billing-disabled free account and a documented free chat model."
    elif provider_id == "open_router":
        verified = openrouter_catalog_for(settings, store) if model_id.endswith(":free") else {}
        if model_id in verified:
            free, free_basis = True, "openrouter-live-zero-price-free-variant"
            capabilities["code"] = capabilities["code"] and verified[model_id]
            cap_source = "openrouter-live-model-metadata"
        else:
            reason = "OpenRouter requires an official confirmed free connection and a current zero-price :free text model."
    elif provider_id == "gemini":
        if bool(provider_state.get("free_confirmed")):
            free, free_basis = True, "google-ai-studio-free-tier-user-confirmed"
        else:
            reason = "Confirm a free-tier Google AI Studio account before routing."
    elif provider_id == "cloudflare":
        if bool(provider_state.get("free_confirmed")) and model_id.startswith("@cf/"):
            free, free_basis = True, "cloudflare-free-allocation-user-confirmed"
        else:
            reason = (
                "Confirm free allocation and select a '@cf/' Workers AI model."
            )
    else:
        # Local OpenAI-compatible providers: only explicitly enabled loopback URLs.
        base_val = (
            settings.providers[provider_id].base_url
            if provider_id in settings.providers
            else None
        )
        if is_custom_local and custom_def is not None:
            base_val = custom_def.base_url or base_val
        default_base = (
            PROVIDER_CATALOG[provider_id].default_base_url
            if provider_id in PROVIDER_CATALOG
            else None
        )
        effective_base = str(base_val or default_base or "")
        local_enabled = bool(provider_state.get("local_enabled"))
        if not is_loopback_base_url(effective_base):
            reason = f"Local provider base URL must be loopback (got {sanitize_base_url(effective_base) or 'invalid'}); non-loopback endpoints are rejected."
        elif not local_enabled:
            reason = "Local provider must be explicitly connected/enabled in Cove."
        else:
            configured = configured and provider_configured(settings, provider_id)
            free = True
            free_basis = "existing-guarded-free-provider-relay" if is_custom_local else "local-loopback-openai-compatible"

    if provider_id in {"gemini", "cloudflare"} and free:
        ps = settings.providers.get(provider_id)
        official = PROVIDER_CATALOG[provider_id].default_base_url
        if ps is None or getattr(ps, "proxy", None) or str(ps.base_url or official).rstrip("/") != str(official).rstrip("/"):
            free, free_basis, reason = False, "none", "Official direct endpoint required."
    if provider_id not in {"llamacpp", "open_router", "kilo", "routeway", "clod", *ADDITIONAL_FIXED_MODELS} and ref not in FREE_TIER_CANDIDATES_4274:
        free, free_basis = False, "none"
        reason = "Outside the verified 4274 free-tier candidate list."

    if not reason and free and not configured:
        reason = "Provider credentials/configuration are not present."
    elif not reason and free and configured:
        reason = "Free route ready." if capabilities["chat"] else "Model does not accept chat."

    ready = free and configured and bool(capabilities["chat"])
    if provider_state.get("disconnected"):
        state = "disconnected"
        configured = False
        ready = False
        reason = "Provider is disconnected. Reconnect to use it."
    elif not free:
        state = "ineligible"
    elif not configured:
        state = "unconfigured"
    elif ready:
        if TEST_PROBE_REF.get() == ref or normally_admitted(ref, store):
            state = "ready"
        else:
            ready = False
            state = "awaiting_add" if live_chat_passed(ref, store) else "test_required"
            reason = ("Passed live chat test. Add to profiles to use this model."
                      if state == "awaiting_add" else "A successful live chat test is required before adding this model.")
    else:
        state = "ineligible"

    return RouteEligibility(
        ref=ref,
        provider_id=provider_id,
        public_provider=public_provider if not is_custom_local else provider_id,
        model_id=model_id,
        supported_provider=True,
        free=free,
        free_basis=free_basis,
        configured=configured,
        ready=ready,
        state=state,
        reason=reason,
        capabilities=capabilities,
        capability_source=cap_source,
    )


def check_engine_model(
    engine: str,
    eligibility: RouteEligibility,
) -> tuple[bool, str, str]:
    """Validate explicit engine-model pairing; never substitutes either one."""
    if engine not in SUPPORTED_ENGINES:
        allowed = ", ".join(sorted(SUPPORTED_ENGINES))
        return False, "UNSUPPORTED_ENGINE", f"Engine '{engine}' is not one of {allowed}."
    if not eligibility.supported_provider:
        return False, "UNSUPPORTED_PROVIDER", eligibility.reason
    if not eligibility.free:
        return False, "MODEL_NOT_FREE", eligibility.reason or "Model is not verified free."
    if not eligibility.configured:
        return False, "PROVIDER_NOT_CONFIGURED", eligibility.reason
    if not eligibility.capabilities.get("chat"):
        return False, "MODEL_CHAT_UNSUPPORTED", "Model is not a chat model."
    if not eligibility.ready:
        return False, "MODEL_APPROVAL_REQUIRED", eligibility.reason
    if engine in {"claude", "codex", "opencode", "antigravity"} and not eligibility.capabilities.get("code"):
        return (
            False,
            "ENGINE_MODEL_UNSUPPORTED",
            f"Model '{eligibility.model_id}' is not marked tool/code capable for the {engine} engine.",
        )
    if engine == "antigravity":
        leaf = eligibility.model_id.rsplit("/", 1)[-1]
        is_google = (eligibility.provider_id == "gemini"
            or (eligibility.provider_id == "custom_11111111111111111111111111111111"
                and eligibility.model_id in GUARDED_RELAY_MODELS.get(eligibility.provider_id, []))
            or (eligibility.provider_id.startswith("custom_") and eligibility.model_id == "gemini-4-hydrogen"
                and eligibility.free_basis == "existing-guarded-free-provider-relay"))
        if leaf != "gemini-4-hydrogen" or not is_google:
            return False, "ENGINE_MODEL_UNSUPPORTED", "Antigravity currently supports the verified free Google Gemini 4 Hydrogen route only."
    return True, "OK", "Engine/model pair accepted."
