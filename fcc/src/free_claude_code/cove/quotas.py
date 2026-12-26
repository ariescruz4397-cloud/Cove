"""Honest quota reporting backed by provider-reported values only.

Never estimates limits or reset times. Explicitly reports 'dashboard-only',
'unsupported', 'disconnected' or 'unknown' where a provider has no readable meter.
"""

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import math
from email.utils import parsedate_to_datetime
import re
from typing import Any

from free_claude_code.config.settings import Settings
from free_claude_code.cove.policy import (
    LOCAL_PROVIDERS,
    GUARDED_RELAY_MODELS,
    PROVIDER_LABELS,
    REMOTE_PROVIDERS,
    provider_configured,
    public_to_fcc_provider,
)
from free_claude_code.cove.store import CoveStore, utc_now_iso
from .guarded_accounts import GUARDS
from .free_provider_directory import BATCH_CREDENTIAL_KINDS

HttpClientFactory = Callable[[], Any]


def _to_number(raw: str | None) -> int | float | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        value = float(text)
        return int(value) if value.is_integer() else value
    except ValueError:
        return None


def _absolute_reset(headers: Mapping[str, str]) -> str | None:
    """Only compute resetAt from an explicit absolute timestamp header."""
    lower = {k.lower(): v for k, v in headers.items()}
    raw = lower.get("x-ratelimit-reset") or lower.get("x-rate-limit-reset")
    if raw:
        try:
            epoch = float(raw.strip())
            if epoch > 1_000_000_000:  # epoch seconds, not relative seconds
                return datetime.fromtimestamp(epoch, tz=UTC).isoformat()
        except ValueError:
            pass
        try:
            dt = parsedate_to_datetime(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC).isoformat()
        except (TypeError, ValueError):
            return None
    return None


def parse_rate_headers(
    provider: str, headers: Mapping[str, str], model: str | None = None
) -> dict[str, Any]:
    """Extract RPM/TPM/RPD values verbatim from real provider response headers."""
    lower = {str(k).lower(): str(v) for k, v in headers.items()}

    def pick(*names: str) -> str | None:
        for n in names:
            if n in lower:
                return lower[n]
        return None

    rpm_limit = _to_number(pick("x-ratelimit-limit-requests", "x-rate-limit-limit-requests"))
    rpm_remaining = _to_number(
        pick("x-ratelimit-remaining-requests", "x-rate-limit-remaining-requests")
    )
    tpm_limit = _to_number(pick("x-ratelimit-limit-tokens", "x-rate-limit-limit-tokens"))
    tpm_remaining = _to_number(
        pick("x-ratelimit-remaining-tokens", "x-rate-limit-remaining-tokens")
    )
    rpd_limit = _to_number(
        pick("x-ratelimit-limit-requests-day", "x-daily-ratelimit-limit-requests", "x-ratelimit-limit-rpd")
    )
    rpd_remaining = _to_number(
        pick("x-ratelimit-remaining-requests-day", "x-daily-ratelimit-remaining-requests", "x-ratelimit-remaining-rpd")
    )
    # No documented generic time window for the reviewed batch.
    if provider in BATCH_CREDENTIAL_KINDS:
        rpm_limit = rpm_remaining = tpm_limit = tpm_remaining = None
    # Groq uses its generic requests headers for the daily window, not RPM.
    if provider == "groq":
        rpd_limit, rpd_remaining = rpm_limit, rpm_remaining
        rpm_limit = rpm_remaining = None
    reset_after = pick(
        "x-ratelimit-reset-requests",
        "x-ratelimit-reset-tokens",
        "retry-after",
    )
    retry_after = _to_number(pick("retry-after"))

    has_any = any(
        v is not None for v in (rpm_limit, rpm_remaining, tpm_limit, tpm_remaining, rpd_limit, rpd_remaining)
    )
    return {
        "present": has_any,
        "rpm": (
            {
                "limit": rpm_limit,
                "remaining": rpm_remaining,
                "resetAfter": pick("x-ratelimit-reset-requests"),
            }
            if (rpm_limit is not None or rpm_remaining is not None)
            else None
        ),
        "tpm": (
            {
                "limit": tpm_limit,
                "remaining": tpm_remaining,
                "resetAfter": pick("x-ratelimit-reset-tokens"),
            }
            if (tpm_limit is not None or tpm_remaining is not None)
            else None
        ),
        "rpd": (
            {"limit": rpd_limit, "remaining": rpd_remaining}
            if (rpd_limit is not None or rpd_remaining is not None)
            else None
        ),
        "resetAt": _absolute_reset(lower),
        "retryAfterSeconds": retry_after,
        "resetRaw": reset_after,
        "unit": "requests",
        "provider": provider,
        "model": model,
    }


