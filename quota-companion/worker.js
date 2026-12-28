importScripts('core.js','desktop-projection.js');
const C=CoveQuotaCore, STORE='coveQuotaCompanionV1', ALARM='cove-quota-auto-v1';
let busy=false;
// Keep opt-in separate from account saves. A slow dashboard read must never undo revocation.
const SHARE='coveDesktopConsentV1',permission={permissions:['nativeMessaging']};
let desktopQueue=Promise.resolve();
function serial(fn){
 const next=desktopQueue.then(fn,fn);desktopQueue=next.catch(()=>{});return next;
}
async function preference(){
 const value=(await chrome.storage.local.get(SHARE))[SHARE];
 return {channel:/^[a-f0-9]{32}$/.test(value?.channel)?value.channel:null,enabled:value?.enabled===true};
}
async function load(){
 const r=await chrome.storage.local.get(STORE),s=r[STORE],p=await preference();
 return {accounts:Array.isArray(s?.accounts)?s.accounts.slice(0,12):[],desktopShare:!!p.channel&&p.enabled};
}
async function deliver(p){
 try{
  if(!await chrome.permissions.contains(permission))return {error:'Desktop share permission not granted.'};
  const latest=await load();
  const payload=CoveDesktopProjection.project(latest,p.enabled);
  const result=await chrome.runtime.sendNativeMessage('com.cove.quota_bridge',{...payload,channel:p.channel,sentAt:Date.now()});
  return result?.ok===true?{ok:true}:{error:'Bridge rejected the snapshot. Check the installed version and turn off sharing in other Chrome profiles.'};
 }catch{return {error:'Desktop bridge unavailable. Register the verified bridge for this extension and try again.'};}
}
async function setSharing(enabled,removed=false){
 const prior=await preference();
 const channel=prior.channel||crypto.randomUUID().replace(/-/g,'');
 const savePref=enabled=>chrome.storage.local.set({[SHARE]:{channel,enabled}});
 if(!enabled){
  await savePref(false);
  const result=removed||!prior.enabled?{ok:true}:await deliver({channel,enabled:false});
  await plan();
  return result.error?{error:'Sharing off. The last desktop copy expires within 20 minutes.'}:result;
 }
 const result=await deliver({channel,enabled:true});
 const success=result.ok===true&&await chrome.permissions.contains(permission);
 await savePref(success);await plan();
 return success?result:{error:result.error||'Desktop permission was removed. Sharing is off.'};
}
function syncDesktop(){
 return serial(async()=>{
  const p=await preference();if(!p.enabled||!p.channel)return;
  if(!await chrome.permissions.contains(permission))return setSharing(false,true);
  return deliver(p);
 });
}
chrome.permissions.onRemoved.addListener(p=>{
 if(p.permissions?.includes('nativeMessaging'))void serial(()=>setSharing(false,true));
});
async function save(s){
 await chrome.storage.local.set({[STORE]:{accounts:s.accounts}});
 if(s.desktopShare)await syncDesktop();
}
async function plan(){const s=await load();if(s.desktopShare||s.accounts.some(a=>a.auto&&!a.paused)){await chrome.alarms.create(ALARM,{delayInMinutes:10,periodInMinutes:10});}else await chrome.alarms.clear(ALARM);}
function readGoogle(expected,projectName){
 const u=new URL(expected);
 if(location.origin!==u.origin||location.pathname!=='/rate-limit'||new URLSearchParams(location.search).get('project')!==u.searchParams.get('project'))return {reason:'Google Rate Limit URL or project ID changed.'};
 const visible=e=>e&&e.getClientRects().length>0&&getComputedStyle(e).visibility==='visible';
 const norm=x=>String(x||'').replace(/\s+/g,' ').trim();
 // Match the selected value exactly, not a containing string or another project.
 const selected=(x,t,ignoreCase=false)=>{
  const eq=v=>ignoreCase?norm(v).toUpperCase()===norm(t).toUpperCase():norm(v)===norm(t);
  if(eq(x.selectedOptions?.[0]?.textContent)||eq(x.innerText)||String(x.innerText||'').split('\n').some(eq))return true;
  return [...x.querySelectorAll('*')].some(v=>visible(v)&&v.children.length===0&&eq(v.innerText||v.textContent));
 };
 const boxes=[...document.querySelectorAll('[role="combobox"],select')].filter(visible);
 if(!boxes.some(x=>selected(x,projectName)))return {reason:'Selected Google project name does not match the saved mapping. Check the exact project name in Companion settings.'};
 if(!boxes.some(x=>selected(x,'1 Day')))return {reason:'Google Rate Limit time range is not verified as 1 Day.'};
 for(const table of [...document.querySelectorAll('table,[role="table"]')].filter(visible).slice(0,6)){
  const elements=[...table.querySelectorAll('tr,[role="row"]')].filter(visible).slice(0,150);
  const labels=['MODEL','CATEGORY','RPM','TPM','RPD','CHARTS'];
  const matrix=elements.map(row=>{
   const cells=[...row.querySelectorAll('th,td,[role="columnheader"],[role="cell"]')].filter(visible).slice(0,16);
   const headers=cells.map(cell=>labels.find(k=>selected(cell,k,true))||'');
   if(['MODEL','RPM','TPM','RPD'].every(k=>headers.includes(k)))return headers;
   return cells.map(cell=>(cell.innerText||'').trim().slice(0,130));
  });
  if(!matrix.some(row=>['MODEL','RPM','TPM','RPD'].every(k=>row.some(c=>c.toUpperCase()===k))))continue;
  // Google collapses the rate-limit table by default. Expand only its own exact "See more" control.
  for(let area=table.parentElement,depth=0;area&&depth<5;area=area.parentElement,depth++){
   const more=[...area.querySelectorAll('button')].filter(b=>visible(b)&&!b.disabled&&selected(b,'See more'));
   if(more.length===1){more[0].click();return {reason:'Expanding the Google model quota table.'};}
   if(more.length>1)break;
  }
  return {matrix};
 }
 return {reason:'Google Rate Limit table headers were not recognized.'};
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
 const end=Date.now()+(a.provider==='google'?35000:22000);let lastReason='';
 while(Date.now()<end){
 try{
 const fn=a.provider==='google'?readGoogle:readCloudflare;
 const args=a.provider==='google'?[a.url,a.projectName]:[a.url];
 const [{result}]=await chrome.scripting.executeScript({target:{tabId:tab.id},func:fn,args});
 if(a.provider==='google'&&result?.reason)lastReason=result.reason; const rows=a.provider==='google'?C.parseGoogle(result?.matrix):C.parseCloudflare(result); if(a.provider==='google'&&result?.matrix&&!rows.length)lastReason='Google returned a recognized table but no numeric quota readings yet.';
 if(a.provider==='google'?rows.length:!!rows)return {at:Date.now(),data:rows};
 }catch{}
 await new Promise(r=>setTimeout(r,800));
 }throw Error(lastReason||'No verified quota dashboard reading. Sign in or check the selected account.');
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
 await plan();const s=await load();if(s.desktopShare)await syncDesktop();return {ok:true};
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
 if(m.op==='desktopShare'){
  if(sender.url!==chrome.runtime.getURL('options.html')||sender.frameId!==0||typeof m.enabled!=='boolean')return {error:'Use the extension settings tab.'};
  return serial(()=>setSharing(m.enabled));
 }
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
chrome.runtime.onInstalled.addListener(()=>void plan().then(syncDesktop));
chrome.runtime.onStartup.addListener(()=>void (async()=>{await plan();const s=await load();if(s.desktopShare)await syncDesktop();})());
