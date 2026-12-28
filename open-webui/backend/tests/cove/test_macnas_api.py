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
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture/api/v1/cove/',
            headers={'Origin':'http://fixture','Sec-Fetch-Site':'same-origin'})
        self.addAsyncCleanup(self.client.aclose)

    @unittest.skipUnless(os.getenv('COVE_CLONE_QA') == '1', 'requires private Linux cc-clone canary')
    async def test_real_cc_clone_send_and_continue(self):
        import io
        import json
        import shutil
        from open_webui.cove.cli_runner import OfficialCliEngineRunner
        from test_cc_clone_linux import stream
        root = self.root/'provision'
        entry = root/'cc-clone'/'runtime.cjs'
        entry.parent.mkdir(parents=True)
        shutil.copyfile(Path(__file__).resolve().parents[2]/'open_webui/cove/cc_clone/runtime.cjs',entry)
        self.orch.cli_runner = OfficialCliEngineRunner(provision_root=root)
        model = 'cove:model:fixture/first'
        self.adapter.validate_route.return_value = dict(ok=True, engine='claude', model=model, routeKind='model')
        self.adapter.proxy_token = 'SYNTHETIC_FAKE_GATEWAY_TOKEN_FOR_TEST_1234'
        requests = []
        replies = [
            stream(('Write',dict(file_path='hello.txt',content='hello'))), stream('Created'),
            stream(('Read',dict(file_path='hello.txt'))),
            stream(('Edit',dict(file_path='hello.txt',old_string='hello',new_string='continued'))),
            stream('Edited'),
        ]

        class Upstream:
            def __init__(self,*args,**kwargs):
                pass

            def request(inner, verb, url, body, headers):
                self.assertTrue(url.endswith('/messages'))
                self.assertEqual(headers['X-Cove-Engine'],'claude')
                requests.append(json.loads(body))

            def getresponse(inner):
                data = io.BytesIO(replies.pop(0))
                h = {'content-type':'text/event-stream','x-cove-served-model':'fixture/first'}
                return NS(status=200, getheader=h.get, getheaders=h.items, read1=data.read1)

            def close(self):
                pass

        with patch('http.client.HTTPConnection', Upstream):
            await self.post(expected=422,engine='claude',model=model,text='/macnas inspect')
            self.assertFalse(requests)
            pid = await self.post(engine='claude',model=model,text='Create hello.txt')
            ws = self.store.workspace_dir(self.user.id, pid)
            project = self.store.get_project(self.user.id,pid)
            self.assertTrue((ws/'hello.txt').exists(), str(project.get('messages',[]))[-450:])
            self.assertEqual((ws/'hello.txt').read_bytes(), b'hello')
            self.store.update_project(self.user.id, pid, {'hostDiagnosticsEnabled': True})
            with patch('open_webui.cove.cli_runner.collect', new_callable=AsyncMock) as diagnostic:
                same = await self.post(id=pid,engine='claude',model=model,text='Update hello.txt')
                diagnostic.assert_not_awaited()
            self.assertEqual(same,pid)
            self.assertEqual((ws/'hello.txt').read_bytes(), b'continued')
            project = self.store.get_project(self.user.id,pid)
            self.assertEqual(len(project['messages']),4)
            for msg in project['messages'][1::2]:
                self.assertEqual(msg['executionMode'],'cc-clone')
                self.assertEqual(msg['cliVersion'],'0.1.0-cove.46441cb')
                self.assertEqual(msg['model'],'fixture/first')
            self.assertEqual(len(requests),5)
            self.assertIn('hello',str(requests[3]['messages'][-1]))
            self.assertFalse(replies)

    async def post(self, path='code/send', expected=200, **extra):
        body = dict(engine='codex',model='cove:model:groq/qa',text='/macnas inspect')
        r = await self.client.post(path,json={**body,**extra})
        self.assertEqual(r.status_code,expected,r.text[:160])
        if expected == 200:
            await asyncio.gather(*self.orch._tasks.values())
            return r.json()['chat']['id']

    @unittest.skipUnless(os.getenv("COVE_MANAGED_QA")=="1", "requires disposable managed host")
    async def test_private_worker(self):
        import base64
        import json
        from test_managed_linux import fixture
        router = sys.modules['open_webui.routers.cove']
        self.enterContext(patch.object(router, '_lookup_managed_admin', AsyncMock(return_value=self.user)))
        readings = self.enterContext(patch.object(router, 'collect_host_diagnostics', AsyncMock(return_value={'synthetic':True})))
        pid = fixture(self.store,self.user.id,host=True)
        project = f'projects/{pid}/'
        base = project + 'deployment/'
        origin = os.environ['COVE_DEPLOY_PUBLIC_ORIGIN']
        async def post(action, body, status=200, site=origin):
            r = await self.client.post(base+action,json=body,headers={'Origin':site})
            self.assertEqual(r.status_code,status,action)
            return r.json()
        def approval(data):
            return {k:data['review'][k] for k in ('digest','requestId')}
        early = approval(await post('review',{}))
        await post('approve',{**early,'managed':'true'},422)
        self.assertEqual((await post('approve',early))['managed']['status'],'idle')
        await post('cancel',early)
        r = await self.client.put(project+'host-diagnostics',json={'enabled':True})
        self.assertEqual(r.status_code,200)
        args = approval(await post('review',{}))
        self.assertNotEqual(early,args)
        self.assertEqual((await post('approve',{**args,'managed':True}))['managed']['status'],'building')
        mgr = self.orch._managed_deployer
        e = mgr.entries[(self.user.id,pid)]
        async def cleanup():
            await asyncio.to_thread(mgr.stop,self.user.id,pid)
            await asyncio.wait_for(e['task'],20)
        self.addAsyncCleanup(cleanup)
        for _ in range(450):
            state = (await self.client.get(base+'status')).json()['managed']
            if state['status'] not in ('building','validating'): break
            await asyncio.sleep(.2)
        self.assertEqual(state['status'],'published',state)
        again = await post('start',args)
        self.assertEqual(again['managed']['status'],'published')
        self.assertEqual(len(mgr.entries),1)
        await post('session',{},403,'https://fixture.invalid')
        self.assertFalse(mgr.tickets)
        session = await post('session',{})
        self.assertEqual(session['sandbox'],'allow-scripts')
        url = origin + session['url']
        iframe = {'Sec-Fetch-Dest':'iframe','Sec-Fetch-Site':'same-origin'}
        opaque = {'Origin':'null','Sec-Fetch-Site':'cross-site','Sec-Fetch-Dest':'empty'}
        async def get(path,headers,expected=200):
            r = await self.client.get(url+path,headers=headers)
            self.assertEqual(r.status_code,expected,path)
            return r
        await get('',opaque,401)
        await get('api/overview',opaque,401)
        root = await get('',iframe)
        await get('',iframe,401)
        await get('api/overview',iframe,401)
        self.assertIn("sandbox allow-scripts;",root.headers['content-security-policy'])
        self.assertEqual(root.headers['cache-control'],'no-store')
        results = {'':root}
        for asset in e['assets']:
            if asset!='index.html':
                results[asset] = await get(asset,{**opaque,'Sec-Fetch-Dest':'script'})
        results['api/overview'] = await get('api/overview',opaque)
        self.assertEqual(results['api/overview'].json()['count'],7)
        await get('backend/main.py',opaque,404)
        for _ in range(2):
            results['api/cove/host-diagnostics'] = await get('api/cove/host-diagnostics',opaque)
        readings.assert_awaited_once()
        token = url.split('/')[-2]
        capture = {key:dict(headers={k:v.replace(token,'x'*43) for k,v in r.headers.items()},
                     body=base64.b64encode(r.content).decode()) for key,r in results.items()}
        if os.getenv('COVE_QA_CAPTURE'):
            Path(os.environ['COVE_QA_CAPTURE']).write_text(json.dumps(capture))
        r = await self.client.put(project+'host-diagnostics',json={'enabled':False})
        self.assertEqual(r.status_code,200)
        await get('api/overview',opaque,401)
        await asyncio.wait_for(e['task'],15)
        self.assertFalse(e['runtime'].alive())

    @unittest.skipUnless(os.getenv("COVE_MANAGED_QA")=="1", "requires disposable managed host")
    async def test_check_only(self):
        import json
        from test_managed_linux import fixture, TEST
        from open_webui.cove import managed_deployment as worker
        self.client.headers["Origin"]=os.environ["COVE_DEPLOY_PUBLIC_ORIGIN"]
        router=sys.modules['open_webui.routers.cove']
        role=self.enterContext(patch.object(router,'_lookup_managed_admin',AsyncMock(return_value=self.user)))
        readings=self.enterContext(patch.object(router,'collect_host_diagnostics',AsyncMock(side_effect=AssertionError)))
        owner=self.user.id
        manager=router._managed_deployer(self.orch)
        base=lambda pid:f'projects/{pid}/test-build/'
        async def post(pid,action,body=None,status=200,headers=None):
            res=await self.client.post(base(pid)+action,json={} if body is None else body,headers=headers)
            self.assertEqual(res.status_code,status,res.text[:250])
            if status==200:return res.json()['check']
        def args(r):return {k:r[k] for k in ('digest','mode','requestId')}
        async def wait(pid):
            r=manager.checks.records[owner,pid]
            await asyncio.wait_for(asyncio.shield(r['task']),130)
            res=await self.client.get(base(pid)+'status')
            self.assertEqual(res.status_code,200)
            self.assertEqual(res.headers.get('cache-control'),'no-store')
            self.assertFalse(manager.entries or manager.tickets)
            self.assertFalse(list(self.store.root.glob('cove-managed-*')))
            return res.json()['check']
        pid=fixture(self.store,owner,host=True,req='fastapi\nuvicorn[standard]\nsqlmodel\npsutil\nhttpx\npydantic\nstarlette\n',
                    test=TEST+'\nimport psutil, sqlmodel\ndef test_stack(): assert psutil.Process().pid>0\n')
        w=self.store.workspace_dir(owner,pid)
        seed=Path(os.environ['COVE_QA_PINNED_SEED'])
        pkg=json.loads((seed/'package.json').read_text())
        pkg['scripts']={'build':'vite build','postinstall':'exit 66'}
        f=w/'frontend'
        (f/'package.json').write_text(json.dumps({**pkg,'dependencies':{'vite':'^5.2.10','react':'^18.2.0'}}))
        self.store.save_checkpoint(owner,pid)
        self.user.role='user'
        await post(pid,'review',status=403)
        self.user.role='admin'
        self.user.id='other'
        await post(pid,'review',status=404)
        self.user.id=owner
        await post(pid,'review',status=403,headers={'Sec-Fetch-Site':'cross-site'})
        await post(pid,'review',status=403,headers={'Origin':'null'})
        await post(pid,'review',status=403,headers={'Origin':'https://private.invalid'})
        self.orch._project_busy[pid]=True
        await post(pid,'review',status=409)
        self.orch._project_busy.pop(pid)
        blocked=await post(pid,'review')
        self.assertEqual(blocked['status'],'blocked')
        self.assertIn('vite 6.4.6',blocked['message'])
        await post(pid,'approve',args(blocked),409)
        (f/'package.json').write_text(json.dumps(pkg))
        (f/'index.html').write_text('<div id="root"></div><script type="module" src="./main.tsx"></script>')
        (f/'vite.config.js').write_text("import react from '@vitejs/plugin-react';export default {plugins:[react()]}")
        (f/'main.tsx').write_text("import React from 'react';import {createRoot} from 'react-dom/client';import axios from 'axios';import {LineChart} from 'recharts';axios.get('./api/overview').then(()=>createRoot(document.getElementById('root')!).render(<LineChart width={100} height={80}/>));")
        self.store.save_checkpoint(owner,pid)
        deployment=(await self.client.post(f'projects/{pid}/deployment/review',json={})).json()['review']
        record=await post(pid,'review')
        self.assertEqual(record['status'],'pending-review',record)
        self.assertNotEqual(deployment['digest'],record['digest'])
        token=args(record)
        await post(pid,'approve',{**token,'mode':'deployment'},422)
        await post(pid,'approve',{**token,'managed':True},422)
        await post(pid,'approve',{**token,'digest':deployment['digest']},409)
        await post(pid,'approve',token,403,{'Sec-Fetch-Site':'same-site'})
        self.assertGreaterEqual((await self.client.post(f'projects/{pid}/deployment/approve',json=token)).status_code,400)
        manager.checks.records[owner,pid]['expires']=0
        await post(pid,'approve',token,409)
        token=args(await post(pid,'review'))
        await post(pid,'cancel',token)
        await post(pid,'approve',token,409)
        token=args(await post(pid,'review'))
        other=fixture(self.store,owner,runtime='static',vite=False)
        other_token=args(await post(other,'review'))
        await post(other,'approve',token,409)
        self.assertEqual((await post(pid,'approve',token))['status'],'building')
        await post(pid,'approve',token,409)
        await post(other,'approve',other_token,409)
        result=await wait(pid)
        print('TEST-ONLY full-stack',result['status'],result['results'],flush=True)
        self.assertEqual(result['status'],'passed',result)
        self.assertIn('pytest: 2 passed',result['results'])
        self.assertIn('Vite build · exit 0',result['results'])
        self.assertEqual(self.store.get_project(owner,pid)['deploymentReview']['status'],'pending-review')
        await post(pid,'approve',token,409)
        await post(other,'approve',other_token)
        self.assertEqual((await wait(other))['status'],'passed')
        self.assertGreaterEqual((await self.client.post(f'projects/{other}/deployment/session',json={})).status_code,400)
        (w/'cove-deploy.json').unlink()
        (w/'backend/tests/test_app.py').write_text("def test_bad(): assert False, 'private-synthetic-marker'\n")
        self.store.save_checkpoint(owner,pid)
        token=args(await post(pid,'review'))
        await post(pid,'approve',token)
        result=await wait(pid)
        self.assertEqual(result['status'],'failed')
        self.assertIn('pytest · exit 1',result['results'])
        self.assertNotIn('private-synthetic-marker',str(result))
        for code, evidence in [
            ("def test_skip():\n import pytest;pytest.skip('fixture')\n", "pytest: 1 skipped"),
            ("def test_drift():\n import os;os.remove('frontend/package.json')\n", "pytest: 1 passed"),
        ]:
            (w/'backend/tests/test_app.py').write_text(code)
            self.store.save_checkpoint(owner,pid)
            token=args(await post(pid,'review'))
            await post(pid,'approve',token)
            result=await wait(pid)
            self.assertEqual(result['status'],'failed',result)
            self.assertIn(evidence,result['results'])
            self.assertTrue((f/'package.json').is_file())
        (w/'backend/tests/test_app.py').write_text("def test_sleep():\n import time;time.sleep(50)\n")
        self.store.save_checkpoint(owner,pid)
        token=args(await post(pid,'review'))
        await post(pid,'approve',token)
        await asyncio.sleep(1)
        await post(pid,'cancel',token)
        self.assertEqual((await wait(pid))['status'],'cancelled')
        token=args(await post(pid,'review'))
        role.return_value=NS(id=owner,role='user')
        await post(pid,'approve',token)
        self.assertEqual((await wait(pid))['status'],'cancelled')
        role.return_value=self.user
        with patch.object(worker,'BUILD_SECONDS',0.3):
            token=args(await post(pid,'review'))
            await post(pid,'approve',token)
            expired=await wait(pid)
            self.assertEqual(expired['status'],'failed')
            self.assertIn('deadline',expired['message'])
        token=args(await post(pid,'review'))
        (w/'backend/main.py').write_text('drift')
        await post(pid,'approve',token,409)
        self.store.save_checkpoint(owner,pid)
        token=args(await post(pid,'review'))
        (w/'backend/main.py').write_text('new revision')
        self.store.save_checkpoint(owner,pid)
        await post(pid,'approve',token,409)
        readings.assert_not_called()
        self.adapter.validate_route.assert_not_called()
        self.runner.run_engine_job.assert_not_called()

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
        r=await self.client.post(f'projects/{pid}/deployment/review',json={})
        self.assertEqual(r.status_code,403)
        self.user.role='admin'
        r=await self.client.post(f'projects/{pid}/deployment/review',json={})
        self.assertEqual(r.status_code,200,r.text)
        rec=r.json()['review']
        self.assertEqual(rec['status'],'pending-review')
        self.assertEqual(len(rec['files']),2)
        decision={'digest':rec['digest'],'requestId':rec['requestId']}
        for data in (dict(decision,digest='0'*64),dict(decision,requestId='0'*32),dict(decision,approvedBy='fake')):
            r=await self.client.post(f'projects/{pid}/deployment/approve',json=data)
            self.assertEqual(r.status_code,422)
        for headers in [{'Sec-Fetch-Site':'same-site'},{'Sec-Fetch-Site':'cross-site'},{'Origin':'null'}]:
            r=await self.client.post(f'projects/{pid}/deployment/approve',json=decision,headers=headers)
            self.assertEqual(r.status_code,403)
        r=await self.client.post(f'projects/{pid}/deployment/approve',json={'digest':'wrong'})
        self.assertEqual(r.status_code,422)
        r=await self.client.post(f'projects/{pid}/deployment/approve',json={'digest':rec['digest'],'requestId':rec['requestId']})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()['review']['status'],'approved-awaiting-deployer')
        self.adapter.validate_route.assert_not_called()
        self.runner.run_engine_job.assert_not_called()
        self.user.role='user'
        r=await self.client.post(f'projects/{pid}/deployment/cancel',json=decision)
        self.assertEqual(r.status_code,403)
        self.user.role='admin'
        self.user.id='other'
        r=await self.client.post(f'projects/{pid}/deployment/cancel',json={'digest':rec['digest'],'requestId':rec['requestId']})
        self.assertEqual(r.status_code,404)

    async def test_scoped_preference_role_retry_idempotency_and_revocation(self):
        pid=await self.post(text='Build dashboard', operationId='fixture-op')
        run=self.runner.run_engine_job
        self.assertEqual(await self.post(text='Build dashboard', operationId='fixture-op'),pid)
        self.assertEqual(run.await_count,1)
        url=f'projects/{pid}/host-diagnostics'
        for body in ({'enabled':'true'},{'enabled':1},{'enabled':True,'role':'admin'}):
            self.assertEqual((await self.client.put(url,json=body)).status_code,422)
        self.assertEqual((await self.client.put(url,json={'enabled':True})).status_code,200)
        for path in ('code/send', 'code/retry'):
            denied = await self.client.post(path, json={'id':pid,'text':'server status','engine':'codex'},
                                            headers={'Sec-Fetch-Site':'same-site'})
            self.assertEqual(denied.status_code,403)
        self.assertEqual(run.await_count,1)
        await self.post('code/retry',id=pid)
        self.assertTrue(run.call_args.kwargs['host_diagnostics'])
        self.assertIn('cove-deploy.json',run.call_args.kwargs['prompt'])
        self.user.role='user'
        await self.post(id=pid,text='Server status',hostDiagnosticsEnabled=True)
        self.assertNotIn('host_diagnostics',run.call_args.kwargs)
        self.user.role='admin'
        os.environ['COVE_ENABLE_HOST_DIAGNOSTICS']='0'
        await self.post(id=pid,text='Server status')
        self.assertNotIn('host_diagnostics',run.call_args.kwargs)
        self.assertEqual((await self.client.put(url,json={'enabled':True})).status_code,422)
        os.environ['COVE_ENABLE_HOST_DIAGNOSTICS']='1'
        async def revoke(*args):
            self.assertEqual((await self.client.put(url,json={'enabled':False})).status_code,200)
            return {'ok':True}
        self.adapter.validate_route.side_effect=revoke
        await self.post(id=pid,text='Server status')
        self.assertNotIn('host_diagnostics',run.call_args.kwargs)

    async def test_project_mutations_require_owned_idle_code_and_same_origin(self):
        p=self.store.create_project(self.user.id,title='Owned',mode='code',engine='codex',profile='qa')
        chat=self.store.create_project(self.user.id,title='Chat',mode='chat',engine='chat',profile='qa')
        async def expect(pid,status,headers=None):
            for path,method,payload in [('host-diagnostics','PUT',{'enabled':True}),
                                        ('deployment/review','POST',{}),
                                        ('deployment/approve','POST',{'requestId':'a'*32,'digest':'a'*64}),
                                        ('deployment/cancel','POST',{'requestId':'a'*32,'digest':'a'*64})]:
                res=await self.client.request(method,f'projects/{pid}/{path}',json=payload,headers=headers)
                self.assertEqual(res.status_code,status)
        pid=p['id']
        await expect(chat['id'],404)
        await expect(pid,403,{'Sec-Fetch-Site':'cross-site'})
        await expect(pid,403,{'Content-Type':'text/plain'})
        self.orch._project_busy[pid]='active'
        await expect(pid,409)
        self.orch._project_busy.clear()
        self.store.update_project(self.user.id,pid,{'busy':True})
        await expect(pid,409)
        self.user.id='other'
        await expect(pid,404)
