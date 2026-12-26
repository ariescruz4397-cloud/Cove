"""Authenticated Cove admin and OpenAI-compatible free-only gateway routes."""

import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict

from free_claude_code.api.ports import ApiServices
from free_claude_code.application.errors import ApplicationError
from free_claude_code.core.anthropic import MessagesRequest
from free_claude_code.core.chat_completions.request import ChatRequest
from free_claude_code.core.json_types import JsonObject
from free_claude_code.core.gemini import GeminiRequest
from pydantic import ValidationError
from free_claude_code.core.openai_responses import OpenAIResponsesRequest
from free_claude_code.cove.policy import normalize_public_provider, public_to_fcc_provider
from free_claude_code.cove.security import require_cove_admin, require_cove_gateway
from free_claude_code.cove.service import CoveService

from .dependencies import get_services

router = APIRouter()


def _admin_no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


async def _provider_access(request: Request):
    # Single-worker FCC. The request-scoped dependency covers streamed responses
    # until they close, and refuses concurrent edits instead of queuing stale ones.
    service = get_cove_service(request)
    editing = request.method == "POST" and "/admin/providers/" in request.url.path
    if service.editing_providers:
        raise HTTPException(409, "A provider update is in progress. Refresh and try again.")
    if editing:
        service._provider_change_idle()
        service.editing_providers = True
    else:
        service.active_requests += 1
    try:
        yield
    finally:
        if editing:
            service.editing_providers = False
        else:
            service.active_requests -= 1


admin_router = APIRouter(dependencies=[Depends(require_cove_admin), Depends(_admin_no_store), Depends(_provider_access)])
gateway_router = APIRouter(dependencies=[Depends(require_cove_gateway), Depends(_provider_access)])


def get_cove_service(request: Request) -> CoveService:
    existing = getattr(request.app.state, "cove_service", None)
    if isinstance(existing, CoveService):
        return existing
    root_env = os.environ.get("COVE_FCC_STATE_DIR", "").strip()
    service = CoveService(store_root=Path(root_env) if root_env else None)
    request.app.state.cove_service = service
    return service


