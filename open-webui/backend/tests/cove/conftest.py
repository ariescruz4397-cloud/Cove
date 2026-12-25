"""Offline fixtures for Open WebUI Cove tests.

Uses httpx.ASGITransport against a synthetic FCC ASGI app (no sockets, no
network listeners, no live provider calls). Real Open WebUI auth dependencies
(get_verified_user / get_admin_user) are exercised with real role checks.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

LAB_ROOT = Path(__file__).resolve().parents[4]
OWUI_DATA = LAB_ROOT / '.data' / 'openwebui'
OWUI_DATA.mkdir(parents=True, exist_ok=True)
os.environ.setdefault('DATA_DIR', str(OWUI_DATA))
os.environ.setdefault('WEBUI_SECRET_KEY', 'cove-offline-owui-test-secret-0123456789abcdef')
os.environ.setdefault('USE_SLIM_DOCKER', 'true')
os.environ.setdefault('VECTOR_DB', 'memory')
os.environ.setdefault('ENABLE_PERSISTENT_CONFIG', 'False')
os.environ.setdefault('ENABLE_OLLAMA_API', 'false')

sys.path.insert(0, str(LAB_ROOT / 'open-webui' / 'backend'))

ADMIN_TOKEN = 'fcc-admin-secret-token-AAAA9999BBBB'
PROXY_TOKEN = 'fcc-proxy-secret-token-CCCC1111DDDD'


class FakeFcc:
    def __init__(self):
        self.models = [
            {'id': 'open_router/acme/fast:free', 'name': 'acme/fast:free', 'model': 'acme/fast:free', 'provider': 'open_router', 'free': True, 'ready': True, 'state': 'ready', 'code': True, 'codeEnabled': True, 'capabilities': {'chat': True, 'code': True}},
            {'id': 'open_router/acme/plain:free', 'name': 'acme/plain:free', 'model': 'acme/plain:free', 'provider': 'open_router', 'free': True, 'ready': True, 'state': 'ready', 'code': False, 'codeEnabled': False, 'capabilities': {'chat': True, 'code': False}},
        ]
        self.validated: list[tuple[str, str]] = []
        self.chat_calls: list[dict] = []
        self.connect_calls: list[dict] = []

    def resolve_ref(self, model: str) -> str | None:
        m = model
        for p in ('cove:model:',):
            if m.startswith(p):
                m = m[len(p):]
        return m

    def app(self) -> FastAPI:
        app = FastAPI()

        def check_auth(req: Request, admin: bool = False):
            auth = req.headers.get('authorization', '')
            expected = ADMIN_TOKEN if admin else PROXY_TOKEN
            if auth != f'Bearer {expected}':
                return JSONResponse({'detail': 'Unauthorized'}, status_code=401)
            return None

        @app.get('/cove/admin/status')
        async def status(req: Request):
            err = check_auth(req, True)
            if err: return err
            return {
                'status': 'running', 'freeOnly': True, 'providerMode': 'fixture', 'liveAllowed': False,
                'modelsReady': 2, 'combos': 1, 'selected': {'profile': 'model:open_router/acme/fast:free'},
                'provider': {'label': 'Synthetic fixture mode (offline tests).'},
                'blockers': [],
            }

        @app.get('/cove/admin/providers')
        async def providers(req: Request):
            err = check_auth(req, True)
            if err: return err
            return {'providers': [{'connection': 'open_router', 'provider': 'open_router', 'state': 'unconfigured', 'ready': False, 'name': 'OpenRouter'}], 'connections': []}

        @app.post('/cove/admin/providers/connect')
        async def connect(req: Request):
            err = check_auth(req, True)
            if err: return err
            body = await req.json()
            self.connect_calls.append(body)
            # Never echo the key; also simulate a leaky upstream error echo test below.
            return {'connection': 'open_router', 'provider': 'open_router', 'applied': True, 'configured': True, 'freeConfirmed': True, 'restartRequired': True, 'keyExposed': False, 'total': 2}

        @app.post('/cove/admin/providers/disconnect')
        async def disconnect(req: Request):
            err = check_auth(req, True)
            if err: return err
            return {'disconnected': True}

        @app.get('/cove/admin/routing')
        async def routing(req: Request):
            err = check_auth(req, True)
            if err: return err
            return {
                'providers': [{'provider': 'open_router', 'name': 'acme/fast:free', 'model': 'acme/fast:free', 'profile': 'model:open_router/acme/fast:free', 'state': 'ready', 'ready': True, 'codeEnabled': True}],
                'models': [dict(m, profile=f"model:{m['id']}") for m in self.models],
                'combos': [{'id': 'free', 'name': 'Free Pool', 'profile': 'combo:free', 'strategy': 'priority', 'fallback': True, 'enabled': True, 'targets': [{'model': 'open_router/acme/fast:free', 'state': 'ready'}]}],
                'selected': {'profile': 'model:open_router/acme/fast:free', 'route': 'cove:model:open_router/acme/fast:free'},
                'freeOnly': True,
            }

        @app.post('/cove/admin/routing/validate')
        async def validate(req: Request):
            err = check_auth(req, True)
            if err: return err
            body = await req.json()
            engine, model = body.get('engine'), body.get('model')
            self.validated.append((engine, model))
            if engine not in ('chat', 'claude', 'codex'):
                return {'ok': False, 'code': 'UNSUPPORTED_ENGINE', 'engine': engine, 'model': model, 'reason': 'Unsupported engine.'}
            if model.startswith('cove:combo:'):
                if engine in ('claude', 'codex') and 'plain' in model:
                    return {'ok': False, 'code': 'ENGINE_MODEL_UNSUPPORTED', 'engine': engine, 'model': model, 'reason': 'Combo only has plain model.'}
                return {'ok': True, 'code': 'OK', 'engine': engine, 'model': model, 'reason': 'Free combo.', **({'candidates': ['cove:model:open_router/acme/fast:free']} if body.get('plan') else {})}
            ref = self.resolve_ref(model) or ''
            if ref.startswith('open_router/') and not ref.endswith(':free'):
                return {'ok': False, 'code': 'MODEL_NOT_FREE', 'engine': engine, 'model': model, 'reason': 'Model is not verified free.'}
            if '/' not in ref:
                return {'ok': False, 'code': 'MODEL_NOT_FREE', 'engine': engine, 'model': model, 'reason': 'Bare alias rejected.'}
            if engine in ('claude', 'codex') and ('plain' in ref or 'embed' in ref):
                return {'ok': False, 'code': 'ENGINE_MODEL_UNSUPPORTED', 'engine': engine, 'model': model, 'reason': f'Model not tool-capable for {engine}.'}
            return {'ok': True, 'code': 'OK', 'engine': engine, 'model': model, 'reason': 'Free route ready.'}

        @app.post('/cove/admin/routing/combos')
        async def save_combo(req: Request):
            err = check_auth(req, True)
            if err: return err
            body = await req.json()
            return {'combo': body, 'profile': f"combo:{body.get('id', 'c1')}"}

        @app.get('/cove/admin/quotas')
        async def quotas(req: Request):
            err = check_auth(req, True)
            if err: return err
            return {'quotas': [
                {'label': 'OpenRouter', 'provider': 'open_router', 'kind': 'disconnected', 'limit': None, 'used': None, 'detail': 'Provider not connected.'},
                {'label': 'Google AI Studio', 'provider': 'google', 'kind': 'dashboard', 'availability': 'dashboard-only', 'limit': None, 'used': None, 'detail': 'Dashboard-only quota.'},
            ], 'source': 'fixture'}

        @app.post('/cove/admin/quotas/refresh')
        async def quotas_refresh(req: Request):
            err = check_auth(req, True)
            if err: return err
            return {'quotas': [], 'refresh': {'live': False}}

        @app.post('/cove/admin/testing/run')
        async def testing_run(req: Request):
            err = check_auth(req, True)
            if err: return err
            body = await req.json()
            return {'job': 'job-1', 'status': 'completed', 'pending': False, 'result': {'status': 'completed', 'ok': True, 'source': 'fixture', 'results': {str(body.get('id')): {'status': 'passed', 'passed': True, 'source': 'fixture'}}}}

        @app.get('/cove/admin/activity')
        async def activity(req: Request):
            err = check_auth(req, True)
            if err: return err
            return {
                'recent': [], 'test': None,
                'engines': {
                    'claude': {'available': True, 'implementation': 'fcc-messages-worker', 'reason': None},
                    'codex': {'available': True, 'implementation': 'fcc-responses-worker', 'reason': None},
                },
                'providerMode': 'fixture', 'provider': {'label': 'Offline fixture mode'},
            }

        @app.get('/cove/admin/routing/catalog')
        async def catalog(req: Request, connection: str = 'open_router', search: str = ''):
            err = check_auth(req, True)
            if err: return err
            return {'connection': connection, 'models': [dict(m, status='untested', testable=True) for m in self.models], 'scan': None, 'excludedNonFree': 3}

        @app.get('/cove/v1/models')
        async def models(req: Request):
            err = check_auth(req, False)
            if err: return err
            return {'object': 'list', 'data': [{'id': 'cove:model:open_router/acme/fast:free', 'object': 'model', 'cove_free': True, 'cove_engines': ['chat', 'claude']} ]}

        @app.post('/cove/v1/chat/completions')
        async def chat(req: Request):
            err = check_auth(req, False)
            if err: return err
            body = await req.json()
            self.chat_calls.append(body)
            model = str(body.get('model') or '')

            async def gen():
                yield 'data: ' + json.dumps({'model': 'vendor/served-model', 'choices': [{'index': 0, 'delta': {'content': 'COVE-'}}]}) + '\n\n'
                yield 'data: ' + json.dumps({'model': 'vendor/served-model', 'choices': [{'index': 0, 'delta': {'content': 'STREAM-OK'}}]}) + '\n\n'
                yield 'data: [DONE]\n\n'

            if body.get('stream'):
                return StreamingResponse(gen(), media_type='text/event-stream', headers={'x-cove-served-model': 'open_router/vendor/served-model'})
            return {'model': model, 'choices': [{'message': {'role': 'assistant', 'content': 'ok'}}]}

        return app


class FixtureCliRunner:
    """TEST DOUBLE ONLY (not official CLI) used to test orchestrator job lifecycle offline.

    Never used by production get_cove_orchestrator. Results explicitly carry
    executionMode='synthetic-test-double' and fixture=True.
    """

    def __init__(self):
        self.calls: list[dict] = []

    def provisioning_status(self, engine: str, verify_runtime: bool = True) -> dict:
        return {
            'engine': engine,
            'available': True,
            'code': 'ENGINE_RUNTIME_READY',
            'reason': 'Synthetic fixture test double for offline orchestrator tests.',
            'executionMode': 'synthetic-test-double',
            'fixture': True,
            'pinnedVersion': 'fixture-test-double',
            'missing': [],
            'checks': {},
        }

    async def run_engine_job(self, *, engine, route_model, prompt, workspace_dir, save_checkpoint_cb=None, publish_cb=None, is_stop_requested=None, register_proc=None, **kwargs):
        import asyncio
        from pathlib import Path
        self.calls.append({'engine': engine, 'route_model': route_model, 'prompt': prompt})
        ws = Path(workspace_dir)
        (ws / 'dist' / 'assets').mkdir(parents=True, exist_ok=True)
        (ws / 'dist' / 'index.html').write_text(
            '<!doctype html><html><head><link rel="stylesheet" href="./style.css"></head>'
            '<body><h1 id="title">Built offline</h1><script src="./assets/app.js"></script></body></html>',
            encoding='utf-8',
        )
        (ws / 'dist' / 'style.css').write_text('h1 { color: #3d4bd8; }', encoding='utf-8')
        (ws / 'dist' / 'assets' / 'app.js').write_text('window.__BUILT = true;', encoding='utf-8')

        if 'FAILQUOTA' in prompt:
            (ws / 'partial.txt').write_text('partial work before rate limit', encoding='utf-8')
            if save_checkpoint_cb:
                save_checkpoint_cb('quota-handoff-1', {'engine': engine, 'reason': 'quota'})
            return {
                'ok': False, 'final': None, 'handoffs': [{'fromModel': route_model, 'toModel': route_model, 'reason': 'quota'}],
                'error': {
                    'message': 'Free route returned 429 rate limit.',
                    'code': 'quota_or_rate_limit', 'failure_kind': 'quota',
                    'served_model': route_model, 'attempted_models': [route_model],
                    'executionMode': 'synthetic-test-double', 'fixture': True,
                },
            }

        if 'SLOWJOB' in prompt and 'Resume from the current saved workspace checkpoint' not in prompt:
            for i in range(200):
                if is_stop_requested and is_stop_requested():
                    return {'ok': False, 'stopped': True, 'final': None, 'error': None, 'handoffs': []}
                if publish_cb:
                    publish_cb({'type': 'delta', 'text': f'tick-{i} '})
                await asyncio.sleep(0.03)

        counter_file = ws / 'run-count.txt'
        prev = int(counter_file.read_text(encoding='utf-8')) if counter_file.exists() else 0
        counter_file.write_text(str(prev + 1), encoding='utf-8')
        reply = f'SERVED {route_model} via {engine} run={prev + 1}'
        if publish_cb:
            publish_cb({'type': 'delta', 'text': reply})
        return {
            'ok': True,
            'final': {
                'type': 'done', 'engine': engine, 'model_requested': route_model,
                'served_model': route_model, 'cli_version': 'fixture-cli-0',
                'text': reply, 'tools': [{'name': 'write_file', 'detail': 'dist/index.html', 'failed': False}],
                'handoffs': [], 'executionMode': 'synthetic-test-double', 'fixture': True,
            },
            'error': None, 'handoffs': [],
        }


@pytest.fixture
def fake_fcc():
    return FakeFcc()


@pytest.fixture
def fcc_adapter(fake_fcc):
    from open_webui.cove.adapter import FccPrivateAdapter

    return FccPrivateAdapter(
        base_url='http://127.0.0.1:8082',
        proxy_token=PROXY_TOKEN,
        admin_token=ADMIN_TOKEN,
        transport=httpx.ASGITransport(app=fake_fcc.app()),
    )


def make_user(uid: str, role: str = 'user', name: str = 'Tester'):
    return SimpleNamespace(id=uid, role=role, name=name, archived_at=None)


@pytest_asyncio.fixture
async def owui(tmp_path: Path, fcc_adapter):
    from fastapi import HTTPException
    from open_webui.cove.service import CoveOrchestrator
    from open_webui.cove.store import CoveWorkspaceStore
    from open_webui.routers import cove as cove_router
    from open_webui.utils.auth import get_current_user

    store = CoveWorkspaceStore(tmp_path / 'cove-data')
    child = Path(__file__).resolve().parent / '_offline_worker_child.py'
    orch = CoveOrchestrator(store, fcc_adapter, worker_script=child, cli_runner=FixtureCliRunner())

    app = FastAPI()
    app.include_router(cove_router.router, prefix='/api/v1/cove')
    app.state.cove_orchestrator = orch

    current = {'user': make_user('user_a_001', 'user', 'Alice'), 'exc': None}

    def fake_get_current_user():
        if current['user'] is None:
            raise HTTPException(status_code=401, detail='Not authenticated')
        return current['user']

    app.dependency_overrides[get_current_user] = fake_get_current_user

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1') as client:
        yield SimpleNamespace(client=client, app=app, current=current, store=store, orch=orch, adapter=fcc_adapter, tmp_path=tmp_path, fcc=None)
