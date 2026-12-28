(async function(payload){
'use strict';
const origin='https://192.168.100.92:8445',id='cove-desktop-shared-quota',styleId=id+'-style';
const live=()=>window.top===window&&location.origin===origin&&location.pathname==='/cove/quotas';
if(!live())return;
const slot=document.querySelector('#cove-main[aria-label="Quotas"] #cove-quota-companion-slot');
if(!slot)return;
const tag=Symbol.for('Cove.Quota.contact');
const previous=slot[tag];
previous?.cancel();
const controller=new AbortController();
let expiry,monitor;
const current={cancel(){controller.abort();clearTimeout(expiry);clearInterval(monitor)}};
slot[tag]=current;
const active=()=>live() && slot.isConnected && slot[tag]===current;
const clear=()=>{const old=document.getElementById(id);if(old)old.remove();if(document.documentElement.dataset.coveDesktopSharedQuota==='1'){delete document.documentElement.dataset.coveDesktopSharedQuota;delete document.documentElement.dataset.coveQuotaCompanion;}document.getElementById(styleId)?.remove();};
function info(message){
 if(!active())return;
 clear();
 const note=document.createElement('p');note.id=id;note.textContent=message;slot.append(note);
}
const offline='Desktop snapshots unavailable. Enable local sharing in Chrome Companion 1.1.6 and check the Windows bridge. Contact expires after 20 minutes.';
monitor=setInterval(()=>{if(!active()){current.cancel();if(slot[tag]===current){slot.querySelector('#'+id)?.remove();delete slot[tag];if(!live())clear();}}},500);
if(!payload){info(offline);return;}
let s;try{s=JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(payload),c=>c.charCodeAt(0))));}catch{clear();return;}
if(!s||s.origin!==origin||s.enabled!==true||!Array.isArray(s.accounts)){clear();return;}
const remaining=s.writtenAt+1200000-Date.now();
if(!(remaining>0&&remaining<=1200000)){info(offline);return;}
expiry=setTimeout(()=>{if(active())info(offline);controller.abort()},remaining);
const timeout=setTimeout(()=>controller.abort(),8000);
let data;try{const response=await fetch(origin+'/api/v1/cove/routing',{method:'GET',credentials:'same-origin',redirect:'error',cache:'no-store',headers:{Accept:'application/json'},signal:controller.signal});if(response.ok)data=await response.json();}catch{}finally{clearTimeout(timeout)}
if(!active()||Date.now()>=s.writtenAt+1200000)return;
if(!data||data.freeOnly!==true||!Array.isArray(data.models)){
 info('Desktop readings hidden. Sign in and verify the free model catalog in Cove Router.');return;
}
const key=x=>String(x).trim().toLowerCase().replace(/[\s-]+/g,'-'); const google=new Set(),providers=new Set();
for(const m of data.models){if(!m||m.free!==true||m.ready!==true||typeof m.model!=='string')continue;if(m.provider==='google'){const n=m.model.split('/').pop();if(/^(gemini|gemma)-[a-z0-9.-]+$/i.test(n)){google.add(key(n));providers.add('google');}}else if(m.provider==='cloudflare')providers.add('cloudflare');}
const el=(t,text)=>{const e=document.createElement(t);if(text)e.textContent=text;return e;};const fmt=v=>Number(v).toLocaleString(undefined,{maximumFractionDigits:2});const pair=p=>p?(p.approx?'~':'')+fmt(p.used)+' / '+fmt(p.limit):'-';
const panel=el('section');panel.id=id;panel.className='card cqc-panel';panel.append(el('h2','Cove Quota Companion'),el('small','Shared from Chrome on this Windows login • read-only • last contact '+new Date(s.writtenAt).toLocaleTimeString()),el('p','Refresh or configure readings in Chrome. Dashboard snapshots are not live remaining balances. Only currently approved free models are shown.'));
const accounts=s.accounts.filter(a=>providers.has(a.provider));if(!accounts.length)panel.append(el('p','No shared dashboard readings for currently approved models.'));
for(const a of accounts){const row=el('article');row.className='cqc-account';row.append(el('strong',a.label+' — '+(a.provider==='google'?'Google AI Studio':'Cloudflare Workers AI')),el('small',a.paused?'Paused — refresh in Chrome':a.auto?'Chrome automatic refresh enabled':'Refresh manually in Chrome'));const v=a.snapshot;
 if(!v){row.append(el('p','No verified reading yet.'));panel.append(row);continue;}
 const stale=Date.now()-v.at>=1200000;row.append(el('small','Read '+new Date(v.at).toLocaleString()+(stale?' — stale; refresh required':'')));
 if(a.provider==='google'){const rows=v.data.filter(x=>google.has(key(x.name)));if(!rows.length)row.append(el('p','No verified quota rows for approved Google models.'));else{const table=el('table');const header=el('tr');for(const h of ['Model','RPM peak / limit','TPM peak / limit','RPD peak / limit'])header.append(el('th',h));table.append(header);for(const x of rows){const tr=el('tr');tr.append(el('td',x.name));for(const k of ['RPM','TPM','RPD'])tr.append(el('td',pair(x[k])));table.append(tr);}row.append(table);}row.append(el('small','Google 1-day peaks, not live remaining quota.'));}
 else {const p=v.data,same=Math.floor(v.at/86400000)===Math.floor(Date.now()/86400000);row.append(el('p',pair(p)+' neurons used'+(same&&!stale&&!a.paused?' — '+(p.approx?'about ':'')+fmt(Math.max(0,p.limit-p.used))+' left at reading':!same?' — previous UTC quota window':' — historical only')));const progress=el('progress');progress.max=p.limit;progress.value=Math.min(p.used,p.limit);row.append(progress,el('small','Shared daily allocation; reset at 00:00 UTC.'));}
 panel.append(row);
}
clear();document.documentElement.dataset.coveDesktopSharedQuota='1';document.documentElement.dataset.coveQuotaCompanion='1';const style=el('style');style.id=styleId;style.textContent='#'+id+'{display:grid;min-width:0;overflow:auto;gap:10px;margin-bottom:14px;padding:12px}#'+id+' article{border:1px solid #8885;border-radius:8px;padding:12px;display:grid;gap:8px}#'+id+' table{width:100%;border-collapse:collapse}#'+id+' td,#'+id+' th{padding:7px;text-align:left;border-bottom:1px solid #8883}#'+id+' progress{width:100%}#'+id+' small{opacity:.8;display:block}';document.head.append(style);slot.append(panel);
})(/*PAYLOAD*/null)