def _public_provider_or_400(raw: str) -> str:
    try:
        return normalize_public_provider(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@admin_router.get("/cove/admin/status")
async def cove_status(
    request: Request,
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    settings = services.requests.current_settings()
    cove.bind_settings(settings)
    routing = cove.routing_payload(services)
    connections = routing.get("connections") or cove.provider_connections(services, settings)
    return {
        "status": "running",
        "router": "free-claude-code",
        "freeOnly": True,
        "providerMode": cove.provider_mode,
        "liveAllowed": cove.live_allowed,
        "connections": connections,
        "engines": cove.activity_payload(services, routing=routing)["engines"],
        "modelsReady": sum(1 for m in routing["models"] if m["ready"]),
        "combos": len(routing["combos"]),
    }


@admin_router.get("/cove/admin/providers")
async def list_providers(
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    connections = cove.provider_connections(services)
    from free_claude_code.cove.free_provider_directory import PROVIDER_RESEARCH
    return {"providers": connections, "connections": connections, "researchProviders": [{"name": n, "url": u, "reason": r} for n,u,r in PROVIDER_RESEARCH]}


@admin_router.post("/cove/admin/providers/connect")
async def connect_provider(
    body: dict[str, Any],
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    return await cove.connect_provider(services, body)


@admin_router.post("/cove/admin/providers/disconnect")
async def disconnect_provider(
    body: dict[str, Any],
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    return await cove.disconnect_provider(services, body)


@admin_router.post("/cove/admin/providers/reconnect")
async def reconnect_provider(body: dict[str, Any], services: ApiServices = Depends(get_services), cove: CoveService = Depends(get_cove_service)) -> JsonObject:
    return await cove.reconnect_provider(services, body)


@admin_router.post("/cove/admin/providers/delete")
async def delete_provider(body: dict[str, Any], services: ApiServices = Depends(get_services), cove: CoveService = Depends(get_cove_service)) -> JsonObject:
    return await cove.delete_provider(services, body)


@admin_router.get("/cove/admin/routing")
async def routing_state(
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    return cove.routing_payload(services)


class RouteSelectPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: str
    mode: str = "chat"


@admin_router.post("/cove/admin/routing/select")
async def select_route(
    payload: RouteSelectPayload,
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    if payload.mode not in {"chat", "code"}:
        raise HTTPException(status_code=422, detail="mode must be chat or code")
    route = cove.normalize_route_model(payload.profile)
    # Validate with CoveModelRouter (also rejects paid or unconfigured selections).
    from free_claude_code.cove.router import CoveModelRouter

    try:
        resolved = CoveModelRouter(cove.settings_of(services), cove).resolve(route)
    except ApplicationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    cove.store.set_selected(payload.mode, payload.profile)
    return {
        "selected": {
            "profile": payload.profile,
            "route": route,
            "primary": resolved.primary.provider_model_ref,
        }
    }


@admin_router.post("/cove/admin/routing/validate")
async def validate_engine_route(
    body: dict[str, Any],
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    cove.sync_subscription_models(services)
    engine = str(body.get("engine") or "").strip()
    model = str(body.get("model") or "").strip()
    if body.get("plan") is True:
        return cove.plan_code_route(cove.settings_of(services), engine, model)
    return cove.validate_route_pair(cove.settings_of(services), engine, model)


@admin_router.post("/cove/admin/routing/combos")
@admin_router.put("/cove/admin/routing/combos")
async def save_combo(
    body: dict[str, Any],
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    return cove.save_combo(services, body)


@admin_router.delete("/cove/admin/routing/combos/{combo_id}")
async def delete_combo(
    combo_id: str,
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    removed = cove.store.delete_combo(combo_id)
    return {"deleted": removed, "id": combo_id}


@admin_router.get("/cove/admin/routing/catalog")
async def routing_catalog(
    connection: str = Query(default="open_router"),
    search: str = Query(default="", max_length=200),
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    try:
        public_key = normalize_public_provider(connection)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    settings = cove.settings_of(services)
    cove.bind_settings(settings)
    models, excluded = cove.free_models_for(services, public_key, settings)
    query = search.strip().casefold()
    if query:
        models = [
            m for m in models
            if query in str(m["model"]).casefold() or query in str(m["id"]).casefold()
        ]
    conn = next(
        (p for p in cove.provider_connections(services, settings) if p["provider"] == public_key),
        None,
    )
    last_scan = None
    for job in sorted(
        (cove.store.get_job(k) for k in cove.store.snapshot()["jobs"]),
        key=lambda j: str((j or {}).get("created_at")),
        reverse=True,
    ):
        if job and job.get("kind") == "test" and job.get("target") == public_key:
            last_scan = {
                "done": len(job.get("results") or {}),
                "total": job.get("total") or len(job.get("results") or {}) or 1,
                "running": job.get("status") == "running",
                "reason": job.get("message"),
            }
            break
    return {
        "connection": public_key,
        "provider": public_key,
        "models": models,
        "excludedNonFree": excluded,
        "scan": last_scan,
        "connectionState": conn["state"] if conn else "unconfigured",
        "source": cove.provider_mode,
    }


@admin_router.post("/cove/admin/routing/catalog/scan")
async def scan_catalog(
    body: dict[str, Any],
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    connection = str(body.get("connection") or "open_router")
    capability = str(body.get("capability") or "chat")
    return await cove.run_test_job(
        services,
        {"kind": "provider", "id": connection, "capability": capability},
        wait=False,
    )


@admin_router.post("/cove/admin/routing/catalog/add")
async def add_catalog_model(
    body: dict[str, Any],
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    public_key = _public_provider_or_400(str(body.get("connection") or ""))
    fcc_id = public_to_fcc_provider(public_key)
    raw_model = str(body.get("model") or "").strip()
    ref = raw_model if "/" in raw_model and raw_model.split("/", 1)[0] == fcc_id else f"{fcc_id}/{raw_model}"
    from free_claude_code.cove.policy import evaluate_route, live_chat_passed

    el = evaluate_route(cove.settings_of(services), ref, store=cove.store)
    if not el.free:
        raise HTTPException(
            status_code=422,
            detail={"code": "MODEL_NOT_FREE", "message": el.reason},
        )
    if not el.configured:
        raise HTTPException(
            status_code=422,
            detail={"code": "PROVIDER_NOT_CONFIGURED", "message": el.reason},
        )
    if not el.capabilities.get("chat") or not live_chat_passed(ref, cove.store):
        raise HTTPException(
            status_code=422,
            detail={"code": "LIVE_CHAT_TEST_REQUIRED", "message": "Pass a live chat test for this exact free model before adding it."},
        )
    cove.store.add_profile(ref)
    return {"added": True, "ref": ref, "profile": f"model:{ref}"}


def _quota_view(cove: CoveService, settings) -> list[dict[str, Any]]:
    from free_claude_code.cove.policy import PROVIDER_LABELS
    rows = cove.quotas.build(settings, None, cove.store)
    from free_claude_code.cove.quotas import numeric_quota
    from datetime import datetime, UTC
    for row in list(rows):
        if row.get("kind") in {"provider_meter", "disconnected", "openrouter"}:
            continue
        flags=cove.store.provider_state(str(row.get("provider")))
        items=flags.get("dashboard_quota_readings",{})
        if isinstance(items,dict) and items:
            for q in items.values():
                try:
                    stamp=datetime.fromisoformat(q["fetchedAt"])
                    age=(datetime.now(UTC)-stamp).total_seconds()
                    nums=numeric_quota(q["used"],q["limit"])
                    if nums is None or age<0 or age>86400*7:continue
                    rows.append({**row,**nums,"model":q.get("model"),"unit":q["unit"],"source":"admin-dashboard-snapshot",
                        "kind":"dashboard_snapshot","availability":"manual snapshot","fetchedAt":stamp.isoformat(),
                        "detail":"Dashboard reading entered by Cove admin; not a live API meter.","stale":age>600})
                except (TypeError,ValueError,KeyError,AttributeError):continue
    for row in rows:
        provider = str(row.get("provider") or "")
        label = str(cove.store.provider_state(provider).get("guarded_account_family") or PROVIDER_LABELS.get(provider, provider)).lower()
        # A link to the provider's own UI is not a claimed quota reading.
        if "google" in label or provider == "google":
            row["dashboardUrl"] = "https://aistudio.google.com/"
        elif "cloudflare" in label or provider == "cloudflare":
            row["dashboardUrl"] = "https://dash.cloudflare.com/"
        elif "openrouter" in label or provider == "open_router":
            row["dashboardUrl"] = "https://openrouter.ai/settings/keys"
        elif provider in {"clod", "modelscope", "nvidia_nim", "cohere"}:
            row["dashboardUrl"] = {
                "clod": "https://app.clod.io/",
                "modelscope": "https://modelscope.cn/my/myaccesstoken",
                "nvidia_nim": "https://build.nvidia.com/settings",
                "cohere": "https://dashboard.cohere.com/",
            }[provider]
        fcc_id = public_to_fcc_provider(provider)
        row["cooldownSeconds"] = max(
            (cove.cooldown_remaining(ref) for ref in cove._cooldowns if ref.startswith(fcc_id + "/")), default=0
        )
    return rows


def _subscription_status_projection(status, cove, services):
    state=status.as_dict()
    out={"enabled":cove.subscription_enabled,"connected":bool(state.get("connected")),"state":state.get("state","disconnected"),
        "models":cove.subscription_rows(services),"subscriptionOnly":True}
    if state.get("state")=="connecting" and state.get("mode")=="device" and state.get("verification_url")=="https://auth.openai.com/codex/device":
        code=state.get("user_code")
        if isinstance(code,str) and len(code)<=32:
            out.update({"verificationUrl":state["verification_url"],"userCode":code,"expiresAt":state.get("expires_at")})
    if state.get("state")=="error":out["message"]="Native FCC sign-in failed or expired. Retry from the Connect button."
    return out

@admin_router.get("/cove/admin/subscription")
async def subscription_status(services:ApiServices=Depends(get_services),cove:CoveService=Depends(get_cove_service)):
    if not cove.subscription_enabled:return {"enabled":False,"connected":False,"state":"disabled","models":[]}
    status=await services.admin.connected_account_status("openai")
    return _subscription_status_projection(status,cove,services)

@admin_router.post("/cove/admin/subscription/connect")
async def subscription_connect(services:ApiServices=Depends(get_services),cove:CoveService=Depends(get_cove_service)):
    from free_claude_code.application.connected_accounts import ConnectedAccountLoginMode
    if not cove.subscription_enabled:raise HTTPException(403,"Subscription connection is not enabled.")
    try:
        status=await services.admin.start_connected_account_login("openai",ConnectedAccountLoginMode.DEVICE)
    except Exception:raise HTTPException(502,"Native FCC device sign-in could not start.") from None
    return _subscription_status_projection(status,cove,services)

@admin_router.post("/cove/admin/subscription/cancel")
async def subscription_cancel(services:ApiServices=Depends(get_services),cove:CoveService=Depends(get_cove_service)):
    if not cove.subscription_enabled:raise HTTPException(403,"Subscription connection is not enabled.")
    status=await services.admin.cancel_connected_account_login("openai")
    return _subscription_status_projection(status,cove,services)

@admin_router.post("/cove/admin/subscription/disconnect")
async def subscription_disconnect(services:ApiServices=Depends(get_services),cove:CoveService=Depends(get_cove_service)):
    if not cove.subscription_enabled:raise HTTPException(403,"Subscription connection is not enabled.")
    status=await services.admin.disconnect_connected_account("openai")
    return _subscription_status_projection(status,cove,services)

@admin_router.get("/cove/admin/quotas")
async def quotas(
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    settings = cove.settings_of(services)
    return {"quotas": _quota_view(cove, settings), "source": cove.provider_mode}


@admin_router.post("/cove/admin/quotas/snapshot")
async def save_dashboard_quota(body: dict[str, Any], services: ApiServices = Depends(get_services),cove: CoveService=Depends(get_cove_service)) -> JsonObject:
    from datetime import datetime,UTC
    from free_claude_code.cove.quotas import numeric_quota
    from free_claude_code.cove.policy import evaluate_route
    if set(body)!={"provider","model","unit","used","limit"}:
        raise HTTPException(422,"Invalid quota snapshot fields.")
    provider,model,unit=body["provider"],body["model"],body["unit"]
    settings=cove.settings_of(services)
    accounts=cove.provider_connections(services,settings)
    if not isinstance(provider,str) or not any(a["provider"]==provider and a["configured"] for a in accounts):
        raise HTTPException(422,"Select a configured provider account.")
    if not isinstance(model,str) or len(model)>160 or unit not in ("requests/minute","requests/day","tokens/minute","tokens/day","neurons/day"):
        raise HTTPException(422,"Select a verified model and supported quota unit.")
    if model and not evaluate_route(settings,provider+"/"+model,store=cove.store).free:
        raise HTTPException(422,"The snapshot model is not an eligible free model for this account.")
    nums=numeric_quota(body["used"],body["limit"])
    if nums is None:raise HTTPException(422,"Enter a numeric used value and positive quota limit from the provider dashboard.")
    flags=cove.store.provider_state(provider); rows=flags.get("dashboard_quota_readings",{})
    rows=rows if isinstance(rows,dict) else {}
    rows[model+"|"+unit]={**nums,"model":model or None,"unit":unit,"fetchedAt":datetime.now(UTC).isoformat()}
    if len(rows)>50: rows=dict(list(rows.items())[-50:])
    cove.store.set_provider_state(provider,{"dashboard_quota_readings":rows})
    return {"saved":True,"source":"admin-dashboard-snapshot"}

@admin_router.post("/cove/admin/quotas/refresh")
async def quotas_refresh(
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    settings = cove.settings_of(services)
    connected = cove.store.provider_state("open_router")
    refresh = await cove.quotas.refresh_openrouter_key(settings, live_allowed=cove.live_allowed and not connected.get("disconnected") and bool(connected.get("free_confirmed")))
    return {"quotas": _quota_view(cove, settings), "refresh": refresh, "source": cove.provider_mode}


@admin_router.post("/cove/admin/testing/run")
async def testing_run(
    body: dict[str, Any],
    wait: bool = Query(default=False),
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    return await cove.run_test_job(services, body, wait=wait)


@admin_router.get("/cove/admin/activity")
async def activity(
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    return cove.activity_payload(services)


@admin_router.get("/cove/admin/engines")
async def engines(
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    return {"engines": cove.activity_payload(services)["engines"]}


# ----- OpenAI / Anthropic / Responses compatible Cove gateway routes -----


@gateway_router.get("/cove/v1/models", response_model=None)
async def cove_models(
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> JsonObject:
    payload = cove.openai_models_list(services)
    return payload


@gateway_router.post("/cove/v1/chat/completions", response_model=None)
async def cove_chat_completions(
    request: Request,
    request_data: ChatRequest,
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> Response:
    engine = request.headers.get("x-cove-engine", "chat")
    response = await cove.execute_chat(
        services,
        request_data,
        raw_headers=request.headers,
        engine=engine,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@gateway_router.post("/cove/v1/messages", response_model=None)
async def cove_messages(
    request: Request,
    request_data: MessagesRequest,
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> Response:
    engine = request.headers.get("x-cove-engine", "claude")
    response = await cove.execute_messages(
        services,
        request_data,
        raw_headers=request.headers,
        engine=engine,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@gateway_router.post("/cove/v1/responses", response_model=None)
async def cove_responses(
    request: Request,
    request_data: OpenAIResponsesRequest,
    services: ApiServices = Depends(get_services),
    cove: CoveService = Depends(get_cove_service),
) -> Response:
    engine = request.headers.get("x-cove-engine", "codex")
    response = await cove.execute_responses(
        services,
        request_data,
        raw_headers=request.headers,
        engine=engine,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@gateway_router.post("/cove/v1/gemini", response_model=None)
async def cove_gemini(request: Request, body: dict[str,Any],
    services: ApiServices = Depends(get_services), cove: CoveService = Depends(get_cove_service)) -> Response:
    # Host broker only forwards a pinned route; this gateway revalidates free eligibility.
    if request.headers.get("x-cove-engine") != "antigravity" or set(body) != {"model","request","stream"}:
        raise HTTPException(422, detail="Invalid scoped Gemini gateway request.")
    if not isinstance(body["model"],str) or not body["model"].startswith("cove:model:") or not isinstance(body["request"],dict) or type(body["stream"]) is not bool or "model" in body["request"]:
        raise HTTPException(422, detail="Gemini route must be explicit and pinned.")
    try:
        data = GeminiRequest.model_validate({**body["request"], "model":body["model"]})
    except ValidationError:
        raise HTTPException(422, detail="Invalid Gemini generation payload.") from None
    response = await cove.execute_gemini(services, data, streaming=body["stream"], raw_headers=request.headers)
    response.headers["Cache-Control"] = "no-store"
    return response


router.include_router(admin_router)
router.include_router(gateway_router)