def configured_readings_path() -> Path | None:
    """Return the explicitly configured quota readings path, or None.

    Avoids silently reading another deployment's file in isolated staging instances.
    """
    raw = os.environ.get("COVE_QUOTA_READINGS_PATH", "").strip()
    return Path(raw) if raw else None


READINGS_PATH = configured_readings_path()


def numeric_quota(used, limit, remaining=None):
    def number(value):
        return type(value) in (int,float) and math.isfinite(value) and 0 <= value <= 10**15
    if not number(used) or not number(limit) or limit <= 0:
        return None
    expected=max(0,limit-used)
    if remaining is not None and (not number(remaining) or abs(remaining-expected)>max(1e-6,limit*1e-9)):
        return None
    return {"used":used,"limit":limit,"remaining":expected}

def read_published_quota(provider, path=None):
    target = path if path is not None else configured_readings_path()
    if target is None:
        return None
    try:
        if not target.is_file() or target.is_symlink() or target.stat().st_size > 131072:
            return None
        root=json.loads(target.read_text(encoding="utf-8"))
        record=root.get(provider)
        if not isinstance(record,dict) or record.get("source") not in ("openrouter-key-daily","cloudflare-workers-ai-analytics"):
            return None
        stamp=datetime.fromisoformat(record.get("fetchedAt","").replace("Z","+00:00"))
        age=(datetime.now(UTC)-stamp).total_seconds()
        if age < -60 or age > 86400:
            return None
        nums=numeric_quota(record.get("used"),record.get("limit"),record.get("remaining"))
        unit=record.get("unit")
        if nums is None or unit not in ("requests/day","neurons/day"):
            return None
        reset_at = record.get("resetAt")
        reset_passed = False
        if isinstance(reset_at, str) and reset_at.strip():
            try:
                reset_passed = datetime.fromisoformat(reset_at.replace("Z", "+00:00")) <= datetime.now(UTC)
            except ValueError:
                reset_passed = False
        return {**nums,"unit":unit,"source":record["source"],"fetchedAt":stamp.isoformat(),"resetAt":reset_at,
                "stale":bool(age>600 or reset_passed),"kind":"provider_meter","availability":"reported"}
    except (OSError,ValueError,TypeError,AttributeError):
        return None

def openrouter_daily_counter(data):
    """Return only the provider-reported free request quota, not spending credits."""
    if not isinstance(data, dict) or data.get("is_free_tier") is not True or type(data.get("limit")) not in (int, float) or data.get("limit") != 0:
        return None
    q = data.get("free_model_daily_requests")
    if not isinstance(q, dict):
        return None
    used, limit, remaining = (q.get(k) for k in ("used", "limit", "remaining"))
    if any(type(v) is not int or v < 0 for v in (used, limit, remaining)) or limit <= 0 or remaining != max(0, limit-used):
        return None
    return {"used": used, "limit": limit, "remaining": remaining}


