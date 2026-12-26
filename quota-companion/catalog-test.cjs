const {approvedCatalog,approvedGoogleRows,fetchApprovedCatalog}=require('./core.js');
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
 let calls=0;
 const fake=async(url,opts)=>{calls++;assert.equal(url,'http://127.0.0.1:4274/api/v1/cove/routing');assert.equal(opts.credentials,'same-origin');assert.equal(opts.redirect,'error');assert.deepEqual(opts.headers,{Accept:'application/json'});return {ok:true,json:async()=>routing};};
 assert.equal(await fetchApprovedCatalog('https://example.com',fake),null);assert.equal(calls,0);
 assert.equal((await fetchApprovedCatalog('http://127.0.0.1:4274',fake)).google.size,2);
 assert.equal(await fetchApprovedCatalog('http://127.0.0.1:4274',async()=>({ok:false})),null);
 console.log('PASS: exact approved model filtering, guarded relays, provider scope, and fail-closed same-origin catalog fetch');
})().catch(e=>{console.error(e);process.exitCode=1});