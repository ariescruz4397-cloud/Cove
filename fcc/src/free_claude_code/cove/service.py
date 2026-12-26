"""Orchestration services backing Cove's authenticated FCC extension routes."""

import asyncio
from collections.abc import Mapping
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any
from uuid import uuid4

from fastapi import HTTPException
from fastapi.responses import Response

from free_claude_code.api.dependencies import resolve_provider
from free_claude_code.api.handlers.chat import ChatHandler
from free_claude_code.api.handlers.gemini import GeminiHandler
from free_claude_code.api.handlers.messages import MessagesHandler
from free_claude_code.api.handlers.responses import ResponsesHandler
from free_claude_code.api.ports import ApiServices
from free_claude_code.api.request_ids import new_request_id
from free_claude_code.api.response_streams import bind_response_lifetime
from free_claude_code.application.errors import (
    ApplicationError,
    ApplicationUnavailableError,
)
from free_claude_code.application.execution import ProviderExecutor
from free_claude_code.application.routing import ProviderModelTarget
from free_claude_code.config.admin.persistence import prepare_admin_update
from free_claude_code.config.admin.custom_providers import CustomProviderMutation
from .guarded_accounts import GUARDS, validate_account, verify_guarded_account, admitted_account
from free_claude_code.config.admin.values import load_config_response
from free_claude_code.config.errors import ConfigConflictError
from free_claude_code.config.loader import ManagedConfigStore
from free_claude_code.config.model_refs import ModelFallback, split_provider_model_ref
from free_claude_code.config.provider_catalog import PROVIDER_CATALOG
from free_claude_code.config.settings import Settings
from free_claude_code.core.failures import ExecutionFailure, FailureKind
from free_claude_code.core.request_outcomes import RequestOutcome, current_request_outcome
from free_claude_code.core.anthropic import MessagesRequest
from free_claude_code.core.chat_completions.request import ChatRequest
from free_claude_code.core.json_types import JsonObject
from free_claude_code.core.gemini import GeminiRequest
from free_claude_code.core.openai_responses import OpenAIResponsesRequest

from .policy import (
    LOCAL_PROVIDERS,
    EXISTING_4274_ROUTES,
    TEST_PROBE_REF,
    live_chat_passed,
    PROVIDER_LABELS,
    REMOTE_PROVIDERS,
    SUPPORTED_ENGINES,
    check_engine_model,
    evaluate_route,
    fcc_to_public_provider,
    is_loopback_base_url,
    normalize_public_provider,
    provider_configured,
    public_to_fcc_provider,
    sanitize_base_url,
)
from .quotas import QuotaCollector
from .free_provider_directory import ADDITIONAL_FIXED_MODELS, BATCH_CREDENTIAL_KINDS, DIRECT_PROVIDER_DETAILS, PROVIDER_RESEARCH
from .free_credential import UNVERIFIED_PLANS, bind_free_credential
from .policy import batch_credential_current, clod_catalog_for, kilo_catalog_for, routeway_catalog_for
from .router import COMBO_PREFIX, MODEL_PREFIX, SUBSCRIPTION_PREFIX, CoveModelRouter, route_kind
from free_claude_code.providers.openai_codex.auth import saved_connection_state
from .security import redact_secrets
from .store import CoveStore, DuplicateJobError, utc_now_iso
from .testing import CAPABILITIES, run_capability_probe

COOLDOWN_SECONDS = 60.0
MAX_COMBO_TARGETS = 32

