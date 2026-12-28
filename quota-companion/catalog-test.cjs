const {approvedCatalog,approvedGoogleRows,fetchApprovedCatalog,permitted,isCoveOrigin,ORIGINS}=require('./core.js');
const manifest=require('./manifest.json');
const assert=require('node:assert/strict');
const make=(provider,model,free=true,ready=true)=>({provider,model,free,ready});
const routing={freeOnly:true,models:[make('google','gemini-4-hydrogen'),make('google','gemini-3.5-flash-lite'),make('google','gemini-helium',true,false),make('google','gemini-3.8-flash',false),make('cloudflare','@cf/openai/gpt-oss-120b'),make('llamacpp','qwen3-4b')]};
const names=['Gemini 4 Hydrogen','Gemini 3.5 Flash Lite','Gemini Helium','Gemini 3.8 Flash','Gemini 3.5 Flash Lite TTS','Gemini 3.5 Flash Lite Preview'];
const rows=names.map(name=>({name,RPM:{label:'1 / 5'}}));
assert.deepEqual(approvedGoogleRows(rows,approvedCatalog(routing)).map(x=>x.name),names.slice(0,2));
assert.deepEqual([...approvedCatalog(routing).providers],['google','cloudflare']);
assert.equal(approvedCatalog({...routing,freeOnly:false}),null);
assert.deepEqual(approvedGoogleRows(rows,null),[]);
assert.deepEqual(approvedGoogleRows(rows,approvedCatalog({freeOnly:true,models:[make('google','anthropic/relay/gemini-helium')]})).map(x=>x.name),['Gemini Helium']);
(async()=>{
 let calls=0,expected='http://127.0.0.1:4274';
 const fake=async(url,opts)=>{calls++;assert.equal(url,expected+'/api/v1/cove/routing');assert.equal(opts.credentials,'same-origin');assert.equal(opts.redirect,'error');assert.deepEqual(opts.headers,{Accept:'application/json'});return {ok:true,json:async()=>routing};};
 assert.equal(await fetchApprovedCatalog('https://example.com',fake),null);assert.equal(calls,0);
 assert.equal((await fetchApprovedCatalog('http://127.0.0.1:4274',fake)).google.size,2);
 assert.equal(await fetchApprovedCatalog('http://127.0.0.1:4274',async()=>({ok:false})),null);
 const trusted=['http://127.0.0.1:4174','http://127.0.0.1:4274','https://192.168.100.92:8445'];
 assert.deepEqual([...ORIGINS],trusted);
 for(const origin of trusted){expected=origin;assert.equal(isCoveOrigin(origin),true);assert.equal((await fetchApprovedCatalog(origin,fake)).google.size,2);assert.equal(permitted({url:origin+'/cove/quotas',frameId:0}),true);assert.equal(permitted({url:origin+'/cove/routing',frameId:0}),true);assert.equal(permitted({url:origin+'/cove/quotas',frameId:1}),false);assert.equal(permitted({url:origin+'/api/v1/cove/routing',frameId:0}),false);}
 // A browser-supplied current tab can update only the path, never the origin.
 for(const origin of trusted){
  const page={url:origin+'/',origin,frameId:0,tab:{url:origin+'/cove/quotas?view=all'}};
  assert.equal(permitted(page),true);
  assert.equal(permitted({...page,url:origin+'/cove/quotas',tab:{url:origin+'/other'}}),false);
  assert.equal(permitted({...page,origin:'null'}),false);
  assert.equal(permitted({...page,frameId:1}),false);
  assert.equal(permitted({...page,url:'https://192.168.100.92:8443/'}),false);
  for(const url of [undefined,'about:blank',origin+'/cove/quotas-other',origin+'/cove/quotas/',...trusted.filter(o=>o!==origin).map(o=>o+'/cove/quotas')])
   assert.equal(permitted({...page,tab:{url}}),false);
 }
 const refused=['http://192.168.100.92:8445','https://192.168.100.92:8443','https://192.168.100.92:8444','https://192.168.100.92','https://192.168.100.205:8445','https://192.168.100.92.evil.test:8445','http://127.0.0.1:4275','https://127.0.0.1:4274','http://localhost:4274','https://example.com'];
 const before=calls;for(const origin of refused){assert.equal(isCoveOrigin(origin),false);assert.equal(await fetchApprovedCatalog(origin,fake),null);assert.equal(permitted({url:origin+'/cove/quotas',frameId:0}),false);}assert.equal(calls,before);
 assert.equal(await fetchApprovedCatalog(trusted[2],async()=>{throw Error('bad TLS or network');}),null);
 assert.deepEqual(manifest.content_scripts[0].matches,['http://127.0.0.1/*','https://192.168.100.92/*']);assert.deepEqual(manifest.optional_host_permissions,['https://aistudio.google.com/*','https://dash.cloudflare.com/*']);assert.equal(manifest.host_permissions,undefined);assert.equal(manifest.version,'1.1.6');assert.deepEqual(manifest.optional_permissions,['nativeMessaging']);assert(!manifest.permissions.includes('nativeMessaging'));
 console.log('PASS: exact approved model filtering, guarded relays, provider scope, and fail-closed same-origin catalog fetch');
})().catch(e=>{console.error(e);process.exitCode=1});
