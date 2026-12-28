// Browser controls and extension code are real. Chrome APIs and permission grant are isolated doubles.
// Only the test-only host built with QA (fixed scratch output) is executed. No registration.
const {chromium}=require(process.env.PLAYWRIGHT_PATH||'playwright-core');
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const out=path.resolve(process.argv[2]),src=path.resolve(__dirname,'../../quota-companion');
const stage=fs.mkdtempSync(path.join(out,'native-')),exe=path.join(stage,'QuotaBridgeFixture.exe');
const json=path.join(stage,'isolated','QuotaBridge','snapshot.json');
const id='a'.repeat(32),caller='chrome-extension://'+id+'/';
fs.copyFileSync(path.join(out,'QuotaBridgeFixture.exe'),exe);
const config={name:'com.cove.quota_bridge',type:'stdio',path:exe,allowed_origins:[caller]};
const manifest=path.join(stage,'QuotaBridgeHost.json');
function register(obj=config){fs.writeFileSync(manifest,JSON.stringify(obj))}
const wire=data=>{const b=Buffer.from(data);const n=Buffer.alloc(4);n.writeUInt32LE(b.length);return Buffer.concat([n,b])};
function host(bytes,origin=caller){
 return new Promise((resolve,reject)=>{
  const child=spawn(exe,[origin,'--parent-window=0'],{windowsHide:true,timeout:8000});
  const chunks=[];child.on('error',reject);child.stdout.on('data',c=>chunks.push(c));
  child.stdin.on('error',()=>{});child.stdin.end(bytes);
  child.on('close',code=>{try{
    assert.equal(code,0);const res=Buffer.concat(chunks);assert.equal(res.readUInt32LE(),res.length-4);
    const value=JSON.parse(res.subarray(4));assert.deepEqual(Object.keys(value),['ok']);resolve(value);
  }catch(e){reject(e)}});
 });
}
async function run(){
 const now=Date.now()-5000;
 const valid={version:1,sentAt:now,origin:'https://192.168.100.92:8445',channel:'b'.repeat(32),enabled:true,accounts:[]};
 const message=(data={})=>wire(JSON.stringify({...valid,...data}));
 assert.equal((await host(message())).ok,false);register({...config,allowed_origins:[caller,'*']});
 assert.equal((await host(message())).ok,false);register();
 for(const bad of [caller.replace(id,'c'.repeat(32)),caller+'x','https://fixture.invalid/'])assert.equal((await host(message(),bad)).ok,false);
 for(const b of [Buffer.from([0]),Buffer.alloc(4),Buffer.from([1,0,4,0]),Buffer.from([255,255,255,255]),
   wire([0xff]),wire('{'),message().subarray(0,-1),message({sentAt:Date.now()+3600000}),
   message({origin:'https://192.168.100.92:8444'}),message({raw:'forbidden'}),wire('{"enabled":false,'+JSON.stringify(valid).slice(1))])
    assert.equal((await host(b)).ok,false);
 assert(!fs.existsSync(json));
 console.log('PASS exact registration/ID, absent/wrong caller, malformed UTF-8/JSON, truncation, oversized framing, future and extra fields');
 const browser=await chromium.launch({channel:process.env.COVE_BROWSER||'chromium',chromiumSandbox:true});
 let live=false,last,blocked=0;
 try{
  const p=await browser.newPage({serviceWorkers:'block'});p.setDefaultTimeout(5500);
  const url='https://fixture.invalid/';
  await p.route('**/*',r=>{
    const u=new URL(r.request().url()),f=u.pathname.slice(1);
    if(u.origin!=='https://fixture.invalid'|| !['options.html','options.js','core.js','options.css'].includes(f)){
      blocked++;return r.abort();
    }
    return r.fulfill({path:path.join(src,f)});
  });
  await p.exposeFunction('deliverFixture',async payload=>{
    if(!live)throw Error('No fixture registration');
    last=payload;
    assert(!/secret|example@|external|projectName|privateUrl/.test(JSON.stringify(payload)));
    return host(wire(JSON.stringify(payload)));
  });
  const source=f=>fs.readFileSync(path.join(src,f),'utf8');
  // Separate script scope matches importScripts. No real extension API is bound.
  await p.addInitScript(({projection,worker,core,id,now})=>{
    const base='chrome-extension://'+id+'/', store='coveQuotaCompanionV1';
    const pair={used:1,limit:15,approx:false};
    const db={[store]:{accounts:[
     {id:'secret1',label:'example@secret',provider:'google',url:'privateUrl',projectName:'secret',error:'secret',
      snapshot:{at:now,data:['Gemini 3.5 Flash Lite','Gemini Hidden','Gemini Premium'].map(name=>({name,RPM:pair}))}},
     {id:'secret2',label:'secret',provider:'cloudflare',auto:true,snapshot:{at:now,data:{used:4580,limit:10000,approx:true}}},
     {id:'secret3',label:'secret',provider:'cloudflare',paused:true,snapshot:{at:now-90000000,data:{used:251,limit:10000}}}
    ]}};
    let receive,removed,granted=false;
    const obj={getURL:x=>base+x,id,onMessage:{addListener:fn=>receive=fn},
       onInstalled:{addListener(){}},onStartup:{addListener(){}},
       sendNativeMessage:(name,body)=>{if(name!=='com.cove.quota_bridge')throw Error();return window.deliverFixture(body)},
       sendMessage:m=>send(m,'options.html')};
    function send(m,page,frameId=0){return new Promise(resolve=>receive(m,{id,url:base+page,frameId},resolve))}
    const api={runtime:obj,storage:{local:{get:async k=>({[k]:structuredClone(db[k])}),set:async o=>Object.assign(db,structuredClone(o))}},
      permissions:{onRemoved:{addListener:fn=>removed=fn},request:async()=>{if(!navigator.userActivation.isActive)throw Error();return granted=window.allow===true},contains:async()=>granted},
      alarms:{create:async()=>{},clear:async()=>{},onAlarm:{addListener(){}}}};
    Object.defineProperty(window,'chrome',{value:api,configurable:true});
    const retained=JSON.stringify(db[store]);
    window.qa={send,unchanged:()=>retained===JSON.stringify(db[store]),revoke:()=>{granted=false;removed({permissions:['nativeMessaging']})}};
    Function('chrome','importScripts',core+'\n'+projection+'\n'+worker+'\nwindow.qa.saveLater=async()=>{const before=await load();window.qa.finish=()=>save(before)};')(api,()=>{});
  },{core:source('core.js'),projection:source('desktop-projection.js'),worker:source('worker.js'),id,now});
  await p.goto(url+'options.html');
  const button=p.locator('#desktopShare'),status=t=>p.locator('#desktopStatus').filter({hasText:t}).waitFor();
  await button.click();await status('declined');assert(!fs.existsSync(json));
  await p.evaluate(()=>{window.allow=true});await button.click();await status('unavailable');
  await button.filter({hasText:'Enable'}).waitFor();
  live=true;
  assert((await p.evaluate(()=>window.qa.send({op:'desktopShare',enabled:true},'options.html',1))).error);
  await button.click();await status('enabled');await button.filter({hasText:'Disable'}).waitFor();
  const disk=JSON.parse(fs.readFileSync(json));assert.equal(disk.accounts.length,3);
  assert.equal(disk.accounts[1].snapshot.data.used,4580);assert(!JSON.stringify(disk).includes('secret'));
  fs.copyFileSync(json,path.join(out,'fixture.json'));
  assert.equal((await host(message({sentAt:Date.now()}))).ok,false);
  const old=last;
  await p.evaluate(()=>window.qa.saveLater());
  await button.click();await status('disabled');
  await p.evaluate(()=>window.qa.finish());
  assert.equal((await p.evaluate(()=>window.qa.send({op:'settings'},'options.html'))).desktopShare,false);
  assert.deepEqual(JSON.parse(fs.readFileSync(json)).accounts,[]);
  assert.equal((await host(wire(JSON.stringify(old)))).ok,false);
  await button.click();await status('enabled');
  await p.evaluate(()=>window.qa.revoke());
  await p.waitForFunction(async()=>!(await window.qa.send({op:'settings'},'options.html')).desktopShare);
  assert(await p.evaluate(()=>window.qa.unchanged()));
  console.log('PASS synthetic Chromium settings to real framed QA host, gesture, declined permission, missing host, private labels, profile exclusion, revoke, late write and preserved mappings');
 }finally{await browser.close()}
 await new Promise(resolve=>setTimeout(resolve,50));
 const start=Date.now()-20;
 const results=await Promise.all(Array.from({length:6},(_,i)=>host(message({channel:last.channel,sentAt:start+i}))));
 assert(results.some(r=>r.ok));
 assert.equal(JSON.parse(fs.readFileSync(json)).writtenAt,start+5);
 assert(!fs.readdirSync(path.dirname(json)).some(n=>n.endsWith('.tmp')));
 console.log('PASS six concurrent native processes, newest complete file and no temporary file left');
}
run().catch(e=>{console.error(e);process.exitCode=1});
