"""Authenticated Open WebUI / FCC Cove integration endpoints.

Mounted at ``/api/v1/cove`` in ``open_webui.main``. Reuses native Open WebUI
session/auth dependencies (``get_verified_user`` for user surfaces and
``get_admin_user`` for shared provider/combo administration). Server-side FCC
bearer tokens are held only by ``FccPrivateAdapter`` and never sent to browsers.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
import re
import json
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, StrictBool, Field

from open_webui.cove.adapter import FccAdapterError, FccPrivateAdapter
from open_webui.cove.config import COVE_ENGINES, ENGINE_LABELS, cove_data_root, cove_sandbox_timeout
from open_webui.cove.paths import clean_relative_path, confined_path
from open_webui.cove.service import CoveOrchestrator, CoveServiceError, static_preview_check
from open_webui.cove.store import CoveWorkspaceStore
from open_webui.cove.host_diagnostics import permitted as diagnostics_permitted, requested as diagnostics_requested, collect as collect_host_diagnostics
from open_webui.cove.deploy_requests import review as deployment_review, approve as deployment_approve, cancel as deployment_cancel
from open_webui.utils.auth import get_admin_user, get_verified_user
from open_webui.cove.managed_deployment import ManagedDeployer, available as managed_available

def _no_store(response: Response) -> None:
    response.headers['Cache-Control'] = 'no-store'


async def _reserve_provider_edit(request: Request, admin=Depends(get_admin_user)):
    orch = get_cove_orchestrator(request)
    if (getattr(orch, '_provider_edit', False) or getattr(orch, '_submitting', 0)
            or any(not task.done() for task in getattr(orch, '_tasks', {}).values())):
        raise HTTPException(409, 'Wait for active Cove work to finish before changing connections.')
    orch._provider_edit = True
    try:
        yield
    finally:
        orch._provider_edit = False


async def _reserve_submission(request: Request, user=Depends(get_verified_user)):
    orch = get_cove_orchestrator(request)
    if getattr(orch, '_provider_edit', False):
        raise HTTPException(409, 'Provider update in progress. Try again after it finishes.')
    orch._submitting = getattr(orch, '_submitting', 0) + 1
    try:
        yield
    finally:
        orch._submitting -= 1


router = APIRouter(dependencies=[Depends(_no_store)])


def get_cove_orchestrator(request: Request) -> CoveOrchestrator:
    orch = getattr(request.app.state, 'cove_orchestrator', None)
    if isinstance(orch, CoveOrchestrator):
        return orch
    store = CoveWorkspaceStore(cove_data_root())
    adapter = FccPrivateAdapter()
    orch = CoveOrchestrator(store, adapter)
    request.app.state.cove_orchestrator = orch
    return orch


def get_cove_adapter(orch: CoveOrchestrator = Depends(get_cove_orchestrator)) -> FccPrivateAdapter:
    return orch.adapter


def _raise(exc: Exception) -> None:
    if isinstance(exc, HTTPException):
        raise exc
    if isinstance(exc, FccAdapterError):
        raise HTTPException(
            status_code=exc.status_code,
            detail={'code': exc.code, 'message': exc.message},
        ) from None
    if isinstance(exc, CoveServiceError):
        raise HTTPException(
            status_code=exc.status_code,
            detail={'code': exc.code, 'message': exc.message, **exc.extra},
        ) from None
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=422, detail={'code': 'INVALID_INPUT', 'message': str(exc)}) from None
    if isinstance(exc, (KeyError, FileNotFoundError)):
        raise HTTPException(status_code=404, detail={'code': 'NOT_FOUND', 'message': 'Requested item was not found.'}) from None
    raise exc


async def _call(coro):
    try:
        return await coro
    except Exception as exc:
        _raise(exc)


# ----- Session & status (native Open WebUI auth; no separate staging token) -----


@router.get('/session')
async def cove_session(user=Depends(get_verified_user)):
    return {
        'authenticated': True,
        'user': {'name': user.name, 'role': user.role},
        'authMode': 'open-webui-native-session',
        'providerMode': None,
    }


@router.delete('/session')
async def cove_session_close():
    # Do not log the user out of native Open WebUI from the staging-style panel.
    return {
        'signedOut': False,
        'note': 'Cove uses native Open WebUI authentication. Sign out from the main Open WebUI menu.',
    }


@router.get('/status')
async def cove_status(
    user=Depends(get_verified_user),
    adapter: FccPrivateAdapter = Depends(get_cove_adapter),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    st = await _call(adapter.admin_status())
    model_engines = st.get('engines') or {}
    if not model_engines:
        activity = await _call(adapter.activity())
        model_engines = activity.get('engines') or {}
    store = orch.store
    mode_pref = {
        'chat': store.get_pref(user.id, 'chat'),
        'code': store.get_pref(user.id, 'code'),
    }
    selected_profile = mode_pref['chat'] or (st.get('selected') or {}).get('profile')
    models_ready = int(st.get('modelsReady') or 0)

    def _cli_status_safe(eng: str) -> dict[str, Any]:
        try:
            return orch.cli_runner.provisioning_status(eng, verify_runtime=True)
        except Exception as exc:
            return {
                'engine': eng, 'available': False, 'code': 'CLI_STATUS_CHECK_ERROR',
                'reason': f'CLI readiness check failed ({type(exc).__name__}). Engine disabled; never substituted.',
                'missing': ['cli_status_check'], 'executionMode': 'cc-clone' if eng == 'claude' else 'official-cli',
            }

    cli_claude = _cli_status_safe('claude')
    cli_codex = _cli_status_safe('codex')
    cli_opencode = _cli_status_safe('opencode')
    cli_antigravity = _cli_status_safe('antigravity')

    def _merge_engine(avail: dict[str, Any], model_info: dict[str, Any], implementation: str) -> dict[str, Any]:
        cli_ok = bool(avail.get('available'))
        model_ok = bool((model_info or {}).get('available'))
        combined = cli_ok and model_ok
        if not cli_ok:
            reason = avail.get('reason') or 'Official CLI runtime is not provisioned.'
        elif not model_ok:
            reason = (model_info or {}).get('reason') or 'No ready tool-capable free model configured yet.'
        else:
            reason = avail.get('reason') or f'{implementation} ready.'
            if avail.get('engine') == 'codex':
                reason += ' Live file-creation test pending: free providers rate-limited or rejected tool-call conversion; runtime preflight is not a completed build.'
        return {
            **avail,
            'available': combined,
            'modelEligibilityReady': model_ok,
            'implementation': implementation,
            'allowedProfiles': (model_info or {}).get('allowedProfiles', []),
            'reason': reason,
        }

    engines = {
        'claude': _merge_engine(cli_claude, model_engines.get('claude') or {}, 'cc-clone-bwrap-sandbox'),
        'codex': _merge_engine(cli_codex, model_engines.get('codex') or {}, 'official-codex-cli-bwrap-sandbox'),
        'opencode': _merge_engine(cli_opencode, model_engines.get('opencode') or {}, 'official-opencode-cli-bwrap-sandbox'),
        'antigravity': _merge_engine(cli_antigravity, model_engines.get('antigravity') or {}, 'official-antigravity-cli-bwrap-sandbox'),
    }

    blockers: list[dict[str, Any]] = []
    if not st.get('liveAllowed'):
        blockers.append({
            'severity': 'info',
            'title': 'Synthetic fixture / offline mode',
            'detail': st.get('provider', {}).get('label') or 'Provider calls are labelled fixture/unverified until live provider access is explicitly authorized.',
        })
    if models_ready == 0:
        blockers.append({
            'severity': 'block',
            'title': 'No ready free models configured yet',
            'detail': 'Connect an OpenRouter, Google AI Studio or Cloudflare free-tier account (or explicit loopback local model) in Provider Routing. Paid routes are never enabled.',
        })
    for eng in ('claude', 'codex', 'opencode', 'antigravity'):
        if not (engines.get(eng) or {}).get('available'):
            blockers.append({
                'severity': 'warn',
                'title': f"{ENGINE_LABELS[eng]} engine unavailable (disabled with specific reason)",
                'detail': (engines.get(eng) or {}).get('reason') or 'Model and engine will never be substituted.',
            })

    provider_mode = st.get('providerMode') or 'fixture'
    return {
        **st,
        'mode': 'openwebui-cove',
        'scope': 'loopback-openwebui-fcc',
        'providerMode': provider_mode,
        'providerCalls': 0,  # status endpoint itself does not trigger inference calls
        'workspaceIsolation': 'per-user/per-project directory under Open WebUI DATA_DIR/cove with traversal and symlink checks',
        'routerReady': True,
        'nextReady': True,
        'openwebui': True,
        'chromium': False,
        'engines': {
            **engines,
            'chat': {'available': models_ready > 0, 'implementation': 'native-openwebui-fcc-chat-completions', 'reason': None if models_ready else 'No ready free chat model.'},
        },
        'selected': {'profile': selected_profile, 'label': selected_profile},
        'selectedByMode': mode_pref,
        'blockers': blockers,
        'freeOnly': True,
        'cliEngines': {'claude': cli_claude, 'codex': cli_codex, 'opencode': cli_opencode, 'antigravity': cli_antigravity},
        'branding': 'Open WebUI v0.14.3 (upstream license and branding preserved)',
    }


@router.get('/settings')
async def cove_settings(user=Depends(get_verified_user)):
    return {
        'limits': {'chatChars': 200000, 'bodyBytes': 1200000 * 10, 'uploads': 10, 'sandboxTimeoutSec': int(cove_sandbox_timeout())},
        'store': {
            'encrypted': False,
            'location': 'DATA_DIR/cove (workspace files + metadata JSON). Provider API keys are stored only by FCC managed .env, never in Open WebUI or browser storage.',
        },
        'rollback': (
            'Stop only the staging Cove and Cove Router processes for this branch. Check out your previous verified Git commit '
            '(e.g. baseline 57059d8) in the Cove repository, rebuild the frontend, and restore the isolated staging data directory '
            'snapshot if needed. Do not modify production ports 4174/4175.'
        ),
        'engines': list(COVE_ENGINES),
    }


# ----- Providers, routing, catalog -----


@router.get('/providers')
async def list_providers(user=Depends(get_verified_user), adapter: FccPrivateAdapter = Depends(get_cove_adapter)):
    return await _call(adapter.list_providers())


@router.post('/providers/connect', dependencies=[Depends(_reserve_provider_edit)])
async def connect_provider(
    body: dict[str, Any],
    admin=Depends(get_admin_user),
    adapter: FccPrivateAdapter = Depends(get_cove_adapter),
):
    # Admin-only shared provider credential management. Key is forwarded server-to-server
    # over loopback and never returned or stored in Open WebUI.
    body = dict(body or {})
    body.pop('freeConfirmedText', None)
    return await _call(adapter.connect_provider(body))


@router.post('/providers/disconnect', dependencies=[Depends(_reserve_provider_edit)])
async def disconnect_provider(
    body: dict[str, Any],
    admin=Depends(get_admin_user),
    adapter: FccPrivateAdapter = Depends(get_cove_adapter),
):
    return await _call(adapter.disconnect_provider(body))


@router.post('/providers/reconnect', dependencies=[Depends(_reserve_provider_edit)])
async def reconnect_provider(body: dict[str, Any], admin=Depends(get_admin_user), adapter: FccPrivateAdapter = Depends(get_cove_adapter)):
    return await _call(adapter.reconnect_provider(body))


@router.post('/providers/delete', dependencies=[Depends(_reserve_provider_edit)])
async def delete_provider(body: dict[str, Any], admin=Depends(get_admin_user), adapter: FccPrivateAdapter = Depends(get_cove_adapter)):
    return await _call(adapter.delete_provider(body))


def _route_tables(routing: dict[str, Any]) -> dict[str, Any]:
    chat_routes: dict[str, str] = {}
    code_routes: dict[str, str] = {}
    profiles: list[dict[str, Any]] = []
    for m in routing.get('models') or []:
        prof = m.get('profile') or f"model:{m['id']}"
        label = f"{m.get('name') or m['id']}"
        if m.get('ready'):
            chat_routes[prof] = label
            profiles.append({'profile': prof, 'kind': 'model', 'model': m['id'], 'label': label, 'ready': True})
        if m.get('ready') and m.get('codeEnabled'):
            code_routes[prof] = label
    for c in routing.get('combos') or []:
        prof = c.get('profile') or f"combo:{c['id']}"
        label = f"Combo · {c.get('name') or c['id']} ({c.get('strategy') or 'priority'})"
        if c.get('enabled', True) and c.get('ready', True):
            chat_routes[prof] = label
            if c.get('targets'):
                code_routes[prof] = label
            profiles.append({
                'profile': prof,
                'kind': 'combo',
                'model': ' → '.join(str(t.get('model')) for t in (c.get('targets') or []) if t.get('model')),
                'label': label,
            })
    for m in routing.get('subscriptionModels') or []:
        if not m.get('ready') or not str(m.get('profile','')).startswith('cove:subscription:openai/'): continue
        prof=m['profile']; label=str(m['name'])+' · ChatGPT subscription'
        chat_routes[prof]=label
        profiles.append({'profile':prof,'kind':'subscription','model':m['id'],'label':label,'ready':True})
    out = dict(routing)
    out['chatRoutes'] = chat_routes
    out['routes'] = code_routes
    out['profiles'] = profiles
    return out


@router.get('/routing')
async def get_routing(user=Depends(get_verified_user), adapter: FccPrivateAdapter = Depends(get_cove_adapter)):
    data = await _call(adapter.routing())
    return _route_tables(data)


class RouteSelectBody(BaseModel):
    profile: str
    mode: str = 'chat'


@router.post('/routing/select')
async def select_route(
    body: RouteSelectBody,
    user=Depends(get_verified_user),
    adapter: FccPrivateAdapter = Depends(get_cove_adapter),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    if body.mode not in {'chat', 'code'}:
        raise HTTPException(status_code=422, detail={'code': 'INVALID_MODE', 'message': 'mode must be chat or code'})
    profile = (body.profile or '').strip()
    if not profile:
        raise HTTPException(status_code=400, detail={'code': 'MODEL_REQUIRED', 'message': 'Select a free route profile.'})
    route_model = profile
    if profile.startswith('model:') and not profile.startswith('cove:model:'):
        route_model = 'cove:model:' + profile[len('model:'):]
    elif profile.startswith('combo:') and not profile.startswith('cove:combo:'):
        route_model = 'cove:combo:' + profile[len('combo:'):]
    engine = 'chat' if body.mode == 'chat' else 'claude'
    verdict = await _call(adapter.validate_route(engine, route_model))
    if not verdict.get('ok'):
        raise HTTPException(
            status_code=422,
            detail={
                'code': verdict.get('code') or 'ENGINE_MODEL_UNSUPPORTED',
                'message': verdict.get('reason') or 'Route rejected by free-only policy.',
                'codeLabel': 'paid-route-blocked' if verdict.get('code') == 'MODEL_NOT_FREE' else verdict.get('code'),
            },
        )
    # Per-user preference; never silently changes another user's route or global paid fallback.
    orch.store.set_pref(user.id, body.mode, profile)
    return {'selected': {'profile': profile, 'route': route_model, 'label': profile, 'mode': body.mode}}


@router.post('/routing/combos')
async def save_combo(
    body: dict[str, Any],
    admin=Depends(get_admin_user),
    adapter: FccPrivateAdapter = Depends(get_cove_adapter),
):
    return await _call(adapter.save_combo(body))


@router.delete('/routing/combos/{combo_id}')
async def delete_combo(
    combo_id: str,
    admin=Depends(get_admin_user),
    adapter: FccPrivateAdapter = Depends(get_cove_adapter),
):
    return await _call(adapter.delete_combo(combo_id))


@router.get('/routing/catalog')
async def routing_catalog(
    connection: str = Query(default='open_router'),
    search: str = Query(default=''),
    user=Depends(get_verified_user),
    adapter: FccPrivateAdapter = Depends(get_cove_adapter),
):
    return await _call(adapter.routing_catalog(connection, search))


@router.post('/routing/catalog/scan')
async def routing_catalog_scan(
    body: dict[str, Any],
    user=Depends(get_verified_user),
    adapter: FccPrivateAdapter = Depends(get_cove_adapter),
):
    connection = str((body or {}).get('connection') or 'open_router')
    return await _call(adapter.run_test({'kind': 'provider', 'id': connection, 'capability': str((body or {}).get('capability') or 'chat')}, wait=False))


@router.post('/routing/catalog/add')
async def routing_catalog_add(
    body: dict[str, Any],
    admin=Depends(get_admin_user),
    adapter: FccPrivateAdapter = Depends(get_cove_adapter),
):
    return await _call(adapter.add_catalog_model(body))


@router.post('/routing/validate')
async def validate_engine_route(
    body: dict[str, Any],
    user=Depends(get_verified_user),
    adapter: FccPrivateAdapter = Depends(get_cove_adapter),
):
    return await _call(adapter.validate_route(str(body.get('engine') or ''), str(body.get('model') or '')))


@router.get('/models')
async def cove_models(user=Depends(get_verified_user), adapter: FccPrivateAdapter = Depends(get_cove_adapter)):
    return await _call(adapter.models())


# ----- Quotas, testing, activity -----


@router.get('/subscription')
async def subscription_status(admin=Depends(get_admin_user),adapter:FccPrivateAdapter=Depends(get_cove_adapter)):
    return await _call(adapter.subscription_status())

@router.post('/subscription/{action}')
async def subscription_action(action:str,admin=Depends(get_admin_user),adapter:FccPrivateAdapter=Depends(get_cove_adapter)):
    if action not in ('connect','cancel','disconnect'): raise HTTPException(422,'Unsupported subscription action')
    return await _call(adapter.subscription_action(action))

@router.get('/quotas')
async def get_quotas(
    refresh: bool = Query(default=False),
    user=Depends(get_verified_user),
    adapter: FccPrivateAdapter = Depends(get_cove_adapter),
):
    return await _call(adapter.quotas(refresh=refresh))


@router.post('/quotas/snapshot')
async def save_quota_snapshot(body: dict[str,Any], admin=Depends(get_admin_user), adapter: FccPrivateAdapter=Depends(get_cove_adapter)):
    return await _call(adapter.save_quota_snapshot(body))

@router.post('/quotas/refresh')
async def refresh_quotas(user=Depends(get_verified_user), adapter: FccPrivateAdapter = Depends(get_cove_adapter)):
    return await _call(adapter.quotas(refresh=True))


@router.get('/activity')
async def get_activity(user=Depends(get_verified_user), adapter: FccPrivateAdapter = Depends(get_cove_adapter)):
    return await _call(adapter.activity())


@router.post('/testing/run')
async def testing_run(
    body: dict[str, Any],
    wait: bool = Query(default=False),
    user=Depends(get_verified_user),
    adapter: FccPrivateAdapter = Depends(get_cove_adapter),
):
    clean = dict(body or {})
    clean.setdefault('kind', 'model')
    clean.setdefault('capability', 'chat')
    return await _call(adapter.run_test(clean, wait=wait))


# ----- Jobs: Chat & Code -----


class JobSendBody(BaseModel):
    profile: str | None = None
    model: str | None = None
    engine: str | None = None
    text: str
    id: str | None = None
    uploads: list[dict[str, Any]] | None = None
    operation_id: str | None = None
    operationId: str | None = None


@router.get('/chats')
async def list_chats(mode: str = Query(default='chat'), user=Depends(get_verified_user), orch: CoveOrchestrator = Depends(get_cove_orchestrator)):
    if mode not in {'chat', 'code'}:
        raise HTTPException(status_code=422, detail='mode must be chat or code')
    return {'chats': orch.store.list_projects(user.id, mode=mode)}


@router.get('/chat')
async def get_chat(id: str = Query(...), user=Depends(get_verified_user), orch: CoveOrchestrator = Depends(get_cove_orchestrator)):
    view = await orch.get_chat_view(user.id, id)
    if view is None:
        raise HTTPException(status_code=404, detail={'code': 'PROJECT_NOT_FOUND', 'message': 'Conversation not found.'})
    return {'chat': view, 'chats': orch.store.list_projects(user.id, mode=view.get('mode'))}


@router.get('/build')
async def get_build(id: str = Query(...), user=Depends(get_verified_user), orch: CoveOrchestrator = Depends(get_cove_orchestrator)):
    view = await orch.get_chat_view(user.id, id)
    if view is None:
        raise HTTPException(status_code=404, detail={'code': 'PROJECT_NOT_FOUND', 'message': 'Build not found.'})
    return {'chat': view, 'chats': orch.store.list_projects(user.id, mode=view.get('mode'))}


@router.post('/chat/send', dependencies=[Depends(_reserve_submission)])
async def send_chat(
    body: JobSendBody,
    user=Depends(get_verified_user),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    op = body.operation_id or body.operationId
    return await _call(
        orch.submit_job(
            user,
            engine=body.engine or 'chat',
            model=body.model,
            profile=body.profile,
            prompt=body.text,
            project_id=body.id,
            uploads=body.uploads,
            operation_id=op,
            mode='chat',
        )
    )


@router.post('/code/send', dependencies=[Depends(_reserve_submission)])
async def send_code(
    request: Request,
    body: JobSendBody,
    user=Depends(get_verified_user),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    project = orch.store.get_project(user.id, body.id) if body.id else None
    if diagnostics_requested(body.text) or (project or {}).get('hostDiagnosticsEnabled'):
        _project_mutation(request)
    op = body.operation_id or body.operationId
    return await _call(
        orch.submit_job(
            user,
            engine=body.engine or 'claude',
            model=body.model,
            profile=body.profile,
            prompt=body.text,
            project_id=body.id,
            uploads=body.uploads,
            operation_id=op,
            mode='code',
        )
    )


class StopBody(BaseModel):
    id: str


@router.post('/chat/stop')
@router.post('/code/stop')
async def stop_job(
    body: StopBody,
    user=Depends(get_verified_user),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    return await _call(orch.stop_job(user.id, project_id=body.id))


class RetryBody(BaseModel):
    id: str
    retryKey: str | None = None
    profile: str | None = None
    model: str | None = None
    engine: str | None = None
    operation_id: str | None = None


@router.post('/chat/retry', dependencies=[Depends(_reserve_submission)])
@router.post('/code/retry', dependencies=[Depends(_reserve_submission)])
async def retry_job(
    request: Request,
    body: RetryBody,
    user=Depends(get_verified_user),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    proj = orch.store.get_project(user.id, body.id)
    if proj is None:
        raise HTTPException(status_code=404, detail={'code': 'PROJECT_NOT_FOUND', 'message': 'Project not found.'})
    if request.url.path.endswith('/chat/retry') and proj.get('mode') == 'code':
        raise HTTPException(409, detail={'code': 'RETRY_MODE_MISMATCH', 'message': 'Retry this workspace from Code.'})
    last_user = next((m.get('text') for m in reversed(proj.get('messages') or [])
                      if m.get('role') == 'user'), '') or ''
    if proj.get('mode') == 'code' and (proj.get('hostDiagnosticsEnabled') or diagnostics_requested(last_user)):
        _project_mutation(request)
    if body.retryKey is not None and body.retryKey != proj.get('retryKey'):
        raise HTTPException(
            status_code=409,
            detail={'code': 'RETRY_KEY_MISMATCH', 'message': 'Retry key is stale; reload the conversation before retrying (prevents duplicate jobs).'},
        )
    return await _call(
        orch.retry_job(
            user,
            body.id,
            engine=body.engine,
            model=body.model,
            profile=body.profile,
            operation_id=body.operation_id,
        )
    )


@router.get('/jobs/{job_id}/stream')
async def stream_job_events(
    job_id: str,
    user=Depends(get_verified_user),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    if orch.get_job_state(user.id, job_id) is None:
        raise HTTPException(status_code=404, detail='Job not found.')
    return StreamingResponse(
        orch.stream_job(user.id, job_id),
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'},
    )


# ----- Projects, files, downloads and /deploy previews -----


@router.get('/projects')
async def get_projects(
    chat: str | None = Query(default=None),
    user=Depends(get_verified_user),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    store = orch.store
    chats = store.list_projects(user.id, mode='code')
    target_id = chat or (chats[0]['id'] if chats else None)
    if target_id is None:
        return {'chats': chats, 'chat': None, 'files': [], 'preview': None}
    view = await orch.get_chat_view(user.id, target_id)
    if view is None:
        raise HTTPException(status_code=404, detail={'code': 'PROJECT_NOT_FOUND', 'message': 'Project not found.'})
    pv = None
    rev = store.latest_checkpoint_rev(user.id, target_id)
    if view.get('files'):
        entry = view.get('entry')
        try:
            base = store.snapshot_base_dir(user.id, target_id, rev)
            resolved_entry = None
            if entry:
                try:
                    if confined_path(base, entry, must_exist=True).is_file():
                        resolved_entry = entry
                except (ValueError, FileNotFoundError, OSError):
                    resolved_entry = None
            entry = resolved_entry or store.find_entry(user.id, target_id, base)
            check = static_preview_check(store, user.id, target_id, base)
            pv = {
                'rev': rev,
                'entry': entry,
                'tested': check.get('startup') == 'pass',
                'startup': check.get('startup'),
                'interaction': check.get('interaction'),
                'checked': check.get('checked'),
                'entryUrl': f'/api/v1/cove/projects/{target_id}/deploy/{rev}/{entry}',
            }
        except Exception:
            pv = None
    return {'chats': chats, 'chat': view, 'files': view.get('files') or [], 'preview': pv}


@router.delete('/projects/{project_id}')
async def delete_code_project(
    project_id: str,
    user=Depends(get_verified_user),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    result = await _call(orch.delete_code_project(user.id, project_id))
    for digest, info in list(_TICKETS.items()):
        if info.get('user_id') == user.id and info.get('project_id') == project_id:
            _TICKETS.pop(digest, None)
    return result



# ----- Explicit project capability and managed deployment review -----

def _project_mutation(request: Request):
    # Browser-provided fetch metadata survives the private HTTPS reverse proxy.
    # Reject cross-site, same-site sibling ports, opaque previews and simple forms.
    if (request.headers.get('sec-fetch-site') != 'same-origin'
            or request.headers.get('origin') in (None, '', 'null')
            or request.headers.get('content-type', '').split(';')[0].strip().lower() != 'application/json'):
        raise HTTPException(403, 'Use the signed-in Cove workspace on this origin.')


async def _lookup_managed_admin(owner_id):
    from open_webui.models.users import Users
    return await Users.get_user_by_id(owner_id)


def _managed_deployer(orch):
    # Construct only once on this application event loop; no background task until approval.
    manager = getattr(orch, '_managed_deployer', None)
    if manager is None:
        manager = ManagedDeployer(orch.store)
        orch._managed_deployer = manager
    return manager


class ProjectMutation(BaseModel):
    model_config = {'extra': 'forbid'}


class HostDiagnosticsPreference(ProjectMutation):
    enabled: StrictBool


class DeploymentDecision(ProjectMutation):
    digest: str = Field(pattern=r'^[a-f0-9]{64}$')
    requestId: str = Field(pattern=r'^[a-f0-9]{32}$')


class DeploymentApproval(DeploymentDecision):
    # Older clients and disabled workers grant operator review only.
    managed: StrictBool = False


def _owned_idle_code(orch, user, project_id):
    if getattr(user, 'role', None) != 'admin':
        raise HTTPException(403, 'Administrator approval required.')
    project = orch.store.get_project(user.id, project_id)
    if not project or project.get('mode') != 'code':
        raise HTTPException(404, 'Owned Code workspace not found.')
    if project.get('busy') or project_id in getattr(orch, '_project_busy', {}):
        raise HTTPException(409, 'Finish the active coding job first.')
    return project


@router.put('/projects/{project_id}/host-diagnostics', dependencies=[Depends(_project_mutation)])
async def set_host_diagnostics(project_id: str, body: HostDiagnosticsPreference,
                               user=Depends(get_admin_user), orch=Depends(get_cove_orchestrator)):
    _owned_idle_code(orch, user, project_id)
    if body.enabled and not diagnostics_permitted():
        raise HTTPException(422, 'Host diagnostics unavailable on this installation.')
    project = orch.store.update_project(user.id, project_id, {'hostDiagnosticsEnabled': body.enabled})
    manager = getattr(orch, '_managed_deployer', None)
    if not body.enabled and manager and (manager.entries.get((user.id, project_id)) or {}).get('hostDiagnostics'):
        await asyncio.to_thread(manager.stop, user.id, project_id)
    return {'chat': project}


def _check_mutation(request: Request):
    import os
    _project_mutation(request)
    trusted = os.getenv("COVE_DEPLOY_PUBLIC_ORIGIN","").rstrip("/")
    if request.headers.get("origin") not in (trusted, "http://127.0.0.1:4274", "http://localhost:4274"):
        raise HTTPException(403, "Open the trusted MacNAS Cove workspace to test this checkpoint.")


class TestBuildDecision(DeploymentDecision):
    mode: str = Field(pattern=r'^test-build$')


def _check_access(orch, user, project_id, idle=False):
    if not ManagedDeployer.is_admin(user, user.id):
        raise HTTPException(403, 'Active administrator required.')
    if idle:
        _owned_idle_code(orch, user, project_id)
    elif (orch.store.get_project(user.id, project_id) or {}).get('mode') != 'code':
        raise HTTPException(404, 'Owned Code workspace not found.')
    return _managed_deployer(orch).checks


@router.get('/projects/{project_id}/test-build/status')
async def test_build_status(project_id: str, response: Response, user=Depends(get_admin_user), orch=Depends(get_cove_orchestrator)):
    response.headers['Cache-Control'] = 'no-store'
    return {'check': _check_access(orch,user,project_id).status(user.id,project_id)}


@router.post('/projects/{project_id}/test-build/review', dependencies=[Depends(_check_mutation)])
async def test_build_review(project_id: str, body: ProjectMutation, user=Depends(get_admin_user), orch=Depends(get_cove_orchestrator)):
    checks = _check_access(orch,user,project_id,True)
    try:
        return {'check': await checks.review(user.id,project_id)}
    except (OSError,UnicodeError,TypeError,RecursionError):
        raise HTTPException(409, 'Cannot verify these files. Save a clean checkpoint and check the managed cache.') from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)[:350]) from None


@router.post('/projects/{project_id}/test-build/approve', dependencies=[Depends(_check_mutation)])
async def approve_test_build(project_id: str, body: TestBuildDecision, user=Depends(get_admin_user), orch=Depends(get_cove_orchestrator)):
    checks = _check_access(orch,user,project_id,True)
    try:
        return {'check': await checks.approve(user.id,project_id,body,_lookup_managed_admin)}
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post('/projects/{project_id}/test-build/cancel', dependencies=[Depends(_check_mutation)])
async def cancel_test_build(project_id: str, body: TestBuildDecision, user=Depends(get_admin_user), orch=Depends(get_cove_orchestrator)):
    checks = _check_access(orch,user,project_id)
    try:
        return {'check': checks.decide(user.id,project_id,body,False,_lookup_managed_admin)}
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post('/projects/{project_id}/deployment/review', dependencies=[Depends(_project_mutation)])
async def review_deployment(project_id: str, body: ProjectMutation, user=Depends(get_admin_user), orch=Depends(get_cove_orchestrator)):
    _owned_idle_code(orch, user, project_id)
    try:
        record = await asyncio.to_thread(deployment_review, orch.store, user.id, project_id)
        return {'review': record, 'managed': _managed_deployer(orch).status(user.id, project_id)}
    except OSError:
        raise HTTPException(409, 'Unable to verify this saved checkpoint. Save and review again.') from None
    except Exception as exc:
        _raise(exc)


@router.post('/projects/{project_id}/deployment/approve', dependencies=[Depends(_project_mutation)])
async def approve_deployment(project_id: str, body: DeploymentApproval,
                             user=Depends(get_admin_user), orch=Depends(get_cove_orchestrator)):
    _owned_idle_code(orch, user, project_id)
    try:
        record = await asyncio.to_thread(deployment_approve, orch.store, user.id, project_id, body.digest, body.requestId)
        manager = _managed_deployer(orch)
        managed = manager.status(user.id, project_id)
        if body.managed and managed_available():
            try:
                managed = await manager.start(user, project_id, body.digest, body.requestId, _lookup_managed_admin)
            except (OSError, ValueError, PermissionError):
                managed = {'available': True, 'status': 'failed', 'message': 'Could not start the managed worker. Check consent, capacity and approval.'}
        return {'review': record, 'managed': managed}
    except OSError:
        raise HTTPException(409, 'Unable to verify this saved checkpoint. Save and review again.') from None
    except Exception as exc:
        _raise(exc)


@router.post('/projects/{project_id}/deployment/cancel', dependencies=[Depends(_project_mutation)])
async def cancel_deployment(project_id: str, body: DeploymentDecision,
                            user=Depends(get_admin_user), orch=Depends(get_cove_orchestrator)):
    _owned_idle_code(orch, user, project_id)
    try:
        record = deployment_cancel(orch.store, user.id, project_id, body.digest, body.requestId)
        manager = _managed_deployer(orch)
        await asyncio.to_thread(manager.stop, user.id, project_id)
        return {'review': record, 'managed': manager.status(user.id, project_id)}
    except OSError:
        raise HTTPException(409, 'Unable to verify this saved checkpoint. Save and review again.') from None
    except Exception as exc:
        _raise(exc)


@router.get('/projects/{project_id}/deployment/status')
async def managed_deployment_status(project_id: str, user=Depends(get_admin_user), orch=Depends(get_cove_orchestrator)):
    if getattr(user, 'role', None) != 'admin':
        raise HTTPException(403, 'Administrator approval required.')
    if (orch.store.get_project(user.id, project_id) or {}).get('mode') != 'code':
        raise HTTPException(404, 'Owned Code workspace not found.')
    return {'managed': _managed_deployer(orch).status(user.id, project_id)}


@router.post('/projects/{project_id}/deployment/start', dependencies=[Depends(_project_mutation)])
async def managed_deployment_start(project_id: str, body: DeploymentDecision,
                                   user=Depends(get_admin_user), orch=Depends(get_cove_orchestrator)):
    _owned_idle_code(orch, user, project_id)
    try:
        return {'managed': await _managed_deployer(orch).start(user, project_id, body.digest, body.requestId, _lookup_managed_admin)}
    except PermissionError:
        raise HTTPException(403, 'Current administrator approval required.') from None
    except OSError:
        raise HTTPException(409, 'Managed deployment worker unavailable.') from None
    except ValueError as e:
        _raise(e)


@router.post('/projects/{project_id}/deployment/session', dependencies=[Depends(_project_mutation)])
async def managed_deployment_session(project_id: str, body: ProjectMutation, request: Request,
                                     user=Depends(get_admin_user), orch=Depends(get_cove_orchestrator)):
    _owned_idle_code(orch, user, project_id)
    manager = _managed_deployer(orch)
    try:
        app = manager.entries.get((user.id, project_id))
        if not app or request.headers.get('origin') != app.get('origin'):
            raise PermissionError('Use the configured private HTTPS origin.')
        await asyncio.to_thread(manager.verify_entry, app, user)
        token = manager.ticket(user.id, project_id)
        return {'url': f'/api/v1/cove/managed-app/{token}/', 'expiresIn': 600, 'sandbox': 'allow-scripts'}
    except PermissionError:
        raise HTTPException(403, 'Managed app session unavailable on this origin.') from None
    except ValueError as e:
        _raise(e)


def _managed_headers(origin: str, token: str):
    # A capability is scoped to this app path. CSP sandbox prevents project HTML
    # from becoming a same-origin Cove principal, even in a top-level browser tab.
    prefix = f'{origin}/api/v1/cove/managed-app/{token}/'
    return {
        'Content-Security-Policy': f"sandbox allow-scripts; default-src 'none'; script-src {prefix} 'unsafe-inline'; "
          f"style-src {prefix} 'unsafe-inline'; img-src {prefix} data: blob:; font-src {prefix} data:; "
          f"connect-src {prefix}; base-uri 'none'; object-src 'none'; form-action 'none'; frame-ancestors 'self'",
        'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff',
        'Access-Control-Allow-Origin': 'null', 'Cross-Origin-Resource-Policy': 'cross-origin',
        'Permissions-Policy': 'camera=(), microphone=(), geolocation=(), payment=()',
    }


@router.get('/managed-app/{ticket}/{asset_path:path}')
async def managed_app_asset(ticket: str, request: Request, asset_path: str = '', orch=Depends(get_cove_orchestrator)):
    # One short-lived bearer capability issued only after authenticated admin
    # sign-in. Never forward Cove credentials, headers or cookies to the app.
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', ticket):
        raise HTTPException(401, 'Invalid or expired app session.')
    manager = _managed_deployer(orch)
    try:
        app = manager.resolve(ticket)
        owner = await _lookup_managed_admin(app['owner'])
        if not manager.is_admin(owner, app['owner']):
            await asyncio.to_thread(manager.stop, app['owner'], app['projectId'])
            raise PermissionError('Managed session revoked.')
        # A launch is single-use. Subsequent subresources use its short-lived
        # path only inside the sandbox; a restart goes through session issuance.
        manager.authorize_resource(ticket, asset_path, request.headers)
        headers = _managed_headers(app['origin'], ticket)
        if asset_path == 'api/cove/host-diagnostics':
            if not app.get('hostDiagnostics') or not diagnostics_permitted():
                raise PermissionError('Host metrics not approved.')
            async with app['diagnostics_lock']:
                now = time.monotonic()
                cached = app.get('diagnostics_cache')
                if not cached or now-cached[0]>15:
                    readings = await collect_host_diagnostics(lambda: not manager.valid(app))
                    app['diagnostics_cache'] = (now, readings)
                else:
                    readings = cached[1]
                manager.resolve(ticket)
                return Response(json.dumps(readings), media_type='application/json', headers=headers)
        if asset_path.startswith('api/'):
            if not app.get('runtime'):
                raise FileNotFoundError('Managed API not available for this runtime.')
            rel = clean_relative_path(asset_path)
            if rel != asset_path:
                raise ValueError('Invalid managed API path')
            if not re.fullmatch(r'api/[A-Za-z0-9_./-]{1,240}', rel):
                raise ValueError('Invalid managed API path')
            query = request.url.query
            if query and (len(query)>256 or not re.fullmatch(r'[A-Za-z0-9_=&%+.-]+',query)):
                raise ValueError('Invalid managed API query')
            if len(rel) + len(query) > 495:
                raise ValueError('Managed query too long')
            data, status = await asyncio.to_thread(app['runtime'].get, '/' + rel + ('?' + query if query else ''))
            # Recheck after potentially long I/O.
            manager.resolve(ticket)
            return Response(data, status_code=status, media_type='application/json', headers=headers)
        data, mime = await asyncio.to_thread(manager.asset, app, asset_path)
        manager.resolve(ticket)
        return Response(data, media_type=mime, headers=headers)
    except PermissionError:
        raise HTTPException(401, 'Invalid, expired or revoked app session.') from None
    except FileNotFoundError:
        raise HTTPException(404, 'Managed asset not found.') from None
    except (OSError, ValueError):
        raise HTTPException(502, 'Managed app unavailable or invalid response.') from None


@router.get('/projects/file')
async def get_project_file(
    chat: str = Query(...),
    name: str = Query(...),
    user=Depends(get_verified_user),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    if orch.store.get_project(user.id, chat) is None:
        raise HTTPException(status_code=404, detail='Project not found.')
    try:
        text, _ = orch.store.read_file_text(user.id, chat, name)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail='File not found in project workspace.') from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return PlainTextResponse(text, headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


@router.get('/projects/checkpoint-file')
async def get_checkpoint_file(
    chat: str = Query(...),
    checkpoint: str = Query(...),
    name: str = Query(...),
    user=Depends(get_verified_user),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    if orch.store.get_project(user.id, chat) is None:
        raise HTTPException(status_code=404, detail='Project not found.')
    try:
        text, _ = orch.store.read_checkpoint_file_text(user.id, chat, checkpoint, name)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail='File not found in the selected checkpoint.') from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return PlainTextResponse(text, headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


@router.get('/code/download')
@router.get('/download')
async def download_project_file(
    chat: str = Query(...),
    kind: str = Query(default='zip'),
    checkpoint: str | None = Query(default=None),
    name: str | None = Query(default=None),
    user=Depends(get_verified_user),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    store = orch.store
    if store.get_project(user.id, chat) is None:
        raise HTTPException(status_code=404, detail='Project not found.')
    try:
        if kind == 'file':
            if not name:
                raise ValueError('File name is required.')
            data, rel = store.read_file_bytes(user.id, chat, name)
            fname = rel.split('/')[-1]
            media = 'application/octet-stream'
            if rel.endswith('.html'):
                media = 'text/html'
            return Response(content=data, media_type=media, headers={'Content-Disposition': f'attachment; filename="{fname}"', 'X-Content-Type-Options': 'nosniff'})
        if kind == 'original':
            orig_dir = store.project_dir(user.id, chat) / 'original' / 'files'
            if not orig_dir.is_dir():
                raise FileNotFoundError('Original snapshot has not been recorded yet.')
            data = store.zip_bytes(user.id, chat, orig_dir, 'original')
            fname = f'{chat}-original.zip'
        elif kind == 'checkpoint':
            rev = checkpoint or store.latest_checkpoint_rev(user.id, chat)
            if not rev:
                raise FileNotFoundError('No checkpoint exists for this project yet.')
            base = store.snapshot_base_dir(user.id, chat, rev)
            data = store.zip_bytes(user.id, chat, base, rev)
            fname = f'{chat}-checkpoint-{rev}.zip'
        else:
            base = store.workspace_dir(user.id, chat)
            data = store.zip_bytes(user.id, chat, base, 'workspace')
            fname = f'{chat}-workspace.zip'
        return Response(
            content=data,
            media_type='application/zip',
            headers={'Content-Disposition': f'attachment; filename="{fname}"', 'X-Content-Type-Options': 'nosniff'},
        )
    except Exception as exc:
        _raise(exc)


@router.post('/code/preview')
async def code_preview(
    body: dict[str, Any],
    user=Depends(get_verified_user),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    pid = str((body or {}).get('id') or '')
    store = orch.store
    proj = store.get_project(user.id, pid)
    if proj is None:
        raise HTTPException(status_code=404, detail={'code': 'PROJECT_NOT_FOUND', 'message': 'Project not found.'})
    if proj.get('busy'):
        raise HTTPException(status_code=409, detail={'code': 'PROJECT_BUSY', 'message': 'Build is still running. Preview appears after files are saved.'})
    if not store.list_files(user.id, pid):
        raise HTTPException(status_code=422, detail={'code': 'NO_FILES', 'message': 'This build has no saved workspace files yet.'})
    cp = store.save_checkpoint(user.id, pid, 'preview-snapshot', extra={'engine': proj.get('engine')})
    rev = cp['summary']['rev']
    base = store.snapshot_base_dir(user.id, pid, rev)
    validation = static_preview_check(store, user.id, pid, base)
    entry = validation.get('entry') or store.find_entry(user.id, pid, base)
    store.update_project(user.id, pid, {'entry': entry})
    preview = {
        'rev': rev,
        'entry': entry,
        'entryUrl': f'/api/v1/cove/projects/{pid}/deploy/{rev}/{entry}',
        'tested': validation['startup'] == 'pass',
        'interaction': validation['interaction'],
        'startup': validation['startup'],
        'checked': validation.get('checked'),
        'missing': validation.get('missing'),
        'externalRefs': validation.get('externalRefs'),
        'note': validation.get('note'),
    }
    return {'preview': preview}


class EntryBody(BaseModel):
    entry: str


@router.post('/projects/{project_id}/entry')
async def choose_entry(
    project_id: str,
    body: EntryBody,
    user=Depends(get_verified_user),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    try:
        proj = orch.store.set_entry(user.id, project_id, clean_relative_path(body.entry))
        return {'project': proj, 'entry': proj['entry']}
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail='Entry file not found in workspace.') from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


_PREVIEW_HEADERS = {
    'Content-Security-Policy': (
        "default-src 'self' data: blob:; connect-src 'none'; img-src 'self' data: blob:; "
        "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; font-src 'self' data:; "
        "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
    ),
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
    'Cache-Control': 'no-store',
}


def _preview_response(content: bytes, mime: str) -> Response:
    return Response(content=content, media_type=mime, headers=dict(_PREVIEW_HEADERS))


@router.get('/projects/{project_id}/deploy')
async def deploy_latest_redirect(
    project_id: str,
    user=Depends(get_verified_user),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    store = orch.store
    if store.get_project(user.id, project_id) is None:
        raise HTTPException(status_code=404, detail='Project not found.')
    try:
        base = store.workspace_dir(user.id, project_id)
        entry = store.find_entry(user.id, project_id, base)
    except Exception as exc:
        _raise(exc)
    rev = store.latest_checkpoint_rev(user.id, project_id) or 'current'
    return RedirectResponse(url=f'/api/v1/cove/projects/{project_id}/deploy/{rev}/{entry}', status_code=307)


@router.get('/projects/{project_id}/deploy/{rev}/{asset_path:path}')
async def deploy_preview_asset(
    project_id: str,
    rev: str,
    asset_path: str = '',
    user=Depends(get_verified_user),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    store = orch.store
    if store.get_project(user.id, project_id) is None:
        raise HTTPException(status_code=404, detail={'code': 'PROJECT_NOT_FOUND', 'message': 'Project not found.'})
    try:
        content, mime, _ = store.preview_file(user.id, project_id, rev, asset_path)
        return _preview_response(content, mime)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail='Preview asset not found in this snapshot.') from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


# Short-lived in-memory preview tickets so iframe embeds work for token-header clients too.
_TICKETS: dict[str, dict[str, Any]] = {}
_TICKET_TTL = 600


def _clean_tickets() -> None:
    now = time.time()
    for k in [k for k, v in _TICKETS.items() if v['exp'] < now]:
        _TICKETS.pop(k, None)


@router.post('/projects/{project_id}/preview-ticket')
async def create_preview_ticket(
    project_id: str,
    body: dict[str, Any] | None = None,
    user=Depends(get_verified_user),
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    store = orch.store
    proj = store.get_project(user.id, project_id)
    if proj is None:
        raise HTTPException(status_code=404, detail='Project not found.')
    rev = (body or {}).get('rev') or store.latest_checkpoint_rev(user.id, project_id) or 'current'
    base = store.snapshot_base_dir(user.id, project_id, rev)
    try:
        entry = store.find_entry(user.id, project_id, base)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail='No HTML entry file in project.') from None
    raw_token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(raw_token.encode()).hexdigest()
    _clean_tickets()
    _TICKETS[digest] = {
        'user_id': user.id,
        'project_id': project_id,
        'rev': str(rev),
        'exp': time.time() + _TICKET_TTL,
    }
    return {
        'token': raw_token,
        'rev': rev,
        'entry': entry,
        'expiresIn': _TICKET_TTL,
        'url': f'/api/v1/cove/preview/{raw_token}/{quote(entry, safe="/")}',
        'sandbox': 'allow-scripts',
    }


@router.get('/preview/{ticket}/{asset_path:path}')
async def serve_ticket_preview(
    ticket: str,
    asset_path: str = '',
    orch: CoveOrchestrator = Depends(get_cove_orchestrator),
):
    _clean_tickets()
    digest = hashlib.sha256(ticket.encode()).hexdigest()
    info = _TICKETS.get(digest)
    if info is None or info['exp'] < time.time():
        raise HTTPException(status_code=401, detail='Preview ticket expired or invalid.')
    store = orch.store
    if store.get_project(info['user_id'], info['project_id']) is None:
        raise HTTPException(status_code=404, detail='Project not found.')
    try:
        content, mime, _ = store.preview_file(info['user_id'], info['project_id'], info['rev'], asset_path)
        return _preview_response(content, mime)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail='Preview asset not found.') from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
