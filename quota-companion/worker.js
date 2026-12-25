importScripts('core.js');
const C=CoveQuotaCore, STORE='coveQuotaCompanionV1', ALARM='cove-quota-auto-v1';
let busy=false;
async function load(){const r=await chrome.storage.local.get(STORE);const s=r[STORE];return {accounts:Array.isArray(s?.accounts)?s.accounts.slice(0,12):[]};}
async function save(s){await chrome.storage.local.set({[STORE]:s});}
async function plan(){const s=await load();if(s.accounts.some(a=>a.auto&&!a.paused)){await chrome.alarms.create(ALARM,{delayInMinutes:10,periodInMinutes:10});}else await chrome.alarms.clear(ALARM);}
function readGoogle(expected,projectName){
 const u=new URL(expected);
 if(location.origin!==u.origin||location.pathname!=='/rate-limit'||new URLSearchParams(location.search).get('project')!==u.searchParams.get('project'))return null;
 const visible=e=>e&&e.getClientRects().length>0&&getComputedStyle(e).visibility==='visible';
 const selected=(x,t)=>(x.innerText||x.selectedOptions?.[0]?.textContent||'').trim().split('\n').some(v=>v.trim()===t);
 const boxes=[...document.querySelectorAll('[role="combobox"],select')].filter(visible);
 if(!boxes.some(x=>selected(x,projectName))||!boxes.some(x=>selected(x,'1 Day')))return null;
 for(const table of [...document.querySelectorAll('table,[role="table"]')].filter(visible).slice(0,6)){
 const matrix=[...table.querySelectorAll('tr,[role="row"]')].filter(visible).slice(0,150).map(row=>[...row.querySelectorAll('th,td,[role="columnheader"],[role="cell"]')].filter(visible).slice(0,16).map(cell=>(cell.innerText||'').trim().slice(0,130)));
 if(matrix.some(row=>['MODEL','RPM','TPM','RPD'].every(k=>row.some(c=>c.toUpperCase()===k))))return matrix;
 }return null;
}
function readCloudflare(expected){
 if(location.origin+location.pathname.replace(/\/$/,'')!==expected)return null;
 const visible=e=>e&&e.getClientRects().length>0&&getComputedStyle(e).visibility==='visible';
 const root=document.querySelector('main,[role="main"]')||document.body;
 for(const e of root.querySelectorAll('p,span,div,small,strong,label')){if(!visible(e))continue;const t=(e.innerText||'').replace(/\s+/g,' ').trim();if(t.length<=80&&/^Neurons used today:\s*[\d.,]+/i.test(t)&&t.includes('/'))return t;}
 return null;
}
async function read(account){
 const a=C.config(account);
 if(!await chrome.permissions.contains({origins:[C.HOSTS[a.provider]]}))throw Error('Dashboard permission not granted.');
 let tab;try{
 tab=await chrome.tabs.create({url:a.url,active:false});
 const end=Date.now()+22000;
 while(Date.now()<end){
 try{
 const fn=a.provider==='google'?readGoogle:readCloudflare;
 const args=a.provider==='google'?[a.url,a.projectName]:[a.url];
 const [{result}]=await chrome.scripting.executeScript({target:{tabId:tab.id},func:fn,args});
 const rows=a.provider==='google'?C.parseGoogle(result):C.parseCloudflare(result);
 if(a.provider==='google'?rows.length:!!rows)return {at:Date.now(),data:rows};
 }catch{}
 await new Promise(r=>setTimeout(r,800));
 }throw Error('No verified quota dashboard reading. Sign in or check the selected account.');
 }finally{if(tab?.id!==undefined)await chrome.tabs.remove(tab.id).catch(()=>{});}
}
async function refresh(id=null){
 if(busy)return {error:'A quota refresh is already in progress.'};busy=true;
 try{
 const original=await load();const candidates=original.accounts.filter(a=>id?a.id===id:a.auto&&!a.paused);
 for(const a of candidates){
 let snapshot,error;try{snapshot=await read(a);}catch(e){error=e.message||'Dashboard unavailable.';}
 const now=await load();const i=now.accounts.findIndex(x=>x.id===a.id&&x.url===a.url&&x.projectName===a.projectName);
 if(i<0)continue;const existing=now.accounts[i];
 // Do not apply an old snapshot to a changed account or opt-in configuration.
 now.accounts[i]={...existing,...(snapshot?{snapshot,paused:false,error:''}:{paused:true,error}),checkedAt:Date.now()};await save(now);
 }
 await plan();return {ok:true};
 }finally{busy=false;}
}
function projection(s){return {accounts:s.accounts.map(a=>({id:a.id,provider:a.provider,label:a.label,auto:a.auto===true,paused:a.paused===true,error:a.error||'',snapshot:a.snapshot||null,checkedAt:a.checkedAt||null}))};}
async function action(m,sender){
 if(sender.id!==chrome.runtime.id)return {error:'Untrusted sender'};
 const own=sender.url===chrome.runtime.getURL('options.html')||sender.url===chrome.runtime.getURL('popup.html');
 if(!own&&!C.permitted(sender))return {error:'Unsupported page'};
 if(m.op==='state')return projection(await load());
 if(m.op==='options'){await chrome.runtime.openOptionsPage();return {ok:true};}
 if(m.op==='refresh'&&typeof m.id==='string')return refresh(m.id);
 if(!own)return {error:'Open companion settings to change dashboard access.'};
 if(m.op==='settings')return load();
 if(m.op==='put'){
 const x=C.config(m.account);
 if(!await chrome.permissions.contains({origins:[C.HOSTS[x.provider]]}))return {error:'Grant the provider dashboard permission first.'};
 const s=await load();if(s.accounts.length>=12)return {error:'Maximum 12 named dashboard mappings.'};
 s.accounts.push({...x,id:crypto.randomUUID(),paused:false});await save(s);await plan();return {ok:true};
 }
 if(m.op==='toggle'){const s=await load();const a=s.accounts.find(x=>x.id===m.id);if(!a)return {error:'Unknown account'};a.auto=m.auto===true;a.paused=false;await save(s);await plan();return {ok:true};}
 if(m.op==='remove'){const s=await load();s.accounts=s.accounts.filter(a=>a.id!==m.id);await save(s);await plan();return {ok:true};}
 return {error:'Unknown operation'};
}
chrome.runtime.onMessage.addListener((m,sender,reply)=>{action(m||{},sender).then(reply,()=>reply({error:'Companion action failed.'}));return true;});
chrome.alarms.onAlarm.addListener(a=>{if(a.name===ALARM)void refresh();});
chrome.runtime.onInstalled.addListener(()=>void plan());
chrome.runtime.onStartup.addListener(()=>void plan());
