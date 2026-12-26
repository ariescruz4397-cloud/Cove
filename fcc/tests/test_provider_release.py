"""Private transport tests. Only synthetic credentials in a temporary FCC configuration."""
import os, tempfile, unittest, json, secrets, asyncio
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace as NS
from fastapi import FastAPI
import httpx
from free_claude_code.api.cove_routes import admin_router, get_services
from free_claude_code.cove.service import CoveService
from free_claude_code.cove import policy, quotas
from free_claude_code.config.provider_catalog import PROVIDER_CATALOG

class Connections(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        token=secrets.token_urlsafe(32)
        self.tmp=Path(tmp.name)
        env=patch.dict(os.environ, FCC_CONFIG_DIR=tmp.name, COVE_ADMIN_TOKEN=token, MODEL="gemini/gemini-3.5-flash-lite")
        env.start()
        self.addCleanup(env.stop)
        self.c=CoveService(store_root=self.tmp/'state',live_allowed=True)
        self.st=self.c.store
        self.secret=secrets.token_urlsafe(35)
        self.load()
        self.req=NS(current_settings=lambda:self.settings,cached_model_ids=lambda:{})
        self.services=NS(requests=self.req)
        self.app=app=FastAPI()
        app.state.cove_service=self.c
        app.include_router(admin_router)
        app.dependency_overrides[get_services]=lambda:self.services
        self.client=httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://127.0.0.1/cove/admin/',headers={'Authorization':'Bearer '+token})
        self.addAsyncCleanup(self.client.aclose)
        for name in ('verified_openrouter_models','verified_kilo_models','verified_routeway_models','verified_clod_models'):
            m=patch.object(policy,name,return_value={})
            m.start()
            self.addCleanup(m.stop)
    def load(self):
        if hasattr(self,'app'):
            self.app.state.cove_service=self.c=CoveService(store_root=self.tmp/'state',live_allowed=True)
            self.st=self.c.store
        self.settings=self.c._read_cfg_snapshot().settings
    async def send(self,op,provider,status=200,**fields):
        r=await self.client.post('providers/'+op,json=dict(provider=provider,**fields))
        self.assertFalse(self.secret in r.text)
        self.assertEqual(r.status_code,status,r.text[:150])
        return r.json()
    async def connect(self,name):
        return await self.send('connect',name,key=self.secret,freeConfirmed=True,noPaidFallbackConfirmed=True)
    async def test_auth(self):
        for op in ['delete','connect','disconnect','reconnect']:
            r=await self.client.post('providers/'+op,json={'provider':'groq'},headers={'Authorization':''})
            self.assertIn(r.status_code,(401,403))
    async def test_cycle(self):
        for name in ('groq','sambanova','routeway','kilo','open_router','cloudflare'):
            with self.subTest(provider=name):
                await self.send('connect',name,key=self.secret,freeConfirmed=True,noPaidFallbackConfirmed=True,**({'account':'f'*32} if name=='cloudflare' else {}))
                self.load()
                self.assertTrue(self.settings.providers[name].api_keys)
                ref=name+'/sample'
                self.st.add_profile(ref)
                await self.send('disconnect',name)
                self.assertIn(ref,self.st.profiles())
                self.assertTrue(self.c._read_cfg_snapshot().settings.providers[name].api_keys)
                await self.send('reconnect',name)
                await self.send('delete',name,400)
                await self.send('delete',name,confirmDelete=True)
                self.load()
                self.assertFalse(self.settings.providers[name].api_keys)
                self.assertNotIn(ref,self.st.profiles())
                self.assertTrue(self.st.provider_state(name).get('requires_reapproval'))


    async def test_combo_cleanup_and_reconnect(self):
        from free_claude_code.cove.router import CoveModelRouter
        from free_claude_code.application.errors import InvalidRequestError
        await self.send('connect','cloudflare',key=self.secret,freeConfirmed=True,account='a'*32)
        self.load()
        await self.connect('groq')
        self.load()
        ref='groq/openai/gpt-oss-20b'
        self.st.add_profile(ref)
        other='cloudflare/@cf/openai/gpt-oss-120b'
        self.st.add_profile(other)
        self.st.record_test_result(other,'chat',dict(source='live',passed=True,status='passed',model=other,
            requested_model='cove:model:'+other,tested_at='2030-01-01T00:00:00+00:00'))
        router=CoveModelRouter(self.settings,self.c)
        def primary():
            return router.resolve('cove:combo:mixed').primary.provider_model_ref
        self.st.save_combo(dict(id='mixed',targets=[ref,dict(model=other)],enabled=True))
        self.st.save_combo(dict(id='solo',targets=[ref],enabled=True))
        self.st.record_test_result(ref,'chat',dict(source='live',passed=True,status='passed',model=ref,
            requested_model='cove:model:'+ref,tested_at='2030-01-01T00:00:00+00:00'))
        self.assertTrue(self.c.eligibility_for(ref,self.settings).ready)
        self.assertEqual(primary(),ref)
        self.st.set_selected('chat','cove:model:'+ref)
        self.st.set_selected('code','combo:solo')
        await self.send('disconnect','groq')
        self.assertEqual(primary(),other)
        with self.assertRaises(InvalidRequestError):
            router.resolve('cove:model:'+ref)
        self.assertEqual(self.c.eligibility_for(ref,self.settings).state,'disconnected')
        self.assertEqual(self.st.get_combo('solo')['targets'],[ref])
        await self.send('reconnect','groq')
        self.assertTrue(self.c.eligibility_for(ref,self.settings).ready)
        self.assertEqual(primary(),ref)
        cards=await self.client.get('providers')
        self.assertFalse(self.secret in cards.text)
        card=next(p for p in cards.json()['connections'] if p['provider']=='groq')
        self.assertEqual(card['deleteImpact'],dict(profiles=1,combos=2,disabledCombos=1))
        await self.send('delete','groq',confirmDelete=True)
        self.assertEqual(primary(),other)
        self.assertFalse(self.st.get_combo('solo')['enabled'])
        self.assertIsNone(self.st.selected('chat'))
        self.assertIsNone(self.st.selected('code'))
        self.assertEqual(self.st.get_combo('mixed')['targets'],[dict(model=other)])
        self.assertIn(other,self.st.profiles())
        self.assertFalse(self.st.test_results(ref))
        self.load()
        await self.send('reconnect','groq',409)
        await self.connect('groq')
        self.load()
        self.assertEqual(self.c.eligibility_for(ref,self.settings).state,'test_required')

    async def test_in_flight(self):
        await self.connect('groq')
        self.load()
        self.c._running_targets.add('synthetic')
        await self.send('delete','groq',409,confirmDelete=True)
        self.c._running_targets.clear()
        self.c.active_requests+=1
        await self.send('disconnect','groq',409)
        self.c.active_requests-=1
        event=asyncio.Event()
        done=asyncio.Event()
        original=self.c._apply_local_config
        async def delayed(*args,**kwargs):
            event.set()
            await done.wait()
            return await original(*args,**kwargs)
        with patch.object(self.c,'_apply_local_config',side_effect=delayed):
            t=asyncio.create_task(self.send('delete','groq',confirmDelete=True))
            try:
                await asyncio.wait_for(event.wait(),4)
                await self.send('disconnect','groq',409)
                self.assertEqual((await self.client.post('quotas/refresh')).status_code,409)
            finally:
                done.set()
                await t

    async def test_credential_replacement(self):
        await self.connect('groq')
        self.load()
        ref='groq/openai/gpt-oss-120b'
        self.st.add_profile(ref)
        self.secret=secrets.token_urlsafe(33)
        out=await self.connect('groq')
        self.assertTrue(out['restartRequired'])
        self.assertFalse(self.c.eligibility_for(ref,self.settings).ready)
        self.assertNotIn(ref,self.st.profiles())
        await self.send('reconnect','groq',409)
        self.load()
        self.assertEqual(self.c.eligibility_for(ref,self.settings).state,'test_required')

    async def test_protected(self):
        await self.send('delete','google',409,confirmDelete=True)
        await self.send('delete','custom_'+'1'*32,403,confirmDelete=True)
        await self.send('disconnect','custom_'+'1'*32,403)
        with patch.dict(os.environ, GROQ_API_KEY=self.secret):
            self.load()
            await self.send('delete','groq',409,confirmDelete=True)
        for name in ('groq','sambanova','kilo','routeway'):
            await self.send('connect',name,400,key=self.secret,freeConfirmed=True)
            await self.send('connect',name,400,key=self.secret,freeConfirmed='false',noPaidFallbackConfirmed=True)

    async def test_guarded(self):
        from free_claude_code.cove.guarded_accounts import GUARDS
        model=sorted(GUARDS['google'].models)[0]
        with patch('free_claude_code.cove.service.verify_guarded_account',return_value=[model]):
            r=await self.send('connect','google',guardedAccount=True,accountLabel='Lab',key=self.secret,
                              freeConfirmed=True,verifyConnection=True)
        self.load()
        pid=r['connection']
        self.assertTrue(pid.startswith('custom_'))
        await self.send('disconnect',pid)
        self.assertTrue(self.st.provider_state(pid)['disconnected'])
        await self.send('reconnect',pid)
        self.assertFalse(self.st.provider_state(pid)['disconnected'])
        await self.send('delete',pid,confirmDelete=True)
        self.load()
        self.assertIsNone(self.settings.custom_provider(pid))

    async def test_counter_refresh(self):
        from datetime import datetime, timedelta, UTC
        await self.connect('open_router')
        self.load()
        meter=self.c.quotas
        def row():
            return next(r for r in meter.build(self.settings,None,self.st) if r['provider']=='open_router')
        data=dict(is_free_tier=True,limit=0,usage=0,free_model_daily_requests=dict(used=8,limit=64,remaining=56))
        async def sample(status=200):
            async def get(url,headers):
                self.assertEqual(url,'https://openrouter.ai/api/v1/key')
                return httpx.Response(status,json={'data':data})
            return await meter.refresh_openrouter_key(self.settings, live_allowed=True,client_factory=lambda:NS(get=get))
        await sample()
        q=row()
        self.assertEqual((q['unit'],q['remaining'],q['limit'],q['used']),('requests/day',56,64,8))
        self.assertIsNone(q['resetAt'])
        self.assertEqual(q['counters']['credit_limit'],0)
        meter._openrouter_key_info['fetched_at']=(datetime.now(UTC)-timedelta(minutes=15)).isoformat()
        self.assertTrue(row()['stale'])
        data['free_model_daily_requests']=dict(used=64,limit=64,remaining=0)
        await sample()
        self.assertFalse(row()['stale'])
        self.assertEqual(row()['remaining'],0)
        data['free_model_daily_requests']=dict(used=0,limit=64,remaining=64)
        await sample()
        self.assertEqual(row()['remaining'],64)
        await sample(503)
        self.assertIsNone(row().get('remaining'))
        del data['free_model_daily_requests']
        await sample()
        self.assertEqual(row()['availability'],'unknown')
        await self.send('disconnect','open_router')
        self.assertIsNone(meter._openrouter_key_info)
        self.assertEqual(row()['kind'],'disconnected')

    async def test_counter_edge_cases(self):
        good=dict(used=1,limit=33,remaining=32)
        data=dict(is_free_tier=True,limit=0,free_model_daily_requests=good)
        for patch_ in [dict(is_free_tier=False),dict(limit=10),dict(limit=False),dict(limit=None),dict(is_free_tier='yes')]:
            self.assertIsNone(quotas.openrouter_daily_counter({**data,**patch_}))
        for q in [None,[],{},dict(good,used=False),dict(good,used='1'),dict(good,remaining=33),
                  dict(good,remaining=-1),dict(good,used=-1),dict(good,limit=0)]:
            self.assertIsNone(quotas.openrouter_daily_counter(dict(data,free_model_daily_requests=q)))
        h=quotas.parse_rate_headers('groq',{'x-ratelimit-limit-requests':'23','x-ratelimit-remaining-requests':'18'})
        self.assertIsNone(h['rpm'])
        self.assertEqual(h['rpd']['remaining'],18)

    async def test_catalogs(self):
        from free_claude_code.cove.free_provider_directory import parse_kilo_models, parse_routeway_models
        kilo=dict(id='demo/test',isFree=True,pricing=dict(prompt='0',completion=0),
                  architecture=dict(input_modalities=['text'],output_modalities=['text']),supported_parameters=['tools'])
        z={'price_per_million_t':0,'unit':'USD'}
        route=dict(id='demo:free',available=True,sub=False,endpoints=['/v1/chat/completions'],
                   pricing=dict(input=z,output=z),supported_parameters=['tools'])
        for parse,row in [(parse_kilo_models,kilo),(parse_routeway_models,route)]:
            self.assertEqual(parse(dict(data=[row])),{row['id']:True})
            for change in [dict(pricing={}),dict(pricing=dict(row['pricing'],extra='.01')),dict(autoRouting=True),
                           dict(pricing=dict(row['pricing'],extra=False)),dict(pricing=None),dict(id='auto:free'),
                           dict(id='demo/auto'),dict(id='bad id')]:
                self.assertEqual(parse(dict(data=[dict(row,**change)])),{})
            self.assertEqual(parse(dict(data=[row,dict(row,pricing={}),row])),{})
            with self.assertRaises(ValueError):parse(dict(data=None))
        for change in [dict(available=False),dict(sub=True),dict(sub='false'),dict(endpoints=['/v1/other']),
                       dict(id='demo'),dict(pricing=dict(input=dict(z,price_per_million_t=2),output=z))]:
            self.assertEqual(parse_routeway_models(dict(data=[dict(route,**change)])),{})
        self.assertEqual(parse_kilo_models(dict(data=[dict(kilo,isFree=False)])),{})

    async def test_web_to_fcc(self):
        import sys
        from fastapi import HTTPException
        sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'open-webui/backend'))
        self.addCleanup(sys.path.pop,0)
        def deny():
            raise HTTPException(403, "Admin only")
        with patch.dict(sys.modules,{'open_webui.env':NS(DATA_DIR=self.tmp),
                'open_webui.utils.auth':NS(get_admin_user=deny,get_verified_user=lambda:NS(id='viewer',role='user'))}):
            from open_webui.routers.cove import (router,get_cove_adapter,CoveOrchestrator,
                CoveWorkspaceStore,FccPrivateAdapter)
            web=FastAPI()
            web.include_router(router,prefix='/api/v1/cove')
            adapter=FccPrivateAdapter(base_url='http://127.0.0.1:4275',
                transport=httpx.ASGITransport(app=self.app),proxy_token='test',
                admin_token=os.environ['COVE_ADMIN_TOKEN'])
            web.dependency_overrides[get_cove_adapter]=lambda:adapter
            store=CoveWorkspaceStore(self.tmp/'work')
            web.state.cove_orchestrator=orch=CoveOrchestrator(store,adapter,cli_runner=NS())
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web),
                    base_url='http://127.0.0.1/api/v1/cove/') as ui:
                async def post(kind,code=200,**extra):
                    r=await ui.post('providers/'+kind,json=dict(provider='groq',**extra))
                    self.assertNotIn(self.secret,r.text)
                    self.assertEqual(r.status_code,code,r.text[:130])
                for op in ('connect','disconnect','reconnect','delete'):
                    await post(op,403)
                web.dependency_overrides[deny]=lambda:NS(id='admin',role='admin')
                await post('connect',key=self.secret,freeConfirmed=True,noPaidFallbackConfirmed=True)
                self.load()
                orch._tasks={'test':asyncio.get_running_loop().create_future()}
                await post('disconnect',409)
                orch._tasks.pop('test').cancel()
                await post('disconnect')
                await post('reconnect')
                await post('delete',400)
                await post('delete',confirmDelete=True)
                self.load()
                self.assertFalse(self.settings.providers['groq'].api_keys)
                self.assertFalse(self.secret in (await ui.get('providers')).text)

    async def test_failed_delete_retains_reconnect(self):
        from fastapi import HTTPException
        await self.connect('groq')
        self.load()
        ref='groq/openai/gpt-oss-20b'
        self.st.add_profile(ref)
        self.st.save_combo(dict(id='keep',targets=[ref],enabled=True))
        with patch.object(self.c,'_apply_local_config',side_effect=HTTPException(409,'Config changed')):
            await self.send('delete','groq',409,confirmDelete=True)
        self.load()
        self.assertTrue(self.st.provider_state('groq')['disconnected'])
        self.assertEqual(self.st.get_combo('keep')['targets'],[ref])
        self.assertIn(ref,self.st.profiles())
        self.assertTrue(self.settings.providers['groq'].api_keys)
        await self.send('reconnect','groq')
        self.assertFalse(self.st.provider_state('groq')['disconnected'])

    async def test_native_registry_and_admission(self):
        from free_claude_code.providers.runtime.factory import prepare_provider
        from free_claude_code.cove.free_provider_directory import PROVIDER_RESEARCH
        self.assertFalse({name.lower() for name,*_ in PROVIDER_RESEARCH} & set(policy.REMOTE_PROVIDERS))
        for provider, model in [('groq','openai/gpt-oss-120b'),('sambanova','gpt-oss-120b'),
                                ('kilo','lab/demo'),('routeway','demo:free')]:
            with self.subTest(provider=provider):
                self.assertTrue(callable(prepare_provider(provider,{})))
                await self.connect(provider)
                self.load()
                ref=provider+'/'+model
                with patch.object(policy,'verified_kilo_models',return_value={model:True}), \
                     patch.object(policy,'verified_routeway_models',return_value={model:True}):
                    self.assertEqual(self.c.eligibility_for(ref,self.settings).state,'test_required')
                    self.assertFalse(self.c.eligibility_for(provider+'/paid',self.settings).free)
                    ps=self.settings.providers[provider]
                    for change in [dict(base_url='https://example.invalid/v1'),dict(proxy='http://127.0.0.1:9999')]:
                        altered=NS(**{**vars(ps),**change})
                        class FixtureSettings:
                            providers={**self.settings.providers,provider:altered}
                            def __getattr__(fixture, name):
                                return getattr(self.settings,name)
                        self.assertFalse(self.c.eligibility_for(ref,FixtureSettings()).free)
                    self.st.set_provider_state(provider,dict(no_paid_fallback_confirmed=False))
                    self.assertFalse(self.c.eligibility_for(ref,self.settings).free)

    async def test_late_meter_response(self):
        await self.connect('open_router')
        self.load()
        meter=self.c.quotas
        async def get(url,headers):
            meter.clear_provider('open_router')
            return httpx.Response(200,json={'data':dict(is_free_tier=True,limit=0,
                free_model_daily_requests=dict(used=8,limit=64,remaining=56))})
        r=await meter.refresh_openrouter_key(self.settings, live_allowed=True,client_factory=lambda:NS(get=get))
        self.assertFalse(r['updated'])
        self.assertIsNone(meter._openrouter_key_info)

    async def test_selector_only_choices_are_not_api_providers(self):
        from free_claude_code.cove.free_provider_directory import PROVIDER_RESEARCH
        self.assertEqual(len(PROVIDER_RESEARCH),7)
        for name in ['auth:chatgpt', *('research:'+p[0] for p in PROVIDER_RESEARCH)]:
            r=await self.send('connect',name,400,key=self.secret,freeConfirmed=True,noPaidFallbackConfirmed=True)
            self.assertEqual(r['detail']['code'],'UNSUPPORTED_COVE_PROVIDER')
        self.assertEqual(self.st.profiles(),{})
        with patch.dict(os.environ,COVE_SUBSCRIPTION_ENABLED='false'):
            info=(await self.client.get('subscription')).json()
            self.assertFalse(info['enabled'] or info['connected'] or info['models'])
            for op in ('connect','cancel','disconnect'):
                self.assertEqual((await self.client.post('subscription/'+op,json={})).status_code,403)

    async def test_manual_subscription_cannot_enter_free_combo(self):
        from free_claude_code.cove.router import CoveModelRouter
        from free_claude_code.application.errors import InvalidRequestError
        from unittest.mock import PropertyMock
        ref='openai/manual-test'
        with patch.object(CoveService,'subscription_enabled',new_callable=PropertyMock,return_value=True), \
             patch('free_claude_code.cove.service.saved_connection_state',return_value='connected'), \
             patch.object(self.req,'cached_model_ids',return_value={'openai':['manual-test']}):
            model,=self.c.subscription_rows(self.services)
            self.assertTrue(model['subscription'] and model['ready'])
            self.assertFalse(model['free'])
            router=CoveModelRouter(self.settings,self.c)
            pinned=router.resolve(model['profile'])
            self.assertEqual(pinned.primary.provider_model_ref,ref)
            self.assertFalse(pinned.fallbacks)
            with self.assertRaises(InvalidRequestError):
                router.resolve('cove:model:'+ref)
            for target in (model['profile'],ref):
                result=await self.client.post('routing/combos',json={'name':'manual','targets':[target]})
                self.assertEqual(result.status_code,422)
                self.assertFalse(self.st.get_combo('manual'))

    async def test_batch2_owner_attestation_and_credential_binding(self):
        from free_claude_code.cove.free_provider_directory import BATCH_CREDENTIAL_KINDS
        from pydantic import SecretStr
        candidates = {
            "clod": "clod/qwen3p5-9b", "modelscope": "zai-org/GLM-5.1",
            "nvidia_nim": "nvidia/nemotron-3.5-lightning-30b-a3b",
            "cohere": "north-mini-code-1.0",
        }
        # Simulate a future verified account only for the binding lifecycle.
        # The unmodified production admission gate is tested separately below.
        with patch.dict(policy.UNVERIFIED_PLANS, {}, clear=True), \
                patch.object(policy, "verified_clod_models", return_value={"clod/qwen3p5-9b": True}):
            for provider, model in candidates.items():
                with self.subTest(provider=provider):
                    kind = BATCH_CREDENTIAL_KINDS[provider][0]
                    common = dict(key=self.secret, freeConfirmed=True, noPaidFallbackConfirmed=True)
                    await self.send("connect", provider, 400, **common)
                    await self.send("connect", provider, 400, freeCredentialKind="wrong-plan", **common)
                    await self.send("connect", provider, 200, freeCredentialKind=kind, **common)
                    self.load()
                    ref=f"{provider}/{model}"
                    flags=self.st.provider_state(provider)
                    self.assertTrue(policy.batch_credential_current(self.settings, provider, flags))
                    el=self.c.eligibility_for(ref,self.settings)
                    self.assertTrue(el.free)
                    self.assertFalse(el.ready)
                    self.assertFalse(self.c.eligibility_for(f"{provider}/paid-or-unknown",self.settings).free)
                    self.assertFalse(self.c.eligibility_for(ref+":auto",self.settings).free)
                    ps=self.settings.providers[provider]
                    changed=ps.model_copy(update={"api_keys": (SecretStr("synthetic-different-key"),)})
                    settings=self.settings.model_copy(update={"providers": {**self.settings.providers, provider: changed}})
                    self.assertFalse(policy.batch_credential_current(settings,provider,flags))
                    self.assertFalse(self.c.eligibility_for(ref,settings).free)
                    output=(await self.client.get("providers")).text
                    self.assertNotIn(flags["credential_binding"]["digest"], output)
                    self.assertNotIn(flags["credential_binding"]["salt"], output)
                    self.assertNotIn(self.secret,output)
                    multi=ps.model_copy(update={"api_keys":(*ps.api_keys,SecretStr("different"))})
                    many=self.settings.model_copy(update={"providers":{**self.settings.providers,provider:multi}})
                    self.assertFalse(policy.batch_credential_current(many,provider,flags))
                    await self.send("disconnect", provider)
                    self.assertFalse(self.c.eligibility_for(ref,self.settings).free)
                    with patch.object(self, "settings", settings):
                        await self.send("reconnect", provider,409)
                    await self.send("reconnect", provider)
                    self.assertTrue(self.c.eligibility_for(ref,self.settings).free)
                    await self.send("delete",provider,confirmDelete=True)
                    self.load()
                    self.assertFalse(self.c.eligibility_for(ref,self.settings).free)

    def test_clod_catalog_and_wire_guard(self):
        from free_claude_code.cove.free_provider_directory import parse_clod_models, CLOD_BASE
        from free_claude_code.providers.openai_chat.clod_guard import restrict_clod_chat
        from free_claude_code.application.errors import InvalidRequestError
        import copy
        row={"id":"clod/test","free":True,"deprecated":False,"types":[{"key":"text-text"}],
             "input_modalities":["text"],"capabilities":{"tools":True},
             "pricing":{"currency":"USD","prices":[
                 {"key":"input_per_1m_tokens","price":0.2,"unit":"tokens","per_quantity":1000000},
                 {"key":"output_per_1m_tokens","price":0.5,"unit":"tokens","per_quantity":1000000}]}}
        payload={"schema_version":1,"api_base_url":CLOD_BASE,"currency":"USD","models":[row]}
        self.assertEqual(parse_clod_models(payload),{"clod/test":True})
        for field,value in [('schema_version',True),('currency','EUR'),('api_base_url','https://example.invalid')]:
            with self.assertRaises(ValueError):
                parse_clod_models({**payload,field:value})
        for invalid in (True, float('inf'),float('nan'),-1,1e10,'0.5',None):
            changed=copy.deepcopy(payload)
            changed['models'][0]['pricing']['prices'][0]['price']=invalid
            self.assertEqual(parse_clod_models(changed),{})
        from free_claude_code.cove import free_provider_directory as directory
        with patch.multiple(directory,_clod_cache={},_clod_next=float('-inf')), \
                patch.object(directory,'build_opener') as opener, \
                patch.object(directory,'time') as clock:
            clock.monotonic.return_value=100
            reply=opener.return_value.open.return_value.__enter__.return_value
            reply.geturl.return_value=directory.CLOD_CATALOG
            reply.status=200
            reply.read.return_value=json.dumps(payload).encode()
            first=directory.verified_clod_models()
            self.assertEqual(first,{'clod/test':True})
            first.clear()
            clock.monotonic.return_value=159
            self.assertEqual(directory.verified_clod_models(),{'clod/test':True})
            self.assertEqual(opener.return_value.open.call_count,1)
            clock.monotonic.return_value=161
            reply.status=503
            self.assertEqual(directory.verified_clod_models(),{})
            reply.status=200
            clock.monotonic.return_value=170
            self.assertEqual(directory.verified_clod_models(),{})
            self.assertEqual(opener.return_value.open.call_count,2)
            clock.monotonic.return_value=185
            reply.read.return_value=b'x'*(directory.MAX_BYTES+1)
            self.assertEqual(directory.verified_clod_models(),{})
        for delta in ({"free":False},{"deprecated":True},{"id":"clod/test:auto"},{"types":[{"key":"text-image"}]},{"pricing":{}},{"input_modalities":[]}):
            changed=copy.deepcopy(payload); changed["models"][0].update(delta)
            self.assertEqual(parse_clod_models(changed),{})
        duplicate=copy.deepcopy(payload);duplicate["models"].append(row)
        self.assertEqual(parse_clod_models(duplicate),{})
        payload={"model":"clod/test","messages":[{"role":"user","content":"test"}],"max_tokens":10000}
        self.assertEqual(restrict_clod_chat(payload)["max_tokens"],2000)
        self.assertEqual(restrict_clod_chat({"model":"clod/test","messages":[{"role":"user","content":"test"}]})["max_tokens"],2000)
        for delta in ({"extra_body":{"paid":True}},{"n":2},{"tools":[{"type":"web_search"}]},
                      {"messages":[{"role":"user","content":"a"*8000}]},
                      {"messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"https://example.invalid"}}]}]}):
            with self.assertRaises(InvalidRequestError):
                restrict_clod_chat({**payload,**delta})

    async def test_batch_pending_denies_owner_assertions_and_saved_routes(self):
        from free_claude_code.cove.free_provider_directory import BATCH_CREDENTIAL_KINDS, ADDITIONAL_FIXED_MODELS
        from free_claude_code.cove.router import CoveModelRouter
        from free_claude_code.application.errors import InvalidRequestError
        self.assertEqual(set(policy.UNVERIFIED_PLANS),set(BATCH_CREDENTIAL_KINDS))
        for provider,(kind,_) in BATCH_CREDENTIAL_KINDS.items():
            with self.subTest(provider=provider):
                from free_claude_code.providers.runtime.factory import prepare_provider
                self.assertTrue(callable(prepare_provider(provider,{})))
                fields=dict(key=self.secret,freeConfirmed=True,noPaidFallbackConfirmed=True,freeCredentialKind=kind)
                await self.send("connect",provider,403,**fields,verified=True)
                self.assertFalse(self.c._read_cfg_snapshot().settings.providers[provider].api_keys)
                # Simulate a retained credential and exact old approval after a policy change.
                with patch.dict(policy.UNVERIFIED_PLANS,{},clear=True):
                    await self.send("connect",provider,**fields)
                self.load()
                model='clod/test' if provider=='clod' else sorted(ADDITIONAL_FIXED_MODELS[provider])[0]
                ref=provider+'/'+model
                self.st.add_profile(ref)
                self.st.record_test_result(ref,'chat',dict(source='live',passed=True,status='passed',model=ref,
                    requested_model='cove:model:'+ref,tested_at='2030-01-01T00:00:00+00:00'))
                with patch.object(policy,'verified_clod_models',side_effect=AssertionError("metadata not needed")):
                    el=self.c.eligibility_for(ref,self.settings)
                    self.assertFalse(el.ready or el.free)
                    self.assertFalse(any(el.capabilities.values()))
                    probe=policy.TEST_PROBE_REF.set(ref)
                    try:
                        self.assertFalse(self.c.eligibility_for(ref,self.settings).ready)
                    finally:
                        policy.TEST_PROBE_REF.reset(probe)
                    q=await self.client.get('quotas')
                    self.assertNotIn(self.secret,q.text)
                    item=next(r for r in q.json()['quotas'] if r['provider']==provider)
                    self.assertEqual(item['availability'],'dashboard-only')
                    self.assertTrue(item['dashboardUrl'].startswith('https://'))
                    for attr in ('used','remaining','limit','resetAt'):
                        self.assertIsNone(item.get(attr))
                    with self.assertRaises(InvalidRequestError):
                        CoveModelRouter(self.settings,self.c).resolve('cove:model:'+ref)
                    r=await self.client.post('routing/combos',json={'name':'unsafe','targets':[ref]})
                    self.assertEqual(r.status_code,422)
                    payload=await self.client.get('providers')
                    self.assertNotIn(self.secret,payload.text)
                    card=next(x for x in payload.json()['connections'] if x['provider']==provider)
                    self.assertFalse(card['freeConfirmed'] or card['ready'] or card['canReconnect'])
                    self.assertTrue(card['verificationReason'])
                    await self.send('disconnect',provider)
                    await self.send('reconnect',provider,403)
                    await self.send('delete',provider,confirmDelete=True)
                    self.load()
                    self.assertNotIn(ref,self.st.profiles())

    def test_batch_unscoped_headers_are_not_a_balance(self):
        for provider in policy.UNVERIFIED_PLANS:
            q=quotas.parse_rate_headers(provider,{'x-ratelimit-limit-requests':'99',
                'x-ratelimit-remaining-requests':'9','x-ratelimit-limit-tokens':'42'})
            self.assertIsNone(q['rpm'])
            self.assertIsNone(q['tpm'])
            self.assertIsNone(q['rpd'])

    def test_clod_final_size_and_nested_options(self):
        from free_claude_code.providers.openai_chat.clod_guard import restrict_clod_chat
        from free_claude_code.application.errors import InvalidRequestError
        base=dict(model='clod/test',messages=[dict(role='user',content='')])
        clean=restrict_clod_chat(base)
        overhead=len(json.dumps(dict(clean,stream=True)).encode())
        for length in (7000-overhead,7001-overhead):
            body=dict(base,messages=[dict(role='user',content='x'*length)])
            if length+overhead==7000:
                self.assertEqual(restrict_clod_chat(body)['max_tokens'],2000)
            else:
                with self.assertRaises(InvalidRequestError):
                    restrict_clod_chat(body)
        for extra in [dict(model='clod/test:auto'),dict(n=True),dict(n=1.0),
                dict(messages=[dict(role='user',content='🧪'*1800)]),
                dict(messages=[dict(role='user',content='a',audio={})]),
                dict(messages=[dict(role='user',content=[dict(type='text',text='ok',image_url='invalid')])]),
                dict(tool_choice=dict(type='web_search')),dict(stream_options=dict(paid=True)),
                dict(extra_headers={'x-test':'fixture'}),dict(max_tokens=False),
                dict(tools=[dict(type='function',function={},web_search=True)])]:
            with self.assertRaises(InvalidRequestError):
                restrict_clod_chat({**base,**extra})
