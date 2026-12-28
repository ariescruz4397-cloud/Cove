"""Offline regression tests for Open WebUI Cove adapter, workers, sandbox and UI APIs.

All HTTP tests run over httpx.ASGITransport (zero sockets/listeners). Worker
subprocess tests spawn real OS child processes running an offline script child,
and real worker engine loops are tested with httpx.MockTransport.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import time

import httpx
import pytest
import pytest_asyncio

from tests.cove.conftest import ADMIN_TOKEN, PROXY_TOKEN, make_user


async def wait_not_busy(client, path: str, cid: str, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        r = await client.get(path, params={'id': cid})
        assert r.status_code == 200, r.text
        last = r.json()['chat']
        if not last['busy']:
            return last
        await asyncio.sleep(0.15)
    raise AssertionError(f'Job on {cid} did not finish within {timeout}s: {last and last.get("live")}')


@pytest.mark.asyncio
async def test_native_auth_required_and_admin_gated(owui):
    c = owui.client
    # Unauthenticated -> real HTTP 401 from get_current_user
    owui.current['user'] = None
    for path in ('/api/v1/cove/status', '/api/v1/cove/routing', '/api/v1/cove/quotas', '/api/v1/cove/projects'):
        r = await c.get(path)
        assert r.status_code == 401, (path, r.status_code)
    assert (await c.post('/api/v1/cove/chat/send', json={'text': 'hi', 'profile': 'model:open_router/acme/fast:free'})).status_code == 401

    # Regular verified user cannot connect/disconnect shared providers or mutate combos
    owui.current['user'] = make_user('user_regular_1', 'user')
    r = await c.post('/api/v1/cove/providers/connect', json={'provider': 'openrouter', 'key': 'sk-or-secret', 'freeConfirmed': True})
    assert r.status_code == 401
    r = await c.post('/api/v1/cove/routing/combos', json={'id': 'x', 'targets': ['open_router/a:free']})
    assert r.status_code == 401
    # Verified user can still read status and routing (real data)
    assert (await c.get('/api/v1/cove/status')).status_code == 200
    assert (await c.get('/api/v1/cove/routing')).status_code == 200

    # Admin user can connect
    owui.current['user'] = make_user('admin_user_1', 'admin')
    r = await c.post('/api/v1/cove/providers/connect', json={'provider': 'open_router', 'key': 'sk-or-live-not-real-12345', 'freeConfirmed': True})
    assert r.status_code == 200, r.text
    assert 'sk-or-live-not-real-12345' not in r.text


@pytest.mark.asyncio
async def test_server_tokens_never_exposed_in_browser_payloads(owui):
    c = owui.client
    for path in ('/api/v1/cove/status', '/api/v1/cove/providers', '/api/v1/cove/routing', '/api/v1/cove/quotas', '/api/v1/cove/activity', '/api/v1/cove/models', '/api/v1/cove/settings'):
        r = await c.get(path)
        assert r.status_code == 200, (path, r.text)
        assert ADMIN_TOKEN not in r.text
        assert PROXY_TOKEN not in r.text
        assert r.headers.get('cache-control') == 'no-store'


@pytest.mark.asyncio
async def test_engine_model_pair_rejected_and_never_substituted(owui, fake_fcc):
    c = owui.client
    # Paid model rejected by policy before any job starts
    r = await c.post('/api/v1/cove/chat/send', json={'model': 'open_router/paid/x', 'engine': 'chat', 'text': 'hello'})
    assert r.status_code == 422
    detail = r.json()['detail']
    assert detail['code'] == 'MODEL_NOT_FREE'
    assert detail['model'] == 'open_router/paid/x'
    assert detail['engine'] == 'chat'

    # Non-tool model on Claude Code engine rejected with typed ENGINE_MODEL_UNSUPPORTED
    r = await c.post('/api/v1/cove/code/send', json={'model': 'cove:model:open_router/acme/plain:free', 'engine': 'claude', 'text': 'build'})
    assert r.status_code == 422
    assert r.json()['detail']['code'] == 'ENGINE_MODEL_UNSUPPORTED'
    assert r.json()['detail']['engine'] == 'claude'

    # Unknown engine rejected
    r = await c.post('/api/v1/cove/code/send', json={'model': 'cove:model:open_router/acme/fast:free', 'engine': 'bash', 'text': 'hi'})
    assert r.status_code == 422

    # Typed validation endpoint used by composer eligibility badge
    r = await c.post('/api/v1/cove/routing/validate', json={'engine': 'codex', 'model': 'cove:model:open_router/acme/plain:free'})
    assert r.status_code == 200 and r.json()['ok'] is False


@pytest.mark.asyncio
async def test_build_saves_real_files_checkpoints_original_and_idempotency(owui):
    c = owui.client
    payload = {
        'model': 'cove:model:open_router/acme/fast:free',
        'engine': 'claude',
        'text': 'Build a small page',
        'profile': 'model:open_router/acme/fast:free',
        'operation_id': 'op-build-001',
    }
    r = await c.post('/api/v1/cove/code/send', json=payload)
    assert r.status_code == 200, r.text
    pid = r.json()['chat']['id']
    chat = await wait_not_busy(c, '/api/v1/cove/build', pid)
    last = chat['last']
    assert last and 'engine claude' not in last['text']  # text content from worker
    assert last['model'] == 'cove:model:open_router/acme/fast:free'
    assert last['engine'] == 'claude'
    assert 'dist/index.html' in {f['name'] for f in chat['files']}
    # Honest static validation metadata; browser interaction never faked
    assert last['validation']['interaction'] == 'unverified_no_browser'
    assert last['validation']['startup'] == 'pass'  # ./style.css and ./assets/app.js exist inside dist/

    # Duplicate operation_id + identical payload -> no second run
    r2 = await c.post('/api/v1/cove/code/send', json=payload)
    assert r2.status_code == 200
    assert r2.json()['duplicate'] is True
    await asyncio.sleep(0.5)
    c_view = (await c.get('/api/v1/cove/build', params={'id': pid})).json()['chat']
    assert (Path(owui.store.workspace_dir('user_a_001', pid)) / 'run-count.txt').read_text() == '1'

    # Same operation_id + different model -> 409 conflict
    r3 = await c.post('/api/v1/cove/code/send', json={**payload, 'model': 'cove:model:open_router/acme/plain:free', 'engine': 'chat'})
    assert r3.status_code == 409

    # Original snapshot exists (empty before first build -> empty zip), workspace zip has real files
    z = await c.get('/api/v1/cove/download', params={'chat': pid, 'kind': 'zip'})
    assert z.status_code == 200
    import io, zipfile
    with zipfile.ZipFile(io.BytesIO(z.content)) as zf:
        assert 'dist/index.html' in zf.namelist()
        assert 'style.css' in zf.read('dist/style.css').decode() or 'dist/style.css' in zf.namelist()

    # File viewer
    f = await c.get('/api/v1/cove/projects/file', params={'chat': pid, 'name': 'dist/style.css'})
    assert f.status_code == 200 and 'color' in f.text

    # Projects listing and /code/preview metadata
    pr = await c.get('/api/v1/cove/projects', params={'chat': pid})
    assert pr.status_code == 200 and pr.json()['preview'] is not None
    pv = await c.post('/api/v1/cove/code/preview', json={'id': pid})
    assert pv.status_code == 200
    assert pv.json()['preview']['tested'] is True
    assert pv.json()['preview']['interaction'] == 'unverified_no_browser'


@pytest.mark.asyncio
async def test_project_isolation_between_users_and_admin(owui):
    c = owui.client
    r = await c.post('/api/v1/cove/code/send', json={'model': 'cove:model:open_router/acme/fast:free', 'engine': 'claude', 'text': 'Build private page'})
    pid = r.json()['chat']['id']
    await wait_not_busy(c, '/api/v1/cove/build', pid)

    # Switch to user B
    owui.current['user'] = make_user('user_b_002', 'user')
    for method, url, kw in [
        ('GET', '/api/v1/cove/build', {'params': {'id': pid}}),
        ('GET', '/api/v1/cove/chat', {'params': {'id': pid}}),
        ('GET', '/api/v1/cove/projects', {'params': {'chat': pid}}),
        ('GET', '/api/v1/cove/projects/file', {'params': {'chat': pid, 'name': 'dist/index.html'}}),
        ('GET', '/api/v1/cove/download', {'params': {'chat': pid, 'kind': 'zip'}}),
        ('GET', f'/api/v1/cove/projects/{pid}/deploy/current/dist/index.html', {}),
        ('POST', '/api/v1/cove/code/stop', {'json': {'id': pid}}),
        ('POST', '/api/v1/cove/code/retry', {'json': {'id': pid}}),
    ]:
        resp = await c.request(method, url, **kw)
        assert resp.status_code in (403, 404), (method, url, resp.status_code)

    # Even an admin with a different user id cannot read user A's workspace files.
    owui.current['user'] = make_user('admin_other_9', 'admin')
    assert (await c.get('/api/v1/cove/projects/file', params={'chat': pid, 'name': 'dist/index.html'})).status_code == 404
    assert (await c.get(f'/api/v1/cove/projects/{pid}/deploy/current/dist/index.html')).status_code == 404


@pytest.mark.asyncio
async def test_path_traversal_symlink_and_extension_guards(owui, monkeypatch):
    c = owui.client
    r = await c.post('/api/v1/cove/code/send', json={'model': 'cove:model:open_router/acme/fast:free', 'engine': 'claude', 'text': 'build'})
    pid = r.json()['chat']['id']
    await wait_not_busy(c, '/api/v1/cove/build', pid)

    for bad in ('../../state.json', '..%2F..%2Fstate.json', '.env', '.cove/state.json', 'C:/Windows/win.ini'):
        resp = await c.get('/api/v1/cove/projects/file', params={'chat': pid, 'name': bad})
        assert resp.status_code in (404, 422), (bad, resp.status_code)

    # Create a symlink pointing outside workspace; confined_path must refuse it
    ws = Path(owui.store.workspace_dir('user_a_001', pid))
    secret_outside = ws.parent / 'secret-outside.txt'
    secret_outside.write_text('TOP_SECRET_OUTSIDE_FILE', encoding='utf-8')
    link = ws / 'evil-link.txt'
    symlink_created = False
    try:
        link.symlink_to(secret_outside)
        symlink_created = True
    except OSError:
        # Windows host without Developer Mode symlink privilege: verify the
        # symlink-rejection branch directly on confined_path below instead.
        link = None
    if symlink_created:
        resp = await c.get('/api/v1/cove/projects/file', params={'chat': pid, 'name': 'evil-link.txt'})
        assert resp.status_code in (404, 422)
        assert 'TOP_SECRET_OUTSIDE_FILE' not in resp.text

    # Unit-verify symlink branch of confined_path deterministically via monkeypatch
    from open_webui.cove.paths import confined_path
    fake_link = ws / 'virtual-link.txt'
    fake_link.write_text('harmless', encoding='utf-8')
    import pathlib
    orig_is_symlink = pathlib.Path.is_symlink
    monkeypatch.setattr(pathlib.Path, 'is_symlink', lambda self: True if self == fake_link else orig_is_symlink(self))
    with pytest.raises(ValueError):
        confined_path(ws, 'virtual-link.txt', must_exist=True)
    monkeypatch.undo()
    # Disallowed preview extension (.py)
    (ws / 'script.py').write_text('print(1)', encoding='utf-8')
    resp = await c.get(f'/api/v1/cove/projects/{pid}/deploy/current/script.py')
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_concurrent_project_lock_and_stale_retry_rejection(owui):
    c = owui.client
    r = await c.post('/api/v1/cove/code/send', json={'model': 'cove:model:open_router/acme/fast:free', 'engine': 'claude', 'text': 'SLOWJOB build'})
    pid = r.json()['chat']['id']
    # Wait until the child has written partial workspace files before stopping.
    ws_dir = Path(owui.store.workspace_dir('user_a_001', pid))
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline and not (ws_dir / 'dist' / 'index.html').is_file():
        await asyncio.sleep(0.05)
    assert (ws_dir / 'dist' / 'index.html').is_file(), 'Child did not write partial files before stop'
    # Second concurrent job on the same project -> 409 PROJECT_BUSY
    r2 = await c.post('/api/v1/cove/code/send', json={'model': 'cove:model:open_router/acme/fast:free', 'engine': 'claude', 'text': 'second job', 'id': pid})
    assert r2.status_code == 409
    assert r2.json()['detail']['code'] == 'PROJECT_BUSY'

    # Stop it
    st = await c.post('/api/v1/cove/code/stop', json={'id': pid})
    assert st.status_code == 200
    chat = await wait_not_busy(c, '/api/v1/cove/build', pid, timeout=12)
    assert chat['messages'][-1]['codeStatus'] == 'stopped' or chat['last']['codeStatus'] == 'stopped'
    assert chat['handoff'] is not None  # checkpoint carryover available for resume

    # Stale retryKey rejected with 409 (no duplicate jobs)
    rr = await c.post('/api/v1/cove/code/retry', json={'id': pid, 'retryKey': 'stale-key-xyz', 'engine': 'claude'})
    assert rr.status_code == 409

    # Correct retryKey resumes on explicitly selected engine/model (never switched)
    rr = await c.post('/api/v1/cove/code/retry', json={'id': pid, 'retryKey': chat['retryKey'], 'engine': 'claude', 'model': 'cove:model:open_router/acme/fast:free'})
    assert rr.status_code == 200, rr.text
    final = await wait_not_busy(c, '/api/v1/cove/build', pid, timeout=15)
    assert final['engine'] == 'claude'
    assert final['profile'] == 'cove:model:open_router/acme/fast:free'
    assert final['last']['codeStatus'] in ('saved', 'saved_no_html')
    # First SLOWJOB run was stopped before incrementing run-count.txt, so the retry
    # is the first run that reaches the counter increment (proves a fresh run completed).
    assert 'SERVED cove:model:open_router/acme/fast:free via claude run=1' in (final['last']['text'] or ''), final['last']


@pytest.mark.asyncio
async def test_quota_failure_handoff_checkpoint_and_retry(owui):
    c = owui.client
    r = await c.post('/api/v1/cove/code/send', json={'model': 'cove:model:open_router/acme/fast:free', 'engine': 'claude', 'text': 'FAILQUOTA build'})
    assert r.status_code == 200
    pid = r.json()['chat']['id']
    chat = await wait_not_busy(c, '/api/v1/cove/build', pid)
    last = chat['last']
    assert last['error'] and last['failureKind'] == 'quota'
    assert chat['handoff'] and chat['handoff']['nonce']
    # Partial workspace file was preserved in the handoff checkpoint
    files = {f['name'] for f in chat['files']}
    assert 'partial.txt' in files


@pytest.mark.asyncio
async def test_deploy_preview_relative_assets_and_csp(owui):
    c = owui.client
    r = await c.post('/api/v1/cove/code/send', json={'model': 'cove:model:open_router/acme/fast:free', 'engine': 'claude', 'text': 'build'})
    pid = r.json()['chat']['id']
    await wait_not_busy(c, '/api/v1/cove/build', pid)

    # Choose dist/index.html as preview entry (relative ./style.css and ./assets/app.js must resolve).
    er = await c.post(f'/api/v1/cove/projects/{pid}/entry', json={'entry': 'dist/index.html'})
    assert er.status_code == 200

    html_resp = await c.get(f'/api/v1/cove/projects/{pid}/deploy/current/dist/index.html')
    assert html_resp.status_code == 200
    assert 'connect-src \'none\'' in html_resp.headers['content-security-policy']
    assert html_resp.headers['x-content-type-options'] == 'nosniff'
    assert "frame-ancestors 'self'" in html_resp.headers['content-security-policy']

    # Relative asset resolution relative to /deploy/current/dist/
    css = await c.get(f'/api/v1/cove/projects/{pid}/deploy/current/dist/style.css')
    assert css.status_code == 200 and 'text/css' in css.headers['content-type']
    js = await c.get(f'/api/v1/cove/projects/{pid}/deploy/current/dist/assets/app.js')
    assert js.status_code == 200 and 'javascript' in js.headers['content-type']

    # Root deploy endpoint serves chosen entry from rev
    root = await c.get(f'/api/v1/cove/projects/{pid}/deploy/current/')
    assert root.status_code == 200 and 'Built offline' in root.text

    # Unauthenticated preview access rejected (cookie/bearer session required on /deploy)
    owui.current['user'] = None
    assert (await c.get(f'/api/v1/cove/projects/{pid}/deploy/current/dist/index.html')).status_code == 401
    owui.current['user'] = make_user('user_a_001', 'user')

    # Preview ticket flow works without Authorization header for sandboxed iframes
    t = await c.post(f'/api/v1/cove/projects/{pid}/preview-ticket', json={})
    assert t.status_code == 200
    ticket_url = t.json()['url']
    ticket_css = ticket_url.rsplit('/dist/index.html', 1)[0] + '/dist/style.css'
    r_ticket = await c.get(ticket_url, headers={'Authorization': ''})
    assert r_ticket.status_code == 200
    assert 'Built offline' in r_ticket.text
    r_tcss = await c.get(ticket_css, headers={'Authorization': ''})
    assert r_tcss.status_code == 200 and 'color' in r_tcss.text
    # Invalid ticket rejected
    assert (await c.get('/api/v1/cove/preview/not-a-valid-ticket/index.html')).status_code == 401


# ----- Real worker.py engine loops (in-process functions with MockTransport, zero sockets) -----


def sse_text(chunks: list[dict], done: bool = True) -> bytes:
    out = ''.join(f'data: {json.dumps(c)}\n\n' for c in chunks)
    if done:
        out += 'data: [DONE]\n\n'
    return out.encode('utf-8')


@pytest.mark.asyncio
async def test_worker_refuses_cli_engines_and_custom_loops_removed(tmp_path, monkeypatch, capsys):
    import sys
    import open_webui.cove.worker as worker

    assert not hasattr(worker, 'run_claude'), 'Custom Claude HTTP loop must not exist in worker.py'
    assert not hasattr(worker, 'run_codex'), 'Custom Codex HTTP loop must not exist in worker.py'

    spec_file = tmp_path / 'spec-claude.json'
    spec_file.write_text(json.dumps({
        'engine': 'claude',
        'model': 'cove:model:open_router/acme/fast:free',
        'workspace_dir': str(tmp_path / 'ws'),
        'fcc_base_url': 'http://127.0.0.1:9',
    }), encoding='utf-8')
    monkeypatch.setattr(sys, 'argv', ['worker.py', str(spec_file)])
    rc = worker.main()
    out = capsys.readouterr().out
    assert rc == 64, out
    ev = json.loads(out.strip().splitlines()[-1])
    assert ev['type'] == 'error' and ev['code'] == 'CUSTOM_LOOP_RETIRED'
    assert not (tmp_path / 'ws' / 'index.html').exists()


@pytest.mark.asyncio
async def test_unprovisioned_cli_engines_disabled_in_status_and_rejected_on_submit(owui, fcc_adapter, tmp_path):
    from fastapi import FastAPI
    from open_webui.cove.service import CoveOrchestrator
    from open_webui.cove.store import CoveWorkspaceStore
    from open_webui.cove.cli_runner import OfficialCliEngineRunner
    from open_webui.routers import cove as cove_router
    from open_webui.utils.auth import get_current_user

    store = CoveWorkspaceStore(tmp_path / 'prod-store')
    # Production OfficialCliEngineRunner with allow_test_double=False (the default)
    runner = OfficialCliEngineRunner(provision_root=tmp_path / 'empty-cli-provision', allow_test_double=False)
    assert runner.allow_test_double is False
    orch = CoveOrchestrator(store, fcc_adapter, cli_runner=runner)

    app = FastAPI()
    app.include_router(cove_router.router, prefix='/api/v1/cove')
    app.state.cove_orchestrator = orch

    def fake_user():
        return make_user('user_a_001', 'user', 'Alice')

    app.dependency_overrides[get_current_user] = fake_user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as c:
        st = await c.get('/api/v1/cove/status')
        assert st.status_code == 200, st.text
        data = st.json()
        assert ADMIN_TOKEN not in st.text and PROXY_TOKEN not in st.text
        assert data['engines']['claude']['available'] is False
        assert data['engines']['codex']['available'] is False
        assert data['engines']['claude']['implementation'] == 'cc-clone-bwrap-sandbox'
        assert '0.1.0-cove.46441cb' in data['engines']['claude']['reason']
        assert '0.180.0' in data['engines']['codex']['reason']
        assert data['engines']['claude']['executionMode'] == 'cc-clone'
        assert 'cliEngines' in data
        assert isinstance(data['engines']['chat']['available'], bool)

        r = await c.post('/api/v1/cove/code/send', json={'model': 'cove:model:open_router/acme/fast:free', 'engine': 'claude', 'text': 'build'})
        assert r.status_code == 422, r.text
        detail = r.json()['detail']
        assert detail['code'] == 'CLI_ENGINE_NOT_PROVISIONED'
        assert detail['engine'] == 'claude'
        assert detail['neverSubstituted'] is True
        assert '0.1.0-cove.46441cb' in detail['message']
        # Rejected before project creation and before any worker/job run
        assert store.list_projects('user_a_001', mode='code') == []


@pytest.mark.asyncio
async def test_cli_provenance_and_handoffs_persisted_in_messages(owui):
    c = owui.client
    orig = owui.orch.cli_runner.run_engine_job

    async def custom_run(*args, **kwargs):
        res = await orig(*args, **kwargs)
        if res.get('final'):
            res['final']['handoffs'] = [{'fromModel': 'cove:model:a', 'toModel': 'cove:model:b', 'reason': 'quota', 'checkpointRev': 'rev1'}]
            res['final']['executionMode'] = 'official-cli'
            res['final']['fixture'] = False
            res['final']['cli_version'] = '2.1.358'
        return res

    owui.orch.cli_runner.run_engine_job = custom_run
    r = await c.post('/api/v1/cove/code/send', json={'model': 'cove:model:open_router/acme/fast:free', 'engine': 'claude', 'text': 'build with handoff'})
    assert r.status_code == 200, r.text
    pid = r.json()['chat']['id']
    chat = await wait_not_busy(c, '/api/v1/cove/build', pid)
    last = chat['last']
    assert last['executionMode'] == 'official-cli'
    assert last['cliVersion'] == '2.1.358'
    assert last['fixture'] is False
    assert last['handoffs'] and last['handoffs'][0]['reason'] == 'quota'


@pytest.mark.asyncio
async def test_real_worker_chat_streams_sse_and_surfaces_quota_without_fallback(tmp_path, capsys):
    import open_webui.cove.worker as worker

    def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse_text([
            {'model': 'vendor/m:free', 'choices': [{'index': 0, 'delta': {'content': 'Hello '}}]},
            {'model': 'vendor/m:free', 'choices': [{'index': 0, 'delta': {'content': 'stream'}}]},
        ]), headers={'content-type': 'text/event-stream'})

    client = httpx.Client(transport=httpx.MockTransport(ok_handler), base_url='http://127.0.0.1:8082')
    rc = worker.run_chat(client, {'model': 'cove:model:open_router/acme/fast:free', 'messages': [{'role': 'user', 'content': 'hi'}]}, [])
    client.close()
    assert rc == 0
    events = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert events[-1]['type'] == 'done' and events[-1]['text'] == 'Hello stream'

    # 429 quota failure -> error kind quota, NO model switch attempted
    seen_models = []
    def quota_handler(request: httpx.Request) -> httpx.Response:
        seen_models.append(json.loads(request.content.decode('utf-8')).get('model'))
        return httpx.Response(429, json={'error': {'message': 'Rate limit exceeded'}})
    client = httpx.Client(transport=httpx.MockTransport(quota_handler), base_url='http://127.0.0.1:8082')
    rc = worker.run_chat(client, {'model': 'cove:model:open_router/acme/fast:free', 'messages': [{'role': 'user', 'content': 'hi'}]}, [])
    client.close()
    assert rc == 2
    assert len(seen_models) == 1  # never tried another model
    events = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert events[-1]['type'] == 'error' and events[-1]['failure_kind'] == 'quota'


# ----- Child environment sanitization (model code runs in bwrap OS sandbox, not Python hooks) -----


def test_clean_subprocess_env_strips_secret_variables(monkeypatch, tmp_path):
    from open_webui.cove import sandbox
    assert not hasattr(sandbox, 'run_python_in_sandbox'), 'Python-audit-only model runner must be retired'
    assert not hasattr(sandbox, 'execute_workspace_tool')
    monkeypatch.setenv('COVE_ADMIN_TOKEN', 'secret-admin-should-not-leak')
    monkeypatch.setenv('ANTHROPIC_AUTH_TOKEN', 'secret-proxy-should-not-leak')
    monkeypatch.setenv('OPENROUTER_API_KEY', 'secret-provider-should-not-leak')
    env = sandbox.clean_subprocess_env(tmp_path)
    assert 'COVE_ADMIN_TOKEN' not in env
    assert 'ANTHROPIC_AUTH_TOKEN' not in env
    assert 'OPENROUTER_API_KEY' not in env
    assert env['HOME'] == str(tmp_path) and env['TEMP'] == str(tmp_path)

@pytest.mark.asyncio
async def test_deployment_actions_use_native_admin_and_same_origin(owui, monkeypatch):
    monkeypatch.setenv('COVE_ENABLE_HOST_DIAGNOSTICS', '1')
    headers = {'Origin': 'http://127.0.0.1', 'Sec-Fetch-Site': 'same-origin'}
    owner = make_user('release_owner', 'admin')
    p = owui.store.create_project(owner.id, title='Fixture', mode='code', engine='codex', profile='qa')
    base = '/api/v1/cove/projects/' + p['id']
    actions = [('PUT', '/host-diagnostics', {'enabled': False}),
               ('POST', '/deployment/review', {}),
               ('POST', '/deployment/approve', {'digest': 'a'*64, 'requestId': 'a'*32}),
               ('POST', '/deployment/cancel', {'digest': 'a'*64, 'requestId': 'a'*32})]
    for user, expected in [(None,401), (make_user(owner.id, 'user'),401), (make_user('other','admin'),404)]:
        owui.current['user'] = user
        for method, route, data in actions:
            r = await owui.client.request(method, base+route, json=data, headers=headers)
            assert r.status_code == expected
    owui.current['user'] = owner
    for method, route, data in actions:
        r = await owui.client.request(method, base+route, json=data)
        assert r.status_code == 403
    r = await owui.client.put(base+'/host-diagnostics', json={'enabled':False}, headers=headers)
    assert r.status_code == 200
