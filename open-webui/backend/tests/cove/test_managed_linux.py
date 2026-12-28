"""Opt-in disposable Linux acceptance. Requires empty QA state and provisioned caches."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest

pkg = types.ModuleType("_managed_linux")
pkg.__path__ = [str(Path(__file__).resolve().parents[2]/"open_webui"/"cove")]
sys.modules[pkg.__name__] = pkg
from _managed_linux import managed_deployment as md
from _managed_linux.deploy_requests import review, approve, cancel
from _managed_linux.store import CoveWorkspaceStore

# Never silently fall back to the retired Vite 5 seed in opt-in QA.
QA_VITE = '6.4.6'


def checked_vite(lock=None):
    if os.getenv('COVE_QA_VITE_VERSION', QA_VITE) != QA_VITE:
        raise ValueError('Use the audited Vite QA version')
    if lock is not None:
        packages = json.loads(lock)['packages']
        versions = {row.get('version') for name, row in packages.items()
                    if name.endswith('node_modules/vite')}
        if versions != {QA_VITE}:
            raise ValueError('Use the audited Vite lockfile')
    return QA_VITE


APP = """import os
from fastapi import FastAPI
app = FastAPI()
@app.get('/health')
def health(): return {'healthy':True}
@app.get('/api/overview')
def overview(): return {'label':'QA verified','count':7,'runtime_tmp':os.environ.get('TMPDIR')}
"""
TEST = """import os, socket
from pathlib import Path
from fastapi.testclient import TestClient
from backend.main import app

def test_isolated():
    assert os.geteuid() != 0
    assert {n for _,n in socket.if_nameindex()} == {'lo'}
    assert not Path('/home').exists() and not Path('/root').exists()
    assert not Path('/run/user').exists()
    assert not Path('/var/lib').exists()
    assert 'COVE_QA_CANARY' not in os.environ
    assert os.environ.get('TMPDIR') == '/work/tmp'
    assert Path('/work/tmp').is_dir()
    assert Path('/work/tmp').stat().st_dev == Path('/work').stat().st_dev
    assert Path('/tmp').stat().st_dev != Path('/work').stat().st_dev
    assert os.statvfs('/tmp').f_blocks * os.statvfs('/tmp').f_frsize <= 64*1024**2
    assert os.statvfs('/deps/npm').f_flag & os.ST_RDONLY
    assert os.statvfs('/input').f_flag & os.ST_RDONLY
    assert os.statvfs('/tools').f_flag & os.ST_RDONLY
    assert os.statvfs('/deps/wheels').f_flag & os.ST_RDONLY
    assert os.statvfs('/work').f_blocks * os.statvfs('/work').f_frsize <= 768*1024*1024
    status = dict(l.split(':',1) for l in Path('/proc/self/status').read_text().splitlines() if ':' in l)
    assert int(status['NoNewPrivs']) == 1
    assert all(int(status[k],16)==0 for k in ('CapInh','CapEff','CapPrm','CapBnd','CapAmb'))
    assert TestClient(app).get('/api/overview').json()['count']==7
