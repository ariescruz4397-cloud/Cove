"""New accounts use only the existing, fixed loopback free-provider relays."""
from dataclasses import dataclass
from typing import Any
import re
import httpx
from fastapi import HTTPException

@dataclass(frozen=True)
class Guard:
    label: str
    base: str
    models: frozenset[str]

GUARDS = {
    "open_router": Guard("OpenRouter", "http://127.0.0.1:18082/v1", frozenset({
        "nvidia/nemotron-3.5-lightning:free","particle-ai/particle-1:free","recursive/flint-v1.1:free",
        "nvidia/nemotron-3-ultra-550b-a55b:free","google/gemma-4-26b-a4b-it:free"})),
    "google": Guard("Google AI Studio", "http://127.0.0.1:18083/google/v1", frozenset({
        "gemini-helium","gemini-4-hydrogen","gemini-3.5-flash-lite","gemini-3-flash-preview","gemini-3.1-flash-lite"})),
    "cloudflare": Guard("Cloudflare Workers AI", "http://127.0.0.1:18083/cloudflare/v1", frozenset({
        "@cf/google/gemma-4-26b-a4b-it","@cf/qwen/qwen3.8-27b","@cf/zai-org/glm-4.7-flash",
        "@cf/openai/gpt-oss-20b","@cf/openai/gpt-oss-120b"})),
}
CUSTOM_ID = re.compile(r"^custom_[0-9a-f]{32}$")
ALIAS = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9 ._-]{0,39}$")

def validate_account(body: dict[str, Any]) -> tuple[str, str, str, Guard]:
    if set(body)-{"provider","accountLabel","key","freeConfirmed","guardedAccount","existingCloudflareAccount","verifyConnection"}:
        raise HTTPException(422, "Unexpected account field; custom endpoints and routing overrides are not accepted.")
    family = body.get("provider")
    if not isinstance(family,str) or family not in GUARDS:
        raise HTTPException(422, "This provider has no approved free-only relay. Ask for a separate guarded integration.")
    label = body.get("accountLabel")
    key = body.get("key")
    if not isinstance(label,str) or not ALIAS.fullmatch(label.strip()) or label.strip().lower().startswith("custom_"):
        raise HTTPException(422, "Enter an account nickname (1-40 letters, digits, spaces, dots, underscores or hyphens). Do not use email or keys.")
    if not isinstance(key,str) or not 16 <= len(key.strip()) <= 490 or not re.fullmatch(r"[!-~]+",key.strip()):
        raise HTTPException(422, "Enter a valid API key or token.")
    if label.strip() == key.strip() or label.strip().startswith(("sk-or-","AIza","sk-","cf_")):
        raise HTTPException(422,"Use a non-secret account nickname.")
    if family == "open_router" and not key.strip().startswith("sk-or-"):
        raise HTTPException(422, "Enter an OpenRouter API key.")
    if body.get("freeConfirmed") is not True:
        raise HTTPException(422, "Confirm the account is free tier with billing disabled.")
    if family == "cloudflare" and body.get("existingCloudflareAccount") is not True:
        raise HTTPException(422, "Only a token for the existing guarded Workers AI account is supported. New Cloudflare account IDs need a separate reviewed guard.")
    if body.get("verifyConnection") is not True:
        raise HTTPException(422, "Authorize one tiny free-only connection test before saving.")
    return family, label.strip(), key.strip(), GUARDS[family]

def admitted_account(definition, flags: dict, model: str | None = None) -> bool:
    family = flags.get("guarded_account_family")
    if not isinstance(family,str) or family not in GUARDS or definition is None:
        return False
    guard = GUARDS[family]
    mids = flags.get("guarded_account_models")
    if not isinstance(mids,list) or not mids or not all(isinstance(m,str) and m in guard.models for m in mids):
        return False
    return (bool(flags.get("free_confirmed") is True and flags.get("local_enabled") is True)
        and str(definition.base_url).rstrip("/") == guard.base
        and definition.api_format == "openai_chat" and bool(definition.api_keys)
        and (model is None or model in mids and model in definition.model_ids))

async def verify_guarded_account(family: str, key: str, guard: Guard, *, client_factory=None) -> list[str]:
    # No URL is controlled by an API caller. Only fixed, pre-existing guarded
    # loopback services receive the entered key. No redirects or environment proxy.
    try:
        async with (client_factory() if client_factory else httpx.AsyncClient(timeout=25, follow_redirects=False, trust_env=False)) as client:
            response = await client.get(guard.base + "/models")
            if response.status_code != 200:
                raise HTTPException(503, "Guarded free model discovery is unavailable.")
            if len(response.content) > 2_000_000:
                raise HTTPException(503, "Guarded model catalog exceeded size limit.")
            data = response.json().get("data", [])
            allowed = sorted({m["id"] for m in data if isinstance(m,dict) and isinstance(m.get("id"),str) and m["id"] in guard.models})
            if not allowed:
                raise HTTPException(503, "No currently approved free models were returned by the relay.")
            model = next((m for m in allowed if m in ("gemini-3-flash-preview","nvidia/nemotron-3.5-lightning:free","@cf/openai/gpt-oss-20b")),allowed[0])
            result = await client.post(guard.base + "/chat/completions",
                headers={"Authorization":"Bearer "+key},
                json={"model":model,"messages":[{"role":"user","content":"Reply OK."}],"max_tokens":8,"stream":False})
            if result.status_code == 429:
                raise HTTPException(429, "Free quota is temporarily exhausted. No key was saved; retry when the free quota resets.")
            if result.status_code != 200:
                raise HTTPException(422, "The guarded connection test did not succeed. Check the free account and token; no key was saved.")
            if len(result.content)>1_000_000 or not isinstance(result.json().get("choices"),list) or not result.json()["choices"]:
                raise HTTPException(422, "The guarded test did not return a model reply; no key was saved.")
            return allowed
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Guarded service unavailable; no key was saved.") from None