# Account IDs are hex strings, never arbitrary strings.
_ACCOUNT_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class CoveService:
    """Cove extensions state and gateway orchestration over real FCC services."""

    def __init__(
        self,
        *,
        store_root: Path | None = None,
        live_allowed: bool | None = None,
    ) -> None:
        self.store = CoveStore(store_root)
        self.quotas = QuotaCollector()
        self._revision_key = secrets.token_bytes(32)
        self._cfg_store = ManagedConfigStore()
        self._cfg_initialized = False
        self.live_allowed = (
            os.environ.get("COVE_LIVE_PROVIDERS", "false").strip().lower() == "true"
            if live_allowed is None
            else live_allowed
        )
        self.provider_mode = "live" if self.live_allowed else "fixture"
        self._cooldowns: dict[str, float] = {}
        self._running_targets: set[str] = set()
        self.active_requests = 0
        self.editing_providers = False
        self._tasks: set[asyncio.Task[Any]] = set()
        self._cached_settings: Settings | None = None
        self._subscription_models: set[str] = set()

    @property
    def subscription_enabled(self) -> bool:
        return self.live_allowed and os.environ.get("COVE_SUBSCRIPTION_ENABLED","false").lower()=="true"

    def sync_subscription_models(self, services: ApiServices) -> None:
        self._subscription_models=set()
        if not self.subscription_enabled or saved_connection_state()!="connected":
            return
        try:
            mids=services.requests.cached_model_ids().get("openai",())
            self._subscription_models={f"openai/{m}" for m in mids if isinstance(m,str) and re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}",m)}
        except Exception:
            return

    def subscription_model_allowed(self, ref: str) -> bool:
        return self.subscription_enabled and ref in self._subscription_models and saved_connection_state()=="connected" and not self.is_cooled_down(ref)

    def subscription_rows(self, services: ApiServices) -> list[dict[str,Any]]:
        self.sync_subscription_models(services)
        return [{"id":ref,"model":ref.split("/",1)[1],"name":ref.split("/",1)[1],"profile":SUBSCRIPTION_PREFIX+ref,
            "provider":"openai_subscription","providerLabel":"ChatGPT subscription · manually selected","ready":self.subscription_model_allowed(ref),
            "free":False,"subscription":True,"codeEnabled":True,"code":True} for ref in sorted(self._subscription_models)]

    # ----- Settings & eligibility -----

    @staticmethod
    def settings_of(services: ApiServices) -> Settings:
        return services.requests.current_settings()

    def eligibility_for(self, ref: str, settings: Settings | None = None) -> Any:
        settings = settings or self._fallback_settings()
        return evaluate_route(settings, ref, store=self.store)

    def _fallback_settings(self) -> Settings:
        if self._cached_settings is None:
            raise RuntimeError("CoveService settings have not been bound yet")
        return self._cached_settings

    def _read_cfg_snapshot(self):
        if not self._cfg_initialized:
            self._cfg_store.initialize()
            self._cfg_initialized = True
        return self._cfg_store.read()

    async def _credential_edit_payload(
        self, field_key: str, key: str
    ) -> dict[str, Any]:
        snapshot = await asyncio.to_thread(self._read_cfg_snapshot)
        projection = load_config_response(snapshot, revision_key=self._revision_key)
        rev = None
        for field in projection["fields"]:
            if field["key"] == field_key and isinstance(field["value"], dict):
                rev = field["value"].get("revision")
                break
        return {"revision": rev, "entries": [{"value": key}] if key else []}

    def bind_settings(self, settings: Settings) -> None:
        self._cached_settings = settings

    def cooldown_remaining(self, ref: str) -> int:
        import math
        until = self._cooldowns.get(ref)
        if until is None:
            return 0
        rem = math.ceil(until - time.monotonic())
        if rem <= 0:
            self._cooldowns.pop(ref, None)
            return 0
        return rem

    def _record_cooldown(self, ref: str, seconds: float = COOLDOWN_SECONDS) -> None:
        now = time.monotonic()
        # Lazily prune expired entries so cooldown map stays bounded.
        for key in [k for k, exp in self._cooldowns.items() if exp <= now]:
            self._cooldowns.pop(key, None)
        self._cooldowns[ref] = now + seconds

    def is_cooled_down(self, ref: str) -> bool:
        return self.cooldown_remaining(ref) > 0

    # ----- Catalog & provider state -----

    def _model_ids_for_provider(self, services: ApiServices, fcc_id: str) -> list[str]:
        ids: set[str] = set()
        from .policy import FREE_TIER_CANDIDATES_4274, openrouter_catalog_for
        ids.update(ref.split("/",1)[1] for ref in FREE_TIER_CANDIDATES_4274 if ref.startswith(fcc_id + "/"))
        ids.update(ADDITIONAL_FIXED_MODELS.get(fcc_id, ()))
        if fcc_id == "open_router":
            ids.update(openrouter_catalog_for(self.settings_of(services), self.store))
        if fcc_id == "kilo":
            ids.update(kilo_catalog_for(self.settings_of(services), self.store))
        if fcc_id == "routeway":
            ids.update(routeway_catalog_for(self.settings_of(services), self.store))
        if fcc_id == "clod":
            ids.update(clod_catalog_for(self.settings_of(services), self.store))
        cached_fn = getattr(services.requests, "cached_model_ids", None)
        if callable(cached_fn):
            try:
                cached_map = cached_fn() or {}
                for mid in cached_map.get(fcc_id, ()) or ():
                    ids.add(str(mid))
            except Exception:
                pass
        for ref in self.store.profiles():
            pid, _, mid = ref.partition("/")
            if pid == fcc_id and mid:
                ids.add(mid)
        # Enabled combo members can precede a cache refresh or a manual test.
        # They still go through evaluate_route and the normal free-only checks.
        for combo in self.store.combos().values():
            if combo.get("enabled", True):
                for target in combo.get("targets", []):
                    ref = target.get("model") if isinstance(target, dict) else target
                    pid, _, mid = str(ref or "").partition("/")
                    if pid == fcc_id and mid:
                        ids.add(mid)
        for ref in self.store.test_results():
            pid, _, mid = ref.partition("/")
            if pid == fcc_id and mid:
                ids.add(mid)
        return sorted(ids)

    def free_models_for(
        self, services: ApiServices, public_key: str, settings: Settings | None = None
    ) -> tuple[list[dict[str, Any]], int]:
        settings = settings or self.settings_of(services)
        fcc_id = public_to_fcc_provider(public_key)
        free_items: list[dict[str, Any]] = []
        excluded_nonfree = 0
        for mid in self._model_ids_for_provider(services, fcc_id):
            ref = f"{fcc_id}/{mid}"
            el = evaluate_route(settings, ref, store=self.store)
            if not el.free:
                excluded_nonfree += 1
                continue
            item = el.as_dict()
            item["profile"] = f"model:{ref}"
            item["id"] = ref
            account = self.store.provider_state(fcc_id)
            if account.get("guarded_account_family") in GUARDS:
                item["providerLabel"] = account.get("account_label")
                item["accountLabel"] = account.get("account_label")
            tests = self.store.test_results(ref)
            item["tests"] = {
                cap: tests.get(cap, {"status": "untested", "state": "untested"})
                for cap in CAPABILITIES
            }
            chat_test = tests.get("chat", {})
            item["status"] = chat_test.get("status", "untested")
            if chat_test.get("source") == "fixture" and item["status"] == "passed" and self.provider_mode == "live":
                item["status"] = "fixture_only"
            item["candidateReady"] = bool(el.free and el.configured and el.capabilities.get("chat"))
            item["testable"] = item["candidateReady"]
            grandfathered = ref in EXISTING_4274_ROUTES and not self.store.provider_state(public_key).get("requires_reapproval")
            item["inProfiles"] = ref in self.store.profiles() or grandfathered
            item["registered"] = el.state if item["inProfiles"] else None
            item["canAdd"] = bool(item["candidateReady"] and live_chat_passed(ref, self.store) and not item["registered"])
            item["cooldownSeconds"] = self.cooldown_remaining(ref)
            if item["cooldownSeconds"]:
                item["testable"] = False
                item["canAdd"] = False
                item["state"] = "cooling"
                item["ready"] = False
                item["reason"] = f"Local retry cooldown: {item['cooldownSeconds']} seconds; provider quota reset may differ."
            free_items.append(item)
        free_items.sort(key=lambda m: (not m["ready"], str(m["model"]).casefold()))
        return free_items, excluded_nonfree

    def provider_connections(
        self, services: ApiServices, settings: Settings | None = None
    ) -> list[dict[str, Any]]:
        settings = settings or self.settings_of(services)
        public_keys = [*sorted(REMOTE_PROVIDERS), *sorted(LOCAL_PROVIDERS)]
        extra = [
            k
            for k in self.store.snapshot()["providers"]
            if k not in public_keys and k.startswith("custom_") and not self.store.provider_state(k).get("deleted")
        ]
        connections: list[dict[str, Any]] = []
        for public_key in (*extra, *public_keys):
            fcc_id = public_to_fcc_provider(public_key)
            configured = provider_configured(settings, fcc_id)
            flags = self.store.provider_state(public_key)
            ps = settings.providers.get(fcc_id)
            desc = PROVIDER_CATALOG.get(fcc_id)
            base_url = sanitize_base_url(
                (ps.base_url if ps is not None else None)
                or (desc.default_base_url if desc is not None else None)
            )
            local_enabled = bool(flags.get("local_enabled"))
            free_confirmed = bool(flags.get("free_confirmed"))
            free_models, _ = self.free_models_for(services, public_key, settings)
            ready_models = [m for m in free_models if m["ready"]]

            if public_key in LOCAL_PROVIDERS and configured and local_enabled:
                configured_effective = True
            elif public_key in LOCAL_PROVIDERS:
                configured_effective = False
            else:
                configured_effective = configured

            if flags.get("pending_restart"):
                configured_effective = False
                state = "restart_required"
                reason = "Saved. Restart Cove Router to apply credential changes."
            elif flags.get("disconnected"):
                configured_effective = False
                state = "unconfigured"
                reason = "Provider deleted. Connect again and test models." if flags.get("deleted") else "Disconnected. Saved credentials and model approvals retained."
            elif not configured_effective:
                state = "unconfigured"
                reason = (
                    "Connect a loopback endpoint to enable local inference."
                    if public_key in LOCAL_PROVIDERS
                    else "Provider credentials/configuration not present."
                )
            elif public_key in UNVERIFIED_PLANS:
                state, reason = "unverified", UNVERIFIED_PLANS[public_key]
            elif public_key in BATCH_CREDENTIAL_KINDS and not batch_credential_current(settings, fcc_id, flags):
                state = "unverified"
                reason = "The exact saved credential needs a new free-plan confirmation before any model can be tested."
            elif public_key in REMOTE_PROVIDERS and not free_confirmed:
                state = "unverified"
                reason = "Credentials exist, but free-tier account confirmation is not recorded. Free routing stays disabled until confirmed."
            elif ready_models:
                state = "ready"
                reason = f"{len(ready_models)} free model(s) ready."
            else:
                state = "unverified"
                reason = "Configured, but no ready free models discovered yet. Refresh catalog (in live mode) or verify free model availability."

            prefix = fcc_id + "/"
            affected = [combo for combo in self.store.combos().values()
                        if any(str(t.get("model") if isinstance(t, dict) else t).startswith(prefix)
                               for t in combo.get("targets", []))]
            connections.append({
                "deleteImpact": {
                    "profiles": sum(ref.startswith(prefix) for ref in self.store.profiles()),
                    "combos": len(affected),
                    "disabledCombos": sum(all(str(t.get("model") if isinstance(t, dict) else t).startswith(prefix)
                                                for t in combo.get("targets", [])) for combo in affected),
                },
                "connection": public_key,
                "provider": public_key,
                "fccProvider": fcc_id,
                "name": flags.get("account_label") if flags.get("guarded_account_family") in GUARDS else PROVIDER_LABELS.get(public_key, public_key),
                "onboardedAccount": flags.get("guarded_account_family") in GUARDS,
                "state": state,
                "ready": state == "ready",
                "reason": reason,
                "configured": configured_effective,
                "credentialPresent": configured and not flags.get("deleted"),
                "disconnected": bool(flags.get("disconnected")),
                "deleted": bool(flags.get("deleted")),
                "canDelete": bool(not flags.get("deleted") and (configured_effective or flags.get("disconnected")) and (not public_key.startswith("custom_") or flags.get("guarded_account_family") in GUARDS)),
                "canReconnect": bool(public_key not in UNVERIFIED_PLANS and flags.get("disconnected") and not flags.get("deleted") and not flags.get("pending_restart") and (configured or flags.get("guarded_account_family") in GUARDS)),
                "local": public_key in LOCAL_PROVIDERS,
                "providerDocs": DIRECT_PROVIDER_DETAILS.get(public_key, (None, None))[0],
                "connectionNotice": DIRECT_PROVIDER_DETAILS.get(public_key, (None, None))[1],
                "verificationReason": UNVERIFIED_PLANS.get(public_key),
                "freeCredentialKind": BATCH_CREDENTIAL_KINDS.get(public_key, (None, None))[0],
                "freeCredentialRequirement": BATCH_CREDENTIAL_KINDS.get(public_key, (None, None))[1],
                "freeConfirmed": free_confirmed and public_key not in UNVERIFIED_PLANS,
                "localEnabled": local_enabled,
                "baseUrl": base_url,
                "freeModels": len(free_models),
                "readyModels": len(ready_models),
                "keyExposed": False,
            })
        return connections

    def routing_payload(
        self, services: ApiServices, selected_mode: str = "chat"
    ) -> dict[str, Any]:
        settings = self.settings_of(services)
        self.bind_settings(settings)
        all_models: list[dict[str, Any]] = []
        provider_keys = [*sorted(REMOTE_PROVIDERS), *sorted(LOCAL_PROVIDERS), *sorted(self.store.snapshot()["providers"])]
        for pk in dict.fromkeys(provider_keys):
            models, _ = self.free_models_for(services, pk, settings)
            for item in models:
                item["profile"] = f"model:{item['id']}"
            all_models.extend(models)
        all_models = list({item["id"]: item for item in all_models}.values())
        # Include explicitly added free model profiles even if local provider key was custom.
        seen_ids = {m["id"] for m in all_models}
        for ref, meta in self.store.profiles().items():
            if ref not in seen_ids:
                el = evaluate_route(settings, ref, store=self.store)
                if el.free:
                    item = el.as_dict()
                    item["profile"] = f"model:{ref}"
                    item["registered"] = "ready" if el.ready else el.state
                    item["cooldownSeconds"] = self.cooldown_remaining(ref)
                    if item["cooldownSeconds"]:
                        item.update(ready=False, state="cooling", reason="Local retry cooldown active.")
                    all_models.append(item)

        combos_out: list[dict[str, Any]] = []
        for combo in self.store.combos().values():
            targets_out = []
            for t in combo.get("targets", []):
                ref = str(t.get("model") if isinstance(t, dict) else t)
                el = evaluate_route(settings, ref, store=self.store)
                targets_out.append({
                    "model": ref,
                    "provider": el.public_provider,
                    "state": "cooling" if self.is_cooled_down(ref) else ("ready" if el.ready else el.state),
                    "free": el.free,
                    "cooldownSeconds": self.cooldown_remaining(ref),
                })
            eligible_targets = all(t["free"] or t["state"] == "disconnected" for t in targets_out)
            combos_out.append({
                "ready": bool(combo.get("enabled", True) and eligible_targets and any(t["state"] == "ready" for t in targets_out)),
                "id": combo["id"],
                "name": combo["name"],
                "profile": f"combo:{combo['id']}",
                "strategy": combo.get("strategy", "priority"),
                "fallback": bool(combo.get("fallback", True)),
                "virtual": bool(combo.get("virtual", False)),
                "master": bool(combo.get("master", False)),
                "targets": targets_out,
                "enabled": bool(combo.get("enabled", True)),
            })

        connections = self.provider_connections(services, settings)
        route_cards = [
            {
                "provider": m["provider"],
                "name": m["name"],
                "model": m["model"],
                "profile": m["profile"],
                "state": m["state"],
                "ready": m["ready"],
                "reason": m["reason"],
                "codeEnabled": bool(m["code"]),
                "expiresAt": None,
            }
            for m in all_models
            if m["ready"]
        ]
        selected_profile = self.store.selected(selected_mode) or self.store.selected("chat")
        return {
            "providers": route_cards,
            "connections": connections,
            "models": all_models,
            "subscriptionModels": self.subscription_rows(services),
            "combos": combos_out,
            "selected": {
                "profile": selected_profile,
                "route": self._selected_route_label(selected_profile),
            },
            "freeOnly": True,
        }

    def _selected_route_label(self, profile: str | None) -> str | None:
        if not profile:
            return None
        if profile.startswith("model:"):
            return MODEL_PREFIX + profile[len("model:"):]
        if profile.startswith("combo:"):
            return COMBO_PREFIX + profile[len("combo:"):]
        return profile

    def normalize_route_model(self, model: str, profile: str | None = None) -> str:
        """Convert UI profile names into canonical CoveModelRouter model IDs."""
        value = (profile or model or "").strip()
        if not value:
            raise HTTPException(status_code=400, detail="Model or profile is required")
        if value.startswith("combo:"):
            return COMBO_PREFIX + value[len("combo:"):]
        if value.startswith("model:") and not value.startswith(MODEL_PREFIX):
            return MODEL_PREFIX + value[len("model:"):]
        return value

    # ----- Provider connect / disconnect (no live network validation) -----

    async def _apply_local_config(
        self,
        services: ApiServices,
        updates: dict[str, Any],
        *,
        reason: str,
        custom_provider: CustomProviderMutation | None = None,
    ) -> dict[str, Any]:
        """Persist config via FCC's validated atomic store, without network checks."""
        snapshot = await asyncio.to_thread(self._read_cfg_snapshot)
        active = self.settings_of(services)
        prepared = prepare_admin_update(
            updates,
            snapshot,
            active,
            custom_provider=custom_provider,
            revision_key=self._revision_key,
        )
        if not prepared.valid or prepared.settings is None:
            if custom_provider is not None:
                raise HTTPException(422, "Native FCC rejected the account configuration. No credential was saved.")
            errors = [
                str(e.get("message") if isinstance(e, dict) else e)
                for e in (prepared.errors or [])
            ]
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "CONFIG_VALIDATION_FAILED",
                    "message": "; ".join(redact_secrets(x) for x in errors) or "Configuration rejected by FCC validation.",
                    "errors": [redact_secrets(e) for e in errors],
                    "pendingFields": list(prepared.pending_fields),
                },
            )

        async def commit_cb() -> JsonObject:
            await asyncio.to_thread(
                self._cfg_store.commit, prepared.target_values, prepared.expected
            )
            return prepared.applied_response()

        try:
            if not prepared.pending_fields and hasattr(services.requests, "replace"):
                try:
                    await services.requests.replace(
                        prepared.settings, commit=commit_cb, reason=reason
                    )
                    return {
                        **prepared.applied_response(),
                        "reloaded": True,
                        "restartRequired": False,
                    }
                except ApplicationUnavailableError:
                    # Runtime closed/unstarted (private offline client): persist only.
                    await commit_cb()
                    return {
                        **prepared.applied_response(),
                        "reloaded": False,
                        "restartRequired": True,
                    }
            # FCC marks provider API-key fields as restart/session-scoped. Follow its
            # native semantics: persist atomically and report restartRequired honestly.
            await commit_cb()
            return {
                **prepared.applied_response(),
                "reloaded": False,
                "restartRequired": True,
                "note": (
                    "Saved to FCC managed configuration. FCC requires a gateway restart "
                    "before restart-scoped provider credential fields become active."
                ),
            }
        except ConfigConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "CONFIG_CONFLICT",
                    "message": "FCC configuration changed concurrently; retry the update.",
                },
            ) from None

    async def connect_guarded_account(self, services: ApiServices, body: Mapping[str, Any]) -> dict[str, Any]:
        if not self.live_allowed:
            raise HTTPException(403, "Account setup is unavailable in fixture mode.")
        family, nickname, key, guard = validate_account(dict(body))
        display = f"{guard.label} · {nickname}"
        current = self.settings_of(services)
        if any(x.display_name.casefold() == display.casefold() for x in current.custom_providers):
            raise HTTPException(409, "That provider account nickname already exists.")
        # Do not delegate money decisions to an arbitrary URL. The existing
        # guarded relays enforce exact free pricing/model allowlists per request.
        selected = await verify_guarded_account(family, key, guard)
        mutation = CustomProviderMutation(action="create", values={
            "display_name": display, "base_url": guard.base, "api_format": "openai_chat",
            "api_keys": {"revision": None, "entries": [{"value": key}]}, "model_ids": selected,
        })
        result = await self._apply_local_config(services, {}, reason="cove_add_guarded_account", custom_provider=mutation)
        pid = result.get("custom_provider_id")
        if not isinstance(pid,str) or not pid.startswith("custom_"):
            raise HTTPException(503, "Native FCC did not return an account ID. Check gateway configuration.")
        self.store.set_provider_state(pid, {"guarded_account_family": family,
            "guarded_account_models": selected, "account_label": display, "free_confirmed": True,
            "local_enabled": True, "connected_at": utc_now_iso(), "connection_verified_at": utc_now_iso()})
        for mid in selected:
            self.store.add_profile(f"{pid}/{mid}")
        return {"connection":pid,"provider":pid,"name":display,"total":len(selected),"verified":"guarded live connection passed",
            "restartRequired":bool(result.get("restartRequired")),"restartNote":result.get("note"),"keyExposed":False}

    async def connect_provider(self, services: ApiServices, body: Mapping[str, Any]) -> dict[str, Any]:
        self._provider_change_idle()
        if body.get("guardedAccount") is True:
            return await self.connect_guarded_account(services,body)
        if any(k.startswith("custom_") and not v.get("deleted") for k, v in self.store.snapshot()["providers"].items()):
            raise HTTPException(403, "Managed Cove requires guarded account onboarding; direct provider and arbitrary URL connections are disabled.")
        try:
            public_key = normalize_public_provider(str(body.get("provider") or ""))
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "UNSUPPORTED_COVE_PROVIDER",
                    "message": str(exc),
                },
            ) from None

        fcc_id = public_to_fcc_provider(public_key)
        if fcc_id not in PROVIDER_CATALOG:
            raise HTTPException(422,"Use guarded account onboarding for custom accounts.")
        desc = PROVIDER_CATALOG[fcc_id]
        key = str(body.get("key") or "").strip()
        free_confirmed = body.get("freeConfirmed") is True
        batch_req = BATCH_CREDENTIAL_KINDS.get(public_key)
        if batch_req is not None and (body.get("freeCredentialKind") != batch_req[0] or not key):
            raise HTTPException(400, "Enter the dedicated free credential and confirm its exact provider-specific plan before saving. Existing credentials cannot be silently re-attested.")
        if batch_req is not None and (not free_confirmed or body.get("noPaidFallbackConfirmed") is not True):
            raise HTTPException(400, "Confirm the free-only account with no paid balance or fallback.")
        if public_key in UNVERIFIED_PLANS:
            raise HTTPException(403, UNVERIFIED_PLANS[public_key])
        # Store only a salted binding, never a raw credential in Cove state.
        binding = bind_free_credential(key) if batch_req is not None else None

        if public_key in DIRECT_PROVIDER_DETAILS:
            if body.get("noPaidFallbackConfirmed") is not True:
                raise HTTPException(400, "Confirm no paid balance, no BYOK, no payment method or automatic top-up, and read the provider limitations.")
            existing = self.settings_of(services).providers.get(fcc_id)
            if existing is not None and (existing.proxy or str(existing.base_url or desc.default_base_url).rstrip("/") != str(desc.default_base_url).rstrip("/")):
                raise HTTPException(409, "Remove custom proxies or alternative endpoints in native FCC configuration first. Cove accepts only the official endpoint for this provider.")
        updates: dict[str, Any] = {}
        prior = self.store.provider_state(public_key)
        if prior.get("pending_restart"):
            raise HTTPException(409, "Restart Cove Router before changing this connection again.")
        if public_key in REMOTE_PROVIDERS:
            if prior.get("deleted") and not key:
                raise HTTPException(400, "Enter a new credential after deleting a connection.")
            if not free_confirmed:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "FREE_TIER_CONFIRMATION_REQUIRED",
                        "message": "Confirm a free-tier account with billing disabled before connecting. Paid routes are never enabled.",
                    },
                )
            current_ps = self.settings_of(services).providers.get(fcc_id)
            already_has_key = bool(current_ps is not None and current_ps.api_keys)
            if not key and not already_has_key:
                raise HTTPException(
                    status_code=400,
                    detail={"code": "MISSING_API_KEY", "message": "API key is required for initial connection."},
                )
            if public_key == "cloudflare":
                account = str(body.get("account") or "").strip()
                ps_existing = self.settings_of(services).providers.get("cloudflare")
                existing_acct = (ps_existing.options.get("account_id") or "") if ps_existing else ""
                if account:
                    if not _ACCOUNT_ID_RE.fullmatch(account):
                        raise HTTPException(
                            status_code=422,
                            detail={"code": "INVALID_ACCOUNT_ID", "message": "Cloudflare Account ID must be 32 hexadecimal characters."},
                        )
                elif not existing_acct:
                    raise HTTPException(
                        status_code=422,
                        detail={"code": "INVALID_ACCOUNT_ID", "message": "Cloudflare Account ID is required."},
                    )
                if account:
                    updates["CLOUDFLARE_ACCOUNT_ID"] = account
                if key and desc.credential_env:
                    updates[desc.credential_env] = await self._credential_edit_payload(desc.credential_env, key)
            elif key and desc.credential_env:
                updates[desc.credential_env] = await self._credential_edit_payload(desc.credential_env, key)
        else:
            base_url = str(body.get("base_url") or body.get("baseUrl") or "").strip()
            if not base_url:
                base_url = desc.default_base_url or ""
            if not is_loopback_base_url(base_url):
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "LOCAL_URL_MUST_BE_LOOPBACK",
                        "message": "Local OpenAI-compatible base URL must use loopback (localhost, 127.0.0.1 or [::1]). Remote/cloud endpoints are rejected.",
                    },
                )
            if desc.base_url_env:
                updates[desc.base_url_env] = base_url

        result = (
            await self._apply_local_config(services, updates, reason="cove_connect")
            if updates
            else {"applied": True, "reloaded": True}
        )

        # A reconnect using the retained credential preserves test timestamps;
        # supplying a new credential or explicitly changed local URL requires re-test.
        same = not updates and not prior.get("deleted") and bool(prior.get("connected_at"))
        if updates:
            if result.get("restartRequired"):
                self.store.pending_restart.add(public_key)
            self.store.reset_approvals(public_key, fcc_id)
        flags: dict[str, Any] = {
            "connected_at": prior.get("connected_at") if same else utc_now_iso(),
            "disconnected": False, "deleted": False,
        }
        if public_key in DIRECT_PROVIDER_DETAILS:
            flags["no_paid_fallback_confirmed"] = True
        if batch_req is not None:
            flags["free_credential_kind"] = batch_req[0]
            flags["credential_binding"] = binding
        if public_key in REMOTE_PROVIDERS:
            flags["free_confirmed"] = True
        else:
            flags["local_enabled"] = True
            flags["base_url"] = sanitize_base_url(
                str(updates.get(desc.base_url_env or "", desc.default_base_url or ""))
            )
        self.store.set_provider_state(public_key, flags)
        self.quotas.clear_provider(public_key)

        free_models, _ = self.free_models_for(services, public_key)
        # Refresh per-request cached_model_ids after runtime replace may need next call.
        return {
            "connection": public_key,
            "provider": public_key,
            "name": PROVIDER_LABELS.get(public_key, public_key),
            "applied": result.get("applied", True),
            "configured": provider_configured(self.settings_of(services), fcc_id),
            "freeConfirmed": flags.get("free_confirmed", False),
            "localEnabled": flags.get("local_enabled", False),
            "verified": "unverified_until_live_check",
            "total": len(free_models),
            "restartRequired": result.get("restartRequired", False),
            "restartNote": result.get("note"),
            "keyExposed": False,
        }

    def _provider_change_idle(self) -> None:
        if self.active_requests or self._running_targets or any(j.get("status") == "running" or j.get("pending") for j in self.store.snapshot()["jobs"].values()):
            raise HTTPException(409, "Wait for provider tests to finish before changing connections.")

    async def disconnect_provider(self, services: ApiServices, body: Mapping[str, Any]) -> dict[str, Any]:
        raw = str(body.get("provider") or body.get("connection") or "")
        flags = self.store.provider_state(raw)
        self._provider_change_idle()
        if flags.get("guarded_account_family") in GUARDS:
            # Disable immediately at route admission, including combos. Native
            # config remains intact for rollback; no original managed keys touched.
            self.store.set_provider_state(raw, {"disconnected": True})
            self.quotas.clear_provider(raw)
            return {"disconnected":True,"connection":raw,"credentialRetained":True}
        if raw.strip().startswith("custom_"):
            raise HTTPException(403,"Existing managed account removal requires its original gateway administrator.")
        try:
            public_key = normalize_public_provider(raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        self.store.set_provider_state(public_key, {"disconnected": True})
        self.quotas.clear_provider(public_key)
        return {"disconnected": True, "connection": public_key, "credentialRetained": True}

    async def reconnect_provider(self, services: ApiServices, body: Mapping[str, Any]) -> dict[str, Any]:
        self._provider_change_idle()
        try:
            key = normalize_public_provider(str(body.get("provider") or ""))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        flags = self.store.provider_state(key)
        if flags.get("pending_restart") or not flags.get("disconnected") or flags.get("deleted"):
            raise HTTPException(409, "Use provider onboarding for a new connection.")
        if key in UNVERIFIED_PLANS:
            raise HTTPException(403, UNVERIFIED_PLANS[key])
        if key in BATCH_CREDENTIAL_KINDS and not batch_credential_current(self.settings_of(services), key, flags):
            raise HTTPException(409, "The saved credential has changed. Verify this connection again.")
        if key.startswith("custom_"):
            from .guarded_accounts import admitted_account
            restored = dict(flags, local_enabled=True, free_confirmed=True)
            if not admitted_account(self.settings_of(services).custom_provider(key), restored):
                raise HTTPException(409, "Saved guarded connection is unavailable.")
            self.store.set_provider_state(key, dict(disconnected=False, local_enabled=True, free_confirmed=True))
            return {"reconnected": True, "connection": key}
        if not provider_configured(self.settings_of(services), public_to_fcc_provider(key)):
            raise HTTPException(409, "Saved credential is unavailable. Use Connect.")
        self.store.set_provider_state(key, {"disconnected": False})
        return {"reconnected": True, "connection": key}

    async def delete_provider(self, services: ApiServices, body: Mapping[str, Any]) -> dict[str, Any]:
        self._provider_change_idle()
        raw = str(body.get("provider") or "")
        if body.get("confirmDelete") is not True:
            raise HTTPException(400, "Explicit permanent removal confirmation required.")
        try:
            key = normalize_public_provider(raw)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        fid = public_to_fcc_provider(key)
        flags = self.store.provider_state(key)
        desc = PROVIDER_CATALOG.get(fid)
        if flags.get("deleted"):
            return {"deleted": True, "connection": key, "removedProfiles": 0, "changedCombos": 0}
        if desc is None and flags.get("guarded_account_family") not in GUARDS:
            raise HTTPException(403, "Existing managed accounts must be removed by their original gateway administrator.")
        settings = self.settings_of(services)
        # Refuse removal if another FCC configuration references this provider.
        from free_claude_code.config.model_refs import configured_chat_model_refs
        if any(ref.provider_id == fid for ref in configured_chat_model_refs(settings)):
            raise HTTPException(409, "This provider is referenced by native FCC Model Config. Change that configuration before deleting.")
        updates = {}
        if desc is not None:
            snapshot = await asyncio.to_thread(self._read_cfg_snapshot)
            projection = load_config_response(snapshot, revision_key=self._revision_key)
            fields = {field["key"]: field for field in projection["fields"]}
            envs = {desc.credential_env, desc.base_url_env, desc.proxy_env, *(opt.env for opt in desc.options)} - {None, ""}
            for env_key in envs:
                source = snapshot.sources.get(env_key)
                if source is not None and source.value == "process":
                    raise HTTPException(409, f"{env_key} is locked by process environment. It cannot be permanently removed here.")
                if env_key not in fields:
                    if env_key in snapshot.values and snapshot.values[env_key]:
                        raise HTTPException(409, "A saved setting cannot be cleared by Cove.")
                    continue
                if env_key == desc.credential_env:
                    field = fields[env_key]
                    updates[env_key] = {"revision": (field["value"] or {}).get("revision"), "entries": []}
                else:
                    updates[env_key] = ""
        # Disable first, so a failed configuration edit never admits a route.
        self.store.set_provider_state(key, {"disconnected": True})
        self.quotas.clear_provider(key)
        if desc is None:
            result = await self._apply_local_config(services, {}, reason="cove_delete_guarded", custom_provider=CustomProviderMutation(action="delete", provider_id=fid))
        elif updates:
            result = await self._apply_local_config(services, updates, reason="cove_delete_provider")
        else:
            result = {"restartRequired": False}
        if result.get("restartRequired"):
            self.store.pending_restart.add(key)
        removed = self.store.delete_provider_data(key, fid)
        for ref in list(self._cooldowns):
            if ref.startswith(fid + "/"):
                self._cooldowns.pop(ref, None)
        return {"deleted": True, "connection": key, **removed, "restartRequired": result.get("restartRequired", False)}

    # ----- Combos -----

    def save_combo(self, services: ApiServices, body: Mapping[str, Any]) -> dict[str, Any]:
        name = str(body.get("name") or "").strip()
        raw_id = str(body.get("id") or "").strip()
        if not raw_id:
            slug = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-")[:48] or f"combo-{uuid4().hex[:8]}"
            raw_id = slug
        if not _SLUG_RE.fullmatch(raw_id):
            raise HTTPException(status_code=422, detail="Combo id must be 1-64 letters, digits, '-' or '_'.")
        strategy = str(body.get("strategy") or "priority")
        if strategy not in {"priority", "round_robin"}:
            raise HTTPException(status_code=422, detail="strategy must be 'priority' or 'round_robin'")
        raw_targets = body.get("targets") or []
        if not isinstance(raw_targets, list) or not (1 <= len(raw_targets) <= MAX_COMBO_TARGETS):
            raise HTTPException(status_code=422, detail=f"Combo requires 1 to {MAX_COMBO_TARGETS} targets.")
        refs: list[str] = []
        settings = self.settings_of(services)
        for item in raw_targets:
            ref = str(item.get("model") if isinstance(item, dict) else item).strip()
            el = evaluate_route(settings, ref, store=self.store)
            if not el.free or not el.supported_provider:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "PAID_OR_UNSUPPORTED_TARGET",
                        "target": ref,
                        "message": f"Target '{ref}' is not a verified free route and cannot be added to a Cove combo.",
                    },
                )
            if not el.ready:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "TARGET_NOT_READY",
                        "target": ref,
                        "message": f"Target '{ref}' is not currently ready: {el.reason}",
                    },
                )
            if ref not in refs:
                refs.append(ref)
        combo = self.store.save_combo({
            "id": raw_id,
            "name": name or raw_id,
            "strategy": strategy,
            "targets": refs,
            "fallback": bool(body.get("fallback", True)),
            "enabled": bool(body.get("enabled", True)),
        })
        return {"combo": combo, "profile": f"combo:{raw_id}"}

    # ----- Engine-model eligibility validation -----

    def validate_engine_route(self, settings: Settings, engine: str | None, model_route: str) -> None:
        if engine is None:
            return
        if engine not in SUPPORTED_ENGINES:
            raise HTTPException(
                status_code=422,
                detail={"code": "UNSUPPORTED_ENGINE", "engine": engine, "message": f"Unknown engine '{engine}'."},
            )
        kind, ident = route_kind(self.normalize_route_model(model_route))
        if kind == "subscription":
            if engine in ("opencode", "antigravity") or not self.subscription_model_allowed(ident):
                raise HTTPException(422,detail={"code":"SUBSCRIPTION_ROUTE_UNAVAILABLE","message":"Connect ChatGPT and explicitly select an available subscription model."})
            return
        if kind == "combo":
            combo = self.store.get_combo(ident)
            if combo is None:
                raise HTTPException(status_code=404, detail=f"Combo '{ident}' not found.")
            refs = [str(t.get("model") if isinstance(t, dict) else t) for t in combo.get("targets", [])]
        else:
            refs = [ident]
        reasons: list[str] = []
        for ref in refs:
            el = evaluate_route(settings, ref, store=self.store)
            ok, code, msg = check_engine_model(engine, el)
            if ok:
                return  # At least one valid candidate for combo; for model loop size is 1.
            reasons.append(f"{ref}: [{code}] {msg}")
        first_code = (
            check_engine_model(engine, evaluate_route(settings, refs[0], store=self.store))[1]
            if refs
            else "MODEL_NOT_FREE"
        )
        raise HTTPException(
            status_code=422,
            detail={
                "code": first_code if kind == "model" else "ENGINE_MODEL_UNSUPPORTED",
                "engine": engine,
                "model": model_route,
                "message": f"Engine '{engine}' cannot run '{model_route}' (never substituting another engine or model). " + "; ".join(reasons),
            },
        )

    def validate_route_pair(self, settings: Settings, engine: str, model: str) -> dict[str, Any]:
        """Return a typed eligibility verdict for an engine/model pair (never substitutes)."""
        norm = self.normalize_route_model(model)
        kind, ident = route_kind(norm)
        if kind == "subscription":
            allowed=engine in {"chat","claude","codex"} and self.subscription_model_allowed(ident)
            return {"ok":allowed,"code":"OK" if allowed else "SUBSCRIPTION_ROUTE_UNAVAILABLE","engine":engine,"model":norm,"routeKind":"subscription","reason":"Explicit ChatGPT subscription route; no fallback." if allowed else "ChatGPT subscription model unavailable."}
        if engine not in SUPPORTED_ENGINES:
            return {
                "ok": False,
                "code": "UNSUPPORTED_ENGINE",
                "engine": engine,
                "model": model,
                "reason": f"Engine '{engine}' is not supported by Cove.",
            }
        refs = (
            [
                str(t.get("model") if isinstance(t, dict) else t)
                for t in (self.store.get_combo(ident) or {}).get("targets", [])
            ]
            if kind == "combo" and self.store.get_combo(ident) is not None
            else ([ident] if kind == "model" else [])
        )
        if refs and all(self.is_cooled_down(r) for r in refs):
            return {"ok": False, "code": "ROUTE_COOLDOWN", "reason": "Wait for the free route cooldown or select another eligible route."}
        reasons: list[str] = []
        for ref in refs:
            el = evaluate_route(settings, ref, store=self.store)
            ok, code, msg = check_engine_model(engine, el)
            if ok and not self.is_cooled_down(ref):
                return {
                    "ok": True,
                    "code": "OK",
                    "engine": engine,
                    "model": norm,
                    "routeKind": kind,
                    "reason": msg,
                }
            reasons.append(f"{ref}: {msg}")
        first_el = evaluate_route(settings, refs[0], store=self.store) if refs else None
        _, first_code, _ = (
            check_engine_model(engine, first_el) if first_el is not None else (False, "MODEL_NOT_FOUND", "")
        )
        return {
            "ok": False,
            "code": first_code if kind == "model" else "ENGINE_MODEL_UNSUPPORTED",
            "engine": engine,
            "model": norm,
            "routeKind": kind,
            "reason": (
                f"Engine '{engine}' cannot execute '{model}'. Engine and model are never substituted. "
                + "; ".join(reasons)
            ),
        }

    def plan_code_route(self, settings: Settings, engine: str, model: str) -> dict[str, Any]:
        """Resolve a single pinned target or an explicit eligible combo once per code job."""
        from free_claude_code.cove.router import CoveModelRouter
        from free_claude_code.application.errors import ApplicationError

        verdict = self.validate_route_pair(settings, engine, model)
        if engine not in {"claude", "codex", "opencode", "antigravity"} or not verdict.get("ok"):
            return {**verdict, "ok": False, "candidates": []}
        if verdict.get("routeKind") == "subscription":
            return {"ok": False, "code": "FREE_ROUTE_REQUIRED", "candidates": []}
        try:
            resolved = CoveModelRouter(settings, self).resolve(self.normalize_route_model(model), engine=engine)
        except ApplicationError:
            return {"ok": False, "code": "NO_READY_FREE_ROUTE", "reason": "No eligible free target is currently available outside local cooldown.", "candidates": []}
        ordered = [resolved.primary, *[candidate.target for candidate in resolved.fallbacks]]
        candidates = []
        for target in ordered:
            ref = target.provider_model_ref
            eligibility = evaluate_route(settings, ref, store=self.store)
            ok, _, _ = check_engine_model(engine, eligibility)
            if ok and not self.is_cooled_down(ref):
                candidates.append(f"{MODEL_PREFIX}{ref}")
        if not candidates:
            return {"ok": False, "code": "NO_READY_FREE_ROUTE", "reason": "All eligible free targets are unavailable or cooling down.", "candidates": []}
        return {**verdict, "candidates": list(dict.fromkeys(candidates))}

    @staticmethod
    def _known_secrets(settings: Settings) -> tuple[str, ...]:
        out: list[str] = []
        from urllib.parse import urlsplit
        for ps in (*settings.providers.values(), *settings.custom_providers):
            for k in getattr(ps, "api_keys", ()) or ():
                val = k.get_secret_value()
                if val:
                    out.append(val)
            proxy=getattr(ps,"proxy",None)
            if proxy:
                try:
                    secret=urlsplit(str(proxy)).password
                    if secret:out.append(secret)
                except ValueError:pass
        return tuple(out)

    def _redact_error_response(self, response: Response, secrets: tuple[str, ...]) -> Response:
        raw_body = getattr(response, "body", None)
        if raw_body is None or response.status_code < 400:
            return response
        text = bytes(raw_body).decode("utf-8", errors="replace")
        cleaned = redact_secrets(text, secrets)
        if cleaned == text:
            return response
        headers = {
            k: v for k, v in response.headers.items() if k.lower() != "content-length"
        }
        return Response(
            content=cleaned.encode("utf-8"),
            status_code=response.status_code,
            headers=headers,
            media_type=response.media_type,
        )

    # ----- Native FCC execution with strict free-only fallback -----

    def _can_fallback_factory(
        self, attempts: list[dict[str, Any]]
    ):
        def _can_fallback(target: ProviderModelTarget, failure: ExecutionFailure) -> bool:
            attempts.append({
                "model": target.provider_model_ref,
                "kind": failure.kind.value,
                "status": failure.status_code,
                "retryable": failure.retryable,
            })
            if failure.kind == FailureKind.RATE_LIMIT or failure.status_code == 429:
                # Local cooldown backoff, NOT a provider quota reset time.
                self._record_cooldown(target.provider_model_ref)
            eligible = failure.kind in {
                FailureKind.RATE_LIMIT,
                FailureKind.OVERLOADED,
                FailureKind.TIMEOUT,
                FailureKind.UNAVAILABLE,
            } or (
                failure.kind == FailureKind.UPSTREAM
                and (failure.retryable or failure.status_code in {500, 502, 503, 504})
            )
            return eligible

        return _can_fallback

    @staticmethod
    def _safe_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
        if not headers:
            return {}
        allowed = {"user-agent", "anthropic-version", "x-app", "x-stainless-lang"}
        return {k: v for k, v in headers.items() if k.lower() in allowed}

    async def execute_chat(
        self,
        services: ApiServices,
        request_data: ChatRequest,
        *,
        raw_headers: Mapping[str, str] | None = None,
        engine: str | None = None,
        mode_for_selection: str = "chat",
        timeout: float | None = None,
    ) -> Response:
        settings = self.settings_of(services)
        self.bind_settings(settings)
        self.sync_subscription_models(services)
        self.validate_engine_route(settings, engine, request_data.model)

        lease = await services.requests.acquire()
        outcome = RequestOutcome()
        token = current_request_outcome.set(outcome)
        attempts: list[dict[str, Any]] = []
        started = time.perf_counter()
        request_id = new_request_id()
        provider_resolver = lambda pt, kn: resolve_provider(pt, kn, lease=lease)  # noqa: E731
        executor = ProviderExecutor(
            provider_resolver,
            generation_id=lease.generation_id,
            request_headers=self._safe_headers(raw_headers),
            model_info_lookup=lease.model_info,
            log_raw_payloads=False,
            can_fallback=self._can_fallback_factory(attempts),
        )
        router = CoveModelRouter(lease.settings, self)
        handler = ChatHandler(
            lease.settings,
            provider_resolver,
            generation_id=lease.generation_id,
            model_info_lookup=lease.model_info,
            model_router=router,
            provider_executor=executor,
        )
        released = False
        response_status: int | None = None

        async def finish() -> None:
            nonlocal released
            if released:
                return
            released = True
            try:
                await lease.release()
            finally:
                try:
                    current_request_outcome.reset(token)
                except ValueError:
                    pass
                served = (
                    f"{outcome.provider_id}/{outcome.model}"
                    if outcome.provider_id and outcome.model
                    else None
                )
                if response_status == 429:
                    kind, ref = route_kind(request_data.model)
                    cooled = served or (ref if kind == "model" else None)
                    if cooled:
                        self._record_cooldown(cooled)
                self.store.record_activity({
                    "profile": request_data.model,
                    "model": served if response_status is not None and response_status < 400 and outcome.failure_reason is None else None,
                    "status": response_status if response_status is not None else 502,
                    "reason": outcome.failure_reason or "ok",
                    "engine": engine or "chat",
                    "attempts": len(attempts),
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    "source": self.provider_mode,
                })

        try:
            response = await handler.create(request_data, request_id=request_id)
        except BaseException:
            await lease.release()
            try:
                current_request_outcome.reset(token)
            except ValueError:
                pass
            raise
        response_status = response.status_code
        result = await bind_response_lifetime(response, finish)
        served_now = (
            f"{outcome.provider_id}/{outcome.model}"
            if outcome.provider_id and outcome.model
            else None
        )
        if served_now and result.status_code < 400:
            result.headers["x-cove-served-model"] = served_now
        result = self._redact_error_response(result, self._known_secrets(lease.settings))
        return result

    async def execute_messages(
        self,
        services: ApiServices,
        request_data: MessagesRequest,
        *,
        raw_headers: Mapping[str, str] | None = None,
        engine: str | None = "claude",
    ) -> Response:
        settings = self.settings_of(services)
        self.bind_settings(settings)
        self.sync_subscription_models(services)
        self.validate_engine_route(settings, engine, request_data.model)

        return await self._execute_native(
            services,
            'messages',
            request_data,
            raw_headers=raw_headers,
            engine=engine or 'claude',
            label='messages',
        )

    async def _execute_native(
        self,
        services: ApiServices,
        wire: str,
        request_data: Any,
        *,
        raw_headers: Mapping[str, str] | None,
        engine: str,
        label: str,
        streaming: bool = False,
    ) -> Response:
        settings = self.settings_of(services)
        self.bind_settings(settings)
        self.sync_subscription_models(services)
        lease = await services.requests.acquire()
        outcome = RequestOutcome()
        token = current_request_outcome.set(outcome)
        attempts: list[dict[str, Any]] = []
        started = time.perf_counter()
        provider_resolver = lambda pt, kn: resolve_provider(pt, kn, lease=lease)  # noqa: E731
        executor = ProviderExecutor(
            provider_resolver,
            generation_id=lease.generation_id,
            request_headers=self._safe_headers(raw_headers),
            model_info_lookup=lease.model_info,
            log_raw_payloads=False,
            can_fallback=self._can_fallback_factory(attempts),
        )
        router = CoveModelRouter(lease.settings, self)
        if wire == 'messages':
            handler: Any = MessagesHandler(
                lease.settings,
                provider_resolver,
                web_tools=services.web_tools,
                model_router=router,
                provider_executor=executor,
                generation_id=lease.generation_id,
                model_info_lookup=lease.model_info,
            )
        elif wire == 'gemini':
            handler = GeminiHandler(
                lease.settings, provider_resolver, generation_id=lease.generation_id,
                model_info_lookup=lease.model_info, model_router=router, provider_executor=executor,
            )
        else:
            handler = ResponsesHandler(
                lease.settings,
                provider_resolver,
                model_router=router,
                provider_executor=executor,
                generation_id=lease.generation_id,
                model_info_lookup=lease.model_info,
            )

        response_status: int | None = None

        async def release_and_record() -> None:
            status = response_status if response_status is not None else 502
            served = (
                f'{outcome.provider_id}/{outcome.model}'
                if outcome.provider_id and outcome.model
                else label
            )
            try:
                await lease.release()
            finally:
                try:
                    current_request_outcome.reset(token)
                except ValueError:
                    pass
            if status == 429:
                kind, ref = route_kind(request_data.model)
                cooled = (served if outcome.provider_id and outcome.model else None) or (ref if kind == "model" else None)
                if cooled:
                    self._record_cooldown(cooled)
            self.store.record_activity({
                'profile': request_data.model,
                'model': served if status < 400 and outcome.failure_reason is None and outcome.provider_id and outcome.model else None,
                'status': status,
                'reason': outcome.failure_reason or 'ok',
                'engine': engine,
                'attempts': len(attempts),
                'duration_ms': round((time.perf_counter() - started) * 1000, 1),
                'source': self.provider_mode,
            })

        try:
            if wire == 'gemini':
                response = await handler.create(request_data, streaming=streaming, request_id=new_request_id())
            else:
                response = await handler.create(request_data, request_id=new_request_id())
        except BaseException:
            await release_and_record()
            raise
        response_status = response.status_code
        bound = await bind_response_lifetime(response, release_and_record)
        served_now = (
            f'{outcome.provider_id}/{outcome.model}'
            if outcome.provider_id and outcome.model
            else None
        )
        if served_now and bound.status_code < 400:
            bound.headers['x-cove-served-model'] = served_now
        return self._redact_error_response(bound, self._known_secrets(lease.settings))

    async def execute_gemini(self, services: ApiServices, request_data: GeminiRequest, *, streaming: bool, raw_headers: Mapping[str,str] | None = None) -> Response:
        settings = self.settings_of(services)
        self.bind_settings(settings)
        if route_kind(self.normalize_route_model(request_data.model))[0] != "model":
            raise HTTPException(422, detail="Native Gemini coding requires a pinned verified-free model; combo resolution belongs to the job planner.")
        self.validate_engine_route(settings, "antigravity", request_data.model)
        # The pinned Hydrogen route rejects MINIMAL (upstream HTTP 400).
        # Antigravity's low model can send MINIMAL; normalize only this
        # validated native route to LOW, preserving its other request options.
        generation = request_data.generation_config
        thinking = generation.thinking_config
        if thinking.thinking_level == "MINIMAL":
            request_data = request_data.model_copy(update={
                "generation_config": generation.model_copy(update={
                    "thinking_config": thinking.model_copy(update={"thinking_level": "LOW"})
                })
            })
        return await self._execute_native(services, 'gemini', request_data, raw_headers=raw_headers,
            engine='antigravity', label='gemini', streaming=streaming)

    async def execute_responses(
        self,
        services: ApiServices,
        request_data: OpenAIResponsesRequest,
        *,
        raw_headers: Mapping[str, str] | None = None,
        engine: str | None = "codex",
    ) -> Response:
        settings = self.settings_of(services)
        self.bind_settings(settings)
        self.sync_subscription_models(services)
        self.validate_engine_route(settings, engine or 'codex', request_data.model)
        # The Workers AI OpenAI-compatible default can truncate the first CLI
        # tool call. Respect explicit limits, including small diagnostic probes.
        if (engine == "codex" and request_data.max_output_tokens is None
                and request_data.model in {
                    "cove:model:cloudflare/@cf/openai/gpt-oss-120b",
                    "cove:model:cloudflare/@cf/openai/gpt-oss-20b",
                }):
            request_data = request_data.model_copy(update={"max_output_tokens": 4096})
        return await self._execute_native(
            services,
            'responses',
            request_data,
            raw_headers=raw_headers,
            engine=engine or 'codex',
            label='responses',
        )

    # ----- OpenAI-compatible model listing -----

    def openai_models_list(self, services: ApiServices) -> dict[str, Any]:
        settings = self.settings_of(services)
        self.bind_settings(settings)
        data: list[dict[str, Any]] = []
        seen: set[str] = set()
        eval_cache: dict[str, Any] = {}

        def cached_eval(ref: str):
            el = eval_cache.get(ref)
            if el is None:
                el = evaluate_route(settings, ref, store=self.store)
                eval_cache[ref] = el
            return el

        ordered_engines = ("chat", "claude", "codex", "opencode", "antigravity")
        for pk in dict.fromkeys([*sorted(REMOTE_PROVIDERS), *sorted(LOCAL_PROVIDERS), *sorted(self.store.snapshot()["providers"])]):
            models, _ = self.free_models_for(services, pk, settings)
            for m in models:
                if not m["ready"]:
                    continue
                mid = f"{MODEL_PREFIX}{m['id']}"
                if mid in seen:
                    continue
                seen.add(mid)
                el = cached_eval(m["id"])
                data.append({
                    "id": mid,
                    "object": "model",
                    "created": 0,
                    "owned_by": m["provider"],
                    "display_name": m["name"] + (" · " + str(m["accountLabel"]) if m.get("accountLabel") else ""),
                    "name": m["name"] + (" · " + str(m["accountLabel"]) if m.get("accountLabel") else ""),
                    "provider_model_ref": m["id"],
                    "cove_free": True,
                    "cove_route_kind": "model",
                    "cove_engines": [
                        e for e in ordered_engines
                        if check_engine_model(e, el)[0]
                    ],
                })
        for combo in self.store.combos().values():
            if not combo.get("enabled", True):
                continue
            cid = f"{COMBO_PREFIX}{combo['id']}"
            # Include combo if at least one ready free target exists (validated on resolve).
            targets = [str(t.get("model") if isinstance(t, dict) else t) for t in combo.get("targets", [])]
            if not all(cached_eval(r).supported_provider and (cached_eval(r).free or cached_eval(r).state == "disconnected") for r in targets):
                continue
            ready_els = [cached_eval(r) for r in targets if cached_eval(r).ready and not self.is_cooled_down(r)]
            if ready_els:
                combo_engines = [
                    e for e in ordered_engines
                    if any(check_engine_model(e, el)[0] for el in ready_els)
                ]
                data.append({
                    "id": cid,
                    "object": "model",
                    "created": 0,
                    "owned_by": "cove-combo",
                    "display_name": combo["name"],
                    "name": combo["name"],
                    "cove_free": True,
                    "cove_route_kind": "combo",
                    "cove_engines": combo_engines,
                })
        for m in self.subscription_rows(services):
            if not m["ready"]: continue
            data.append({"id":m["profile"],"object":"model","created":0,"name":m["name"]+" · ChatGPT subscription",
                "display_name":m["name"]+" · ChatGPT subscription","owned_by":"openai_subscription",
                "cove_free":False,"cove_subscription":True,"cove_route_kind":"subscription","cove_engines":["chat"]})
        return {"object": "list", "data": data}

    # ----- Model testing jobs -----

    def _extract_reply_preview(self, body: dict[str, Any]) -> str:
        choices = body.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            content = (choices[0].get("message") or {}).get("content")
            if isinstance(content, str):
                return redact_secrets(content)[:2000]
        return ""

    async def _run_single_test(
        self,
        services: ApiServices,
        route_model: str,
        capability: str,
        *,
        store_ref: str | None,
    ) -> dict[str, Any]:
        async def runner(body: dict[str, Any]):
            body["model"] = route_model
            body["stream"] = False
            req = ChatRequest.model_validate(body)
            # Internal synthetic probe only. Normal requests cannot set this context.
            token = TEST_PROBE_REF.set(store_ref)
            try:
                resp = await self.execute_chat(services, req, engine="chat")
            finally:
                TEST_PROBE_REF.reset(token)
            raw = bytes(resp.body).decode("utf-8", errors="replace") if getattr(resp, "body", None) else "{}"
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {"error": {"message": "Non-JSON response", "type": "transport"}}
            served = resp.headers.get("x-cove-served-model")
            return resp.status_code, parsed if isinstance(parsed, dict) else {}, served

        result = await run_capability_probe(
            capability, route_model, runner, source=self.provider_mode
        )
        if store_ref is not None:
            if result.get("passed") and self.provider_mode == "live" and result.get("model") != store_ref:
                result.update(status="failed", state="failed", passed=False,
                              category="model_mismatch", detail="Live probe did not verify the exact requested model.")
            self.store.record_test_result(store_ref, capability, result)
        return result

    async def run_test_job(
        self,
        services: ApiServices,
        body: Mapping[str, Any],
        *,
        wait: bool = False,
    ) -> dict[str, Any]:
        kind = str(body.get("kind") or "model")
        target_id = str(body.get("id") or "").strip()
        capability = str(body.get("capability") or "chat").strip()
        if kind not in {"model", "provider", "combo"}:
            raise HTTPException(status_code=422, detail="kind must be model, provider or combo")
        if capability not in CAPABILITIES:
            raise HTTPException(status_code=422, detail=f"capability must be one of {', '.join(CAPABILITIES)}")
        # Enforce synthetic-only fixtures when live mode is off (and always use fixtures for non-chat).
        settings = self.settings_of(services)
        self.bind_settings(settings)

        refs: list[str] = []
        combo_route: str | None = None
        if kind == "model":
            clean = target_id
            for prefix in (MODEL_PREFIX, "model:"):
                if clean.startswith(prefix):
                    clean = clean[len(prefix):]
            el = evaluate_route(settings, clean, store=self.store)
            if not el.free or not el.configured:
                raise HTTPException(
                    status_code=422,
                    detail={"code": "MODEL_NOT_TESTABLE", "message": el.reason or "Model is not a configured free route."},
                )
            refs = [clean]
            label = clean
        elif kind == "provider":
            try:
                pk = normalize_public_provider(target_id)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            models, _ = self.free_models_for(services, pk, settings)
            ready_models = [m for m in models if m.get("candidateReady")]
            if not ready_models:
                raise HTTPException(
                    status_code=422,
                    detail={"code": "NO_READY_FREE_MODELS", "message": f"Provider '{pk}' has no ready free models to test."},
                )
            refs = [m["id"] for m in ready_models]
            label = pk
        else:
            cid = target_id
            if cid.startswith("combo:"):
                cid = cid[len("combo:"):]
            combo = self.store.get_combo(cid)
            if combo is None:
                raise HTTPException(status_code=404, detail=f"Combo '{cid}' not found")
            combo_route = f"{COMBO_PREFIX}{cid}"
            label = f"combo:{cid}"

        operation_id = str(body.get("operation_id") or body.get("operationId") or uuid4().hex)
        payload_hash = hashlib.sha256(
            json.dumps({"kind": kind, "id": label, "capability": capability}, sort_keys=True).encode()
        ).hexdigest()
        job_id = uuid4().hex
        try:
            existing, created = self.store.begin_job(
                job_id, operation_id, "test", payload_hash, label, self.provider_mode
            )
        except DuplicateJobError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        if not created:
            return {"job": existing["job"], "operation_id": operation_id, "duplicate": True, "status": existing["status"]}

        lock_key = f"{label}:{capability}"
        if lock_key in self._running_targets:
            self.store.update_job(job_id, {"status": "rejected", "pending": False, "ok": False, "message": "An identical test is already running."})
            raise HTTPException(status_code=409, detail="An identical test for this target is already running.")

        self._running_targets.add(lock_key)

        async def _execute() -> None:
            try:
                results: dict[str, Any] = {}
                if combo_route is not None:
                    # Test combo route as a single routed request chain.
                    result = await self._run_single_test(services, combo_route, capability, store_ref=None)
                    results["combo"] = result
                    self.store.update_job(job_id, {
                        "status": "completed",
                        "pending": False,
                        "ok": result["passed"],
                        "http_status": result["http_status"],
                        "category": result["category"],
                        "served_model": result["model"],
                        "reply": "" if not result["passed"] else result["detail"],
                        "message": result["detail"],
                        "results": results,
                    })
                else:
                    self.store.update_job(job_id, {"total": len(refs), "results": {}, "not_tested": len(refs)})
                    for ref in refs:
                        try:
                            r = await self._run_single_test(services, f"{MODEL_PREFIX}{ref}", capability, store_ref=ref)
                        except Exception as exc:
                            r = {"status": "failed", "state": "failed", "passed": False,
                                 "http_status": 0, "category": "transport", "source": self.provider_mode,
                                 "model": None, "requested_model": f"{MODEL_PREFIX}{ref}",
                                 "detail": redact_secrets(f"{type(exc).__name__}: {exc}")[:300],
                                 "tested_at": utc_now_iso()}
                            self.store.record_test_result(ref, capability, r)
                        results[ref] = r
                        # Always continue, including quota/transport/provider errors. One attempt per model.
                        self.store.update_job(job_id, {"total": len(refs), "results": results,
                                                       "not_tested": len(refs) - len(results),
                                                       "message": f"Tested {len(results)}/{len(refs)} models."})
                    passed_count = sum(1 for r in results.values() if r["passed"])
                    first = next(iter(results.values()))
                    self.store.update_job(job_id, {
                        "status": "completed",
                        "pending": False,
                        "ok": passed_count == len(refs),
                        "http_status": first["http_status"],
                        "category": None if passed_count == len(refs) else "partial_or_failed",
                        "not_tested": len(refs) - len(results),
                        "served_model": first["model"],
                        "reply": f"{passed_count}/{len(refs)} passed ({capability}, {self.provider_mode}); {len(refs) - len(results)} not tested",
                        "message": f"{passed_count}/{len(refs)} passed; {len(refs) - len(results)} not tested",
                        "results": results,
                    })
                self.store.record_activity({
                    "profile": label,
                    "model": label,
                    "status": next((r["http_status"] for r in results.values() if not r["passed"]), 200),
                    "reason": f"test:{capability}:{self.provider_mode}",
                    "engine": "testing",
                })
            except Exception as exc:
                self.store.update_job(job_id, {
                    "status": "completed",
                    "pending": False,
                    "ok": False,
                    "http_status": 500,
                    "category": "transport",
                    "message": redact_secrets(f"{type(exc).__name__}: {exc}")[:300],
                })
            finally:
                self._running_targets.discard(lock_key)

        if wait:
            await _execute()
        else:
            task = asyncio.create_task(_execute())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

        job = self.store.get_job(job_id) or {"job": job_id, "status": "running"}
        return {
            "job": job_id,
            "operation_id": operation_id,
            "status": job.get("status"),
            "pending": job.get("status") == "running",
            "source": self.provider_mode,
            "result": job,
        }

    def activity_payload(self, services: ApiServices, *, routing: dict[str, Any] | None = None) -> dict[str, Any]:
        settings = self.settings_of(services)
        self.bind_settings(settings)
        # Compute real engine availability from currently ready free models without redundant routing rebuilds.
        ready_models = (routing if routing is not None else self.routing_payload(services))["models"]
        # Same free-only compatibility matrix for every Code picker. Discovery
        # never advances a round-robin cursor or sends an inference request.
        profiles: dict[str, list[str]] = {e: [] for e in ("claude", "codex", "opencode", "antigravity")}
        cache = {}

        def eligible(ref):
            if ref not in cache:
                cache[ref] = evaluate_route(settings, ref, store=self.store)
            return cache[ref]

        for row in ready_models:
            ref = row["id"]
            if not row.get("ready") or self.is_cooled_down(ref):
                continue
            el = eligible(ref)
            for engine, choices in profiles.items():
                if el.free and check_engine_model(engine, el)[0]:
                    choices.append("model:" + ref)
        for combo in self.store.combos().values():
            if not combo.get("enabled", True):
                continue
            refs = [str(t.get("model") if isinstance(t, dict) else t) for t in combo.get("targets", [])]
            if not all(eligible(r).supported_provider and (eligible(r).free or eligible(r).state == "disconnected") for r in refs):
                continue
            for engine, choices in profiles.items():
                if any(not self.is_cooled_down(r) and check_engine_model(engine, eligible(r))[0] for r in refs):
                    choices.append("combo:" + combo["id"])
        claude_ok, codex_ok = bool(profiles["claude"]), bool(profiles["codex"])
        oc_profiles, ag_profiles = profiles["opencode"], profiles["antigravity"]
        return {
            "recent": self.store.activity()[:30],
            "test": self.store.last_test_job(),
            "runtime": {"router": True, "openwebui": None},
            "providerMode": self.provider_mode,
            "provider": {
                "label": (
                    "Live provider mode enabled (explicitly configured routes only)."
                    if self.live_allowed
                    else "Offline / synthetic fixture mode. Live provider calls are not enabled."
                )
            },
            "engines": {
                "claude": {
                    "available": claude_ok, "allowedProfiles": profiles["claude"],
                    "implementation": "fcc-messages-worker",
                    "reason": None if claude_ok else "No ready tool-capable free model configured yet.",
                },
                "opencode": {"available": bool(oc_profiles), "allowedProfiles": oc_profiles,
                    "implementation": "fcc-chat-completions-worker", "reason": None if oc_profiles else "No ready tool-capable free model."},
                "antigravity": {"available": bool(ag_profiles), "allowedProfiles": ag_profiles,
                    "implementation": "fcc-gemini-worker", "reason": None if ag_profiles else "No verified free Google Gemini 4 Hydrogen route."},
                "codex": {
                    "available": codex_ok, "allowedProfiles": profiles["codex"],
                    "implementation": "fcc-responses-worker",
                    "reason": None if codex_ok else "No ready tool-capable free model configured yet.",
                },
            },
        }