class QuotaCollector:
    """Combines observed response headers and explicit provider quota endpoints."""

    def __init__(self) -> None:
        self._observed: dict[str, dict[str, Any]] = {}
        self._openrouter_key_info: dict[str, Any] | None = None
        self._generation = 0

    def clear_provider(self, public_provider: str) -> None:
        self._observed.pop(public_provider, None)
        if public_provider == "open_router":
            self._generation += 1
            self._openrouter_key_info = None

    def record_headers(
        self, public_provider: str, headers: Mapping[str, str], model: str | None = None
    ) -> None:
        parsed = parse_rate_headers(public_provider, headers, model)
        if parsed["present"]:
            parsed["observed_at"] = utc_now_iso()
            self._observed[public_provider] = parsed

    async def refresh_openrouter_key(
        self,
        settings: Settings,
        *,
        live_allowed: bool,
        client_factory: HttpClientFactory | None = None,
    ) -> dict[str, Any]:
        """Fetch OpenRouter's official /api/v1/key meter (only in live mode)."""
        self._generation += 1
        generation = self._generation
        self._openrouter_key_info = None  # No stale read after a failed refresh.
        if not live_allowed:
            return {
                "updated": False,
                "reason": "Live provider calls are disabled in this environment.",
            }
        ps = settings.providers.get("open_router")
        key = ps.api_keys[0].get_secret_value() if ps is not None and len(ps.api_keys) else None
        if not key:
            return {"updated": False, "reason": "OpenRouter is not configured."}
        import httpx

        base_url = (ps.base_url or "https://openrouter.ai/api/v1").rstrip("/")
        if base_url != "https://openrouter.ai/api/v1" or getattr(ps, "proxy", None):
            return {"updated": False, "reason": "Only the official OpenRouter key endpoint is supported."}
        close_client = False
        if client_factory is not None:
            client = client_factory()
        else:
            client = httpx.AsyncClient(timeout=10.0, follow_redirects=False, trust_env=False)
            close_client = True
        try:
            resp = await client.get(
                f"{base_url}/key", headers={"Authorization": f"Bearer {key}"}
            )
            if resp.status_code != 200:
                return {
                    "updated": False,
                    "reason": f"OpenRouter /key returned HTTP {resp.status_code}.",
                }
            if generation != self._generation:
                return {"updated": False, "reason": "Connection or sample changed."}
            data = resp.json().get("data", {})
            if not isinstance(data, dict):
                return {"updated": False, "reason": "Invalid OpenRouter response."}
            rate_limit = data.get("rate_limit") if isinstance(data, dict) else None
            self._openrouter_key_info = {
                "limit": data.get("limit"),
                "usage": data.get("usage"),
                "limit_remaining": data.get("limit_remaining"),
                "is_free_tier": data.get("is_free_tier"),
                "rate_limit": rate_limit,
                "daily": openrouter_daily_counter(data),
                "fetched_at": utc_now_iso(),
            }
            return {"updated": True, "fetched_at": self._openrouter_key_info["fetched_at"]}
        except Exception as exc:
            return {"updated": False, "reason": f"Quota fetch failed ({type(exc).__name__})."}
        finally:
            if close_client:
                await client.aclose()

    def build(
        self,
        settings: Settings,
        values: dict[str, object] | None,
        store: CoveStore,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        now = utc_now_iso()
        local_keys = sorted(
            key
            for key in (LOCAL_PROVIDERS | {
                k for k in store.snapshot()["providers"] if k not in REMOTE_PROVIDERS
            })
        )

        for public_key in (*sorted(REMOTE_PROVIDERS), *local_keys):
            if public_key.startswith("custom_") and store.provider_state(public_key).get("deleted"):
                continue
            fcc_id = public_to_fcc_provider(public_key)
            configured = provider_configured(settings, fcc_id, values)
            provider_flags = store.provider_state(public_key)
            if provider_flags.get("disconnected") or (public_key in LOCAL_PROVIDERS and not provider_flags.get("local_enabled")):
                configured = False

            label = provider_flags.get("account_label") if provider_flags.get("guarded_account_family") in GUARDS else PROVIDER_LABELS.get(public_key, public_key)
            base_item: dict[str, Any] = {
                "provider": public_key,
                "label": label,
                "model": None,
                "used": None,
                "limit": None,
                "unit": None,
                "counters": {},
                "resetAt": None,
                "fetchedAt": now,
                "source": "none",
            }

            if not configured:
                items.append({
                    **base_item,
                    "kind": "disconnected",
                    "availability": "unknown",
                    "detail": "Provider is not configured. No quota data available.",
                })
                continue

            if public_key in LOCAL_PROVIDERS:
                items.append({
                    **base_item,
                    "kind": "unsupported",
                    "availability": "unsupported",
                    "source": "local-policy",
                    "detail": "Local loopback inference has no provider quota meter. Worker concurrency is bounded locally; nothing is estimated.",
                })
                continue

            observed = self._observed.get(public_key)
            if public_key == "open_router" and self._openrouter_key_info is not None:
                info = self._openrouter_key_info
                rpm = (info.get("rate_limit") or {}) if isinstance(info.get("rate_limit"), dict) else {}
                daily = info.get("daily")
                items.append({
                    **base_item,
                    "kind": "openrouter" if daily else "unavailable",
                    "availability": "reported" if daily else "unknown",
                    "unit": "requests/day" if daily else None,
                    **(daily or {}),
                    "source": "openrouter-get-/api/v1/key",
                    "scope": "OpenRouter free model requests for this account",
                    "fetchedAt": info.get("fetched_at") or now,
                    "stale": (datetime.now(UTC) - datetime.fromisoformat(info["fetched_at"])).total_seconds() > 600,
                    "counters": {
                        "credit_limit": info.get("limit"),
                        "credit_remaining": info.get("limit_remaining"),
                        "is_free_tier": info.get("is_free_tier"),
                        "rate_limit_requests": rpm.get("requests"),
                        "rate_limit_interval": rpm.get("interval"),
                    },
                    "detail": "Provider-reported free model daily requests; credit balance is separate." if daily else "OpenRouter did not report a valid free-model daily request counter. No quota is estimated.",
                })
                continue

            if public_key in BATCH_CREDENTIAL_KINDS:
                # Never carry observations across a credential change or mistake an
                # account's request ceiling for an available free allowance.
                observed = None
            if observed is not None:
                counters: dict[str, Any] = {}
                for scope in ("rpm", "tpm", "rpd"):
                    block = observed.get(scope)
                    if block is not None:
                        counters[f"{scope}_limit"] = block.get("limit")
                        counters[f"{scope}_remaining"] = block.get("remaining")
                        if block.get("resetAfter") is not None:
                            counters[f"{scope}_reset_after"] = block["resetAfter"]
                first_scope = next((s for s in ("rpm", "rpd", "tpm") if observed.get(s) is not None), None)
                first_block = observed.get(first_scope) if first_scope else None
                items.append({
                    **base_item,
                    "kind": "rate_headers",
                    "availability": "reported",
                    "unit": {"rpm":"requests/minute", "rpd":"requests/day", "tpm":"tokens/minute"}.get(first_scope),
                    "limit": first_block.get("limit") if first_block else None,
                    "used": (
                        (first_block["limit"] - first_block["remaining"])
                        if first_block and first_block.get("limit") is not None and first_block.get("remaining") is not None
                        else None
                    ),
                    "resetAt": observed.get("resetAt"),
                    "observedAt": observed.get("observed_at"),
                    "source": "provider-response-headers",
                    "counters": counters,
                    "detail": (
                        "Snapshot from provider response rate-limit headers (not a running balance; "
                        "RPD shown as unknown when provider omitted a daily header). Reset duration is raw header text."
                    ),
                })
                continue

            published=read_published_quota(public_key)
            if published is not None:
                items.append({**base_item,**published,"detail":"Read-only provider quota snapshot; timestamp shows when last fetched."})
                continue
            if public_key in GUARDED_RELAY_MODELS or provider_flags.get("guarded_account_family") in GUARDS:
                last = next((a for a in store.activity() if str(a.get("model") or "").startswith(public_key + "/") or str(a.get("profile") or "").startswith("cove:model:" + public_key + "/")), None)
                observed_detail = (" Last recorded request: HTTP " + str(last.get("status")) + " at " + str(last.get("time")) + ".") if last else ""
                items.append({**base_item, "kind": "dashboard", "availability": "dashboard-only", "source": "guarded-local-relay", "detail": "A live quota reading has not been published for this account. Use provider dashboard; no numbers are estimated." + observed_detail})
                continue

            if public_key in BATCH_CREDENTIAL_KINDS:
                items.append({
                    **base_item,
                    "kind": "dashboard",
                    "availability": "dashboard-only",
                    "source": "documented-provider-free-policy",
                    "detail": "Account-specific free quota is not verified by this meter. See the dashboard for usage. No free balance or reset is estimated.",
                })
            elif public_key == "google":
                items.append({
                    **base_item,
                    "kind": "dashboard",
                    "availability": "dashboard-only",
                    "source": "google-ai-studio-policy",
                    "detail": "Google AI Studio free-tier RPM/TPM/RPD limits are per-project and dashboard-reported. Not estimated here; response headers will appear after real requests.",
                })
            elif public_key == "cloudflare":
                items.append({
                    **base_item,
                    "kind": "dashboard",
                    "availability": "dashboard-only",
                    "source": "cloudflare-policy",
                    "detail": "Cloudflare Workers AI free allocation usage is reported in the Cloudflare dashboard (GraphQL analytics token not configured). Not estimated here.",
                })
            else:
                items.append({
                    **base_item,
                    "kind": "unavailable",
                    "availability": "unknown",
                    "source": "no-meter",
                    "detail": "No provider-reported meter yet. Refresh direct meters for OpenRouter, or use the provider dashboard. Other headers appear only after real requests.",
                })
        return items
