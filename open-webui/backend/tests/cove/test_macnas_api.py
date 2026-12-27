"""Disposable ASGI jobs with a synthetic authenticated user and a recording runner."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI


@unittest.skipUnless(sys.platform.startswith('linux') and os.geteuid() != 0,
                     'authorization requires a non-root Linux host')
class DiagnosticAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.user = NS(id='fixture-owner', role='admin')
        auth = NS(get_admin_user=lambda: self.user, get_verified_user=lambda: self.user)
        modules = patch.dict(sys.modules, {'open_webui.env': NS(DATA_DIR=self.root), 'open_webui.utils.auth': auth})
        modules.start()
        self.addCleanup(modules.stop)
        from open_webui.routers.cove import router, CoveOrchestrator, CoveWorkspaceStore, get_verified_user
        env = patch.dict(os.environ, COVE_ENABLE_HOST_DIAGNOSTICS='1')
        env.start()
        self.addCleanup(env.stop)
        self.store = CoveWorkspaceStore(self.root/'data')
        self.adapter = NS(base_url='http://127.0.0.1:1', proxy_token='fixture',
                          validate_route=AsyncMock(return_value={'ok':True}))
        self.runner = NS(provisioning_status=Mock(return_value={'available':True}),
                         run_engine_job=AsyncMock(return_value={'ok':False,'error':{
                             'code':'FIXTURE_END','failure_kind':'internal','message':'Offline fixture'}}))
        app = FastAPI()
        app.dependency_overrides[get_verified_user] = lambda: self.user
        app.include_router(router, prefix='/api/v1/cove')
        app.state.cove_orchestrator = self.orch = CoveOrchestrator(self.store,self.adapter,cli_runner=self.runner)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture/api/v1/cove/')
        self.addAsyncCleanup(self.client.aclose)

    async def post(self, path='code/send', expected=200, **extra):
        body = dict(engine='codex',model='cove:model:groq/qa',text='/macnas inspect')
        r = await self.client.post(path,json={**body,**extra})
        self.assertEqual(r.status_code,expected,r.text[:160])
        if expected == 200:
            await asyncio.gather(*self.orch._tasks.values())
            return r.json()['chat']['id']

    async def test_auth_before_routing(self):
        del os.environ['COVE_ENABLE_HOST_DIAGNOSTICS']
        await self.post(expected=422)
        os.environ['COVE_ENABLE_HOST_DIAGNOSTICS']='1'
        await self.post('chat/send',403)
        await self.post(expected=403,engine='chat')
        self.user.role='user'
        await self.post(expected=403,role='admin',host_diagnostics=True)
        self.adapter.validate_route.assert_not_called()
        self.runner.run_engine_job.assert_not_called()
        self.assertFalse(self.store.list_projects(self.user.id,mode='code'))

    async def test_retry_rechecks_role_and_does_not_inherit_in_history(self):
        pid = await self.post()
        run = self.runner.run_engine_job
        self.assertIs(run.call_args.kwargs['host_diagnostics'], True)
        await self.post('chat/retry',409,id=pid)
        project = self.store.get_project(self.user.id, pid)
        project['handoff'] = {'rev': 'offline-revision'}
        # Exercise the real retry API with a checkpoint present. No denied request may restore files.
        with patch.object(self.store, 'get_project', return_value=project), \
                patch.object(self.store, 'recover_missing_files') as recover:
            self.user.role='user'
            await self.post('code/retry',403,id=pid)
            self.user.role='admin'
            os.environ['COVE_ENABLE_HOST_DIAGNOSTICS']='0'
            await self.post('code/retry',422,id=pid)
            recover.assert_not_called()
        os.environ['COVE_ENABLE_HOST_DIAGNOSTICS']='1'
        self.assertEqual(run.await_count,1)
        await self.post('code/retry',id=pid)
        self.assertIs(run.call_args.kwargs['host_diagnostics'],True)
        await self.post(id=pid,text='ordinary follow-up',host_diagnostics=True)
        self.assertNotIn('host_diagnostics',run.call_args.kwargs)
        await self.post('code/retry',id=pid)
        self.assertNotIn('host_diagnostics',run.call_args.kwargs)
        self.assertEqual(run.await_count,4)

    async def test_title_and_nonowned_workspace_do_not_authorize(self):
        project=self.store.create_project(self.user.id,title='/macnas title',mode='code',
                                          engine='codex',profile='cove:model:groq/qa')
        await self.post('code/retry',id=project['id'])
        self.assertNotIn('host_diagnostics',self.runner.run_engine_job.call_args.kwargs)
        self.user.id='other-user'
        await self.post(expected=403,id=project['id'])
        await self.post('code/retry',404,id=project['id'])
        self.assertEqual(self.runner.run_engine_job.await_count,1)

    async def test_scoped_diagnostics_preference(self):
        pid = await self.post(text='ordinary build')
        run = self.runner.run_engine_job
        self.assertNotIn('host_diagnostics', run.call_args.kwargs)
        self.user.role='user'
        r=await self.client.put(f'projects/{pid}/host-diagnostics',json={'enabled':True})
        self.assertEqual(r.status_code,403)
        self.user.role='admin'
        r=await self.client.put(f'projects/{pid}/host-diagnostics',json={'enabled':True})
        self.assertEqual(r.status_code,200,r.text)
        await self.post(id=pid,text='inspect my server')
        self.assertIs(run.call_args.kwargs['host_diagnostics'],True)
        r=await self.client.put(f'projects/{pid}/host-diagnostics',json={'enabled':False})
        self.assertEqual(r.status_code,200,r.text)
        await self.post(id=pid,text='ordinary code command')
        self.assertNotIn('host_diagnostics',run.call_args.kwargs)

    async def test_deployment_review_approval_routes(self):
        import json
        p=self.store.create_project(self.user.id,title='Pulse fixture',mode='code',engine='codex',profile='cove:model:groq/qa')
        pid=p['id']
        workspace=self.store.workspace_dir(self.user.id,pid)
        plan={'version':1,'runtime':'python-fastapi','summary':'Private fixture',
              'build':[],'start':'uvicorn backend.main:app','healthPath':'/health',
              'access':'private-lan','authentication':'required','hostDiagnostics':False,'testEvidence':'Fixture only'}
        (workspace/'cove-deploy.json').write_text(json.dumps(plan))
        (workspace/'app.py').write_text('never execute this')
        self.store.save_checkpoint(self.user.id,pid)
        self.user.role='user'
        r=await self.client.post(f'projects/{pid}/deployment/review')
        self.assertEqual(r.status_code,403)
        self.user.role='admin'
        r=await self.client.post(f'projects/{pid}/deployment/review')
        self.assertEqual(r.status_code,200,r.text)
        rec=r.json()['review']
        self.assertEqual(rec['status'],'pending-review')
        r=await self.client.post(f'projects/{pid}/deployment/approve',json={'digest':'wrong'})
        self.assertEqual(r.status_code,422)
        r=await self.client.post(f'projects/{pid}/deployment/approve',json={'digest':rec['digest']})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()['review']['status'],'approved-awaiting-deployer')
        self.adapter.validate_route.assert_not_called()
        self.runner.run_engine_job.assert_not_called()
        self.user.id='other'
        r=await self.client.post(f'projects/{pid}/deployment/cancel',json={'digest':rec['digest']})
        self.assertEqual(r.status_code,404)