"""
HTML = '<main>Loading</main><script type="module" src="./main.js"></script>'
JS = """fetch('./api/overview').then(r=>r.json()).then(d=>document.querySelector('main').textContent=d.label+' '+d.count)"""


def fixture(store, owner, *, runtime='python-fastapi', host=False, test=TEST, app=APP, vite=True, lock=None, req='fastapi\nuvicorn\n'):
    p=store.create_project(owner,title='Offline QA',mode='code',engine='codex',profile='fixture')
    w=store.workspace_dir(owner,p['id'])
    plan=dict(version=1,runtime=runtime,summary='Local test',build=['exit 71'],start='exit 72',
              healthPath='/health' if runtime!='static' else '/',access='private-lan',
              authentication='required',hostDiagnostics=host,testEvidence='Synthetic')
    (w/'cove-deploy.json').write_text(json.dumps(plan))
    if runtime=='python-fastapi':
        (w/'backend/tests').mkdir(parents=True)
        (w/'backend/main.py').write_text(app)
        (w/'backend/tests/test_app.py').write_text(test)
        (w/'requirements.txt').write_text(req)
    if vite:
        (w/'frontend').mkdir()
        (w/'frontend/package.json').write_text(json.dumps(dict(name='fixture',private=True,
            scripts={'build':'vite build','postinstall':'exit 79'},devDependencies={'vite':checked_vite()})))
        if lock:
            data = Path(lock).read_bytes()
            checked_vite(data)
            (w/'frontend/package-lock.json').write_bytes(data)
        (w/'frontend/index.html').write_text(HTML)
        (w/'frontend/main.js').write_text(JS)
    else:
        (w/'index.html').write_text('<main>Ready</main>')
    store.save_checkpoint(owner,p['id'])
    return p['id']


@unittest.skipUnless(os.getenv("COVE_MANAGED_QA")=="1","requires isolated QA host")
class ManagedLinux(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.store=CoveWorkspaceStore(Path(self.tmp.name)/'state')
        self.m=md.ManagedDeployer(self.store)
        self.user=types.SimpleNamespace(id='qa',role='admin')

    async def asyncTearDown(self):
        for k,e in list(self.m.entries.items()):
            await asyncio.to_thread(self.m.stop,*k)
            if not e['task'].cancelled():await asyncio.wait_for(e['task'],25)
        self.assertFalse(list(self.store.root.glob('cove-managed-*')))
        self.tmp.cleanup()

    async def start(self,**kwargs):
        pid=fixture(self.store,'qa',**kwargs)
        rec=review(self.store,'qa',pid)
        args=(pid,rec['digest'],rec['requestId'])
        approve(self.store,'qa',*args)
        async def lookup(uid):return self.user
        await self.m.start(self.user,*args,lookup)
        e=self.m.entries[('qa',pid)]
        return e,args

    async def finish(self,e):
        for i in range(900):
            if e['status'] not in ('building','validating'):return e['status']
            await asyncio.sleep(.1)
        self.fail('timeout')

    async def test_vite_fastapi(self):
        e,args=await self.start(lock=os.getenv("COVE_QA_VITE_LOCK"))
        self.assertEqual(await self.finish(e),'published',e['message'])
        self.assertEqual(e['health'],200)
        raw,status=await asyncio.to_thread(e['runtime'].get,'/api/absent')
        self.assertEqual(status,404)
        raw,status=await asyncio.to_thread(e['runtime'].get,'/api/overview')
        self.assertEqual((json.loads(raw)['count'],status),(7,200))
        self.assertEqual(json.loads(raw)['runtime_tmp'],'/tmp')
        self.assertIn(b'./assets/',self.m.asset(e,'index.html')[0])
        proc=e['runtime'].proc
        group=Path('/sys/fs/cgroup'+Path(f'/proc/{proc.pid}/cgroup').read_text().strip().split(':')[-1])
        self.assertTrue(group.name.startswith('cove-managed-'))
        self.assertEqual((group/'cpu.max').read_text().strip(),'150000 100000')
        self.assertEqual(int((group/'pids.max').read_text()),64)
        self.assertEqual(int((group/'memory.max').read_text()),512*1024**2)
        self.assertEqual(int((group/'memory.swap.max').read_text()),0)
        cancel(self.store,'qa',*args)
        await asyncio.wait_for(e['task'],15)
        self.assertFalse(e['runtime'].alive())
        self.assertFalse(group.exists() and (group/'cgroup.procs').read_text().strip())
    @unittest.skipUnless(os.getenv("COVE_QA_PINNED_SEED"), "requires audited project stack seed")
    async def test_full_pinned_stack(self):
        # This fixture emulates a larger approved dependency set, not a real user project.
        seed=Path(os.environ["COVE_QA_PINNED_SEED"])
        pid=fixture(self.store,'qa',vite=True,
            req='fastapi\nuvicorn[standard]\nsqlmodel\npsutil\nhttpx\npydantic\nstarlette\n',
            test=TEST+'\nfrom sqlmodel import SQLModel\nimport psutil\n\ndef test_stack_imports(): assert psutil.Process().pid > 0 and SQLModel is not None\n')
        f=self.store.workspace_dir('qa',pid)/'frontend'
        pkg=json.loads((seed/'package.json').read_text());pkg['scripts']={'build':'vite build'}
        (f/'package.json').write_text(json.dumps(pkg))
        data = (seed/'package-lock.json').read_bytes()
        checked_vite(data)
        (f/'package-lock.json').write_bytes(data)
        (f/'index.html').write_text('<div id="root"></div><script type="module" src="./main.tsx"></script>')
        (f/'vite.config.js').write_text("import react from '@vitejs/plugin-react'; export default {plugins:[react()]};")
        (f/'main.tsx').write_text("import React from 'react';import {createRoot} from 'react-dom/client';import axios from 'axios';import {LineChart,Line} from 'recharts';axios.get('./api/overview').then(({data})=>createRoot(document.getElementById('root')!).render(<><h1>{data.label}</h1><LineChart width={100} height={80} data={[{value:data.count}]}><Line dataKey='value'/></LineChart></>));")
        self.store.save_checkpoint('qa',pid)
        rec=review(self.store,'qa',pid);args=(pid,rec['digest'],rec['requestId']);approve(self.store,'qa',*args)
        async def lookup(uid):return self.user
        await self.m.start(self.user,*args,lookup)
        e=self.m.entries[('qa',pid)]
        self.assertEqual(await self.finish(e),'published',e['message']);self.assertEqual(e['health'],200)
        raw,status=await asyncio.to_thread(e['runtime'].get,'/api/overview')
        self.assertEqual((json.loads(raw)['count'],status),(7,200))
        self.assertEqual(json.loads(raw)['runtime_tmp'],'/tmp')
        self.assertIn(b'./assets/',self.m.asset(e,'index.html')[0]);cancel(self.store,'qa',*args)
        await asyncio.wait_for(e['task'],15);self.assertFalse(e['runtime'].alive())

    async def test_failures_never_publish(self):
        for expected,opts in [
            ('install Python packages',dict(req='fastapi==0.0.1\nuvicorn')),
            ('backend tests',dict(test="def test_bad(): assert False, 'synthetic-secret'")),
            ('startup check',dict(app=APP.replace("return {'healthy':True}","from fastapi import HTTPException; raise HTTPException(status_code=503)"))),
        ]:
            with self.subTest(expected=expected):
                e,args=await self.start(vite=False,**opts)
                await asyncio.wait_for(e['task'],60)
                self.assertEqual(e['status'],'failed')
                self.assertIn(expected,e['message'])
                self.assertNotIn('synthetic-secret',e['message'])
                with self.assertRaises(ValueError):self.m.ticket('qa',args[0])

    async def test_interrupt_and_revoke(self):
        for why in ('cancel','downgrade','drift'):
            with self.subTest(why=why):
                self.user.role='admin'
                e,args=await self.start(vite=False,test='def test_wait(): import time; time.sleep(50)')
                await asyncio.sleep(5)
                self.assertEqual(e['status'],'building',e['message'])
                with self.assertRaisesRegex(ValueError,'active'):
                    await self.start(vite=False,runtime='static')
                if why=='cancel':cancel(self.store,'qa',*args)
                elif why=='downgrade':self.user.role='user'
                else:
                    (self.store.workspace_dir('qa',args[0])/'changed.txt').write_text('changed')
                    self.store.save_checkpoint('qa',args[0])
                await asyncio.wait_for(e['task'],12)
                self.assertNotIn('release',e)
                self.assertFalse(e['work'].exists())

    async def test_static_capacity_restart_and_drift(self):
        a,args=await self.start(runtime='static',vite=False)
        self.assertEqual(await self.finish(a),'published',a['message'])
        self.assertIsNone(a['health'])
        token=self.m.ticket('qa',args[0])
        b,other=await self.start(runtime='static',vite=False)
        self.assertEqual(await self.finish(b),'published',b['message'])
        with self.assertRaisesRegex(ValueError,'Stop another'):
            await self.start(runtime='static',vite=False)
        (b['release']/'static/index.html').write_text('different')
        with self.assertRaises(PermissionError):self.m.asset(b,'')
        a['task'].cancel()
        with self.assertRaises(asyncio.CancelledError):await a['task']
        self.assertFalse(a['work'].exists())
        for m in (self.m,md.ManagedDeployer(self.store)):
            with self.assertRaises(PermissionError):m.resolve(token)
        self.user.role='user'
        await asyncio.wait_for(b['task'],10)
        self.assertEqual(b['status'],'stopped')

    async def test_api_only(self):
        e,args=await self.start(vite=False)
        self.assertEqual(await self.finish(e),'published',e['message'])
        self.assertIn(b'Private API',self.m.asset(e,'')[0])
        self.assertEqual(set(e['assets']),{'index.html'})
        e['task'].cancel()
        with self.assertRaises(asyncio.CancelledError):await e['task']
        self.assertFalse(e['runtime'].alive())
        self.assertFalse(e['work'].exists())
    async def test_staging_lease(self):
        stale,lease=md._staging(self.store.root)
        (stale/'unpublished').write_bytes(b'test')
        unmarked=self.store.root/'cove-managed-12345678'
        unmarked.mkdir(mode=0o700)
        try:
            active,active_fd=md._staging(self.store.root)
            self.assertTrue(stale.exists())
            os.close(lease)
            try:
                next_work,fd=md._staging(self.store.root)
                os.close(fd)
                self.assertFalse(stale.exists())
                self.assertTrue(active.exists() and unmarked.exists())
                (next_work/'.cove-managed-v1').unlink()
                next_work.rmdir()
            finally:
                os.close(active_fd)
                (active/'.cove-managed-v1').unlink()
                active.rmdir()
        finally:unmarked.rmdir()
