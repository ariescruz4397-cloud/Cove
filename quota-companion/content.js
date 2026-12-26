(()=>{
if(window.top!==window||!['http://127.0.0.1:4174','http://127.0.0.1:4274'].includes(location.origin))return;
document.documentElement.dataset.coveQuotaCompanion='1';
const el=(t,s,c)=>{const e=document.createElement(t);if(s)e.textContent=s;if(c)e.className=c;return e;};
const format=x=>Number(x).toLocaleString(undefined,{maximumFractionDigits:2});
const C=CoveQuotaCore;
let scheduled=false, panel=null, paintVersion=0;
function mount(){
 const path=location.pathname;
 if(path!=='/cove/quotas'){panel?.remove();panel=null;return;}
 const root=document.querySelector('#cove-main');if(!root)return;
 if(panel?.isConnected&&panel.dataset.path===path)return;
 panel?.remove();panel=el('section','','card cqc-panel');panel.dataset.path=path;
 const head=el('div','','cqc-head');head.append(el('h2','Cove Quota Companion'),el('span','Installed · read-only','cqc-tag'));
 const settings=el('button','Configure quota dashboards','btn quiet');settings.type='button';settings.onclick=ev=>{if(ev.isTrusted)void chrome.runtime.sendMessage({op:'options'});};
 head.append(settings);panel.append(head,el('p','Data stays in this browser. Google 1-day peak readings are not live remaining balances; Cloudflare has a daily usage meter.'));
 const body=el('div');panel.append(body);(root.querySelector('#cove-quota-companion-slot') || root).append(panel);
 async function paint(){
 const version=++paintVersion;
 const [s,catalog]=await Promise.all([
  chrome.runtime.sendMessage({op:'state'}).catch(()=>null),
  C.fetchApprovedCatalog(location.origin)
 ]);
 if(version!==paintVersion||!body.isConnected)return;body.replaceChildren();
 if(!s||!Array.isArray(s.accounts)||!s.accounts.length){body.append(el('p','No mapped dashboards. Configure the Google project or Cloudflare account that owns your API key.'));return;}
 if(!catalog){body.append(el('p','Approved models unavailable. Sign in to Cove or refresh this page; no unverified quota rows are shown.'));return;}
 const accounts=s.accounts.filter(a=>catalog.providers.has(a.provider));
 if(!accounts.length){body.append(el('p','No mapped dashboards for currently approved models.'));return;}
 for(const a of accounts){const card=el('article','','cqc-account');const row=el('div','','cqc-head');row.append(el('strong',a.label+' · '+(a.provider==='google'?'Google AI Studio':'Cloudflare Workers AI')));
 const refresh=el('button','Refresh now','btn quiet');refresh.type='button';refresh.onclick=async ev=>{if(!ev.isTrusted)return;refresh.disabled=true;refresh.textContent='Reading…';await chrome.runtime.sendMessage({op:'refresh',id:a.id}).catch(()=>{});await paint();};row.append(refresh);card.append(row);
 card.append(el('small',a.paused?'Paused · '+a.error:a.auto?'Refresh every 10 minutes':'Manual refresh'));
 const snap=a.snapshot;
 if(!snap||!Number.isFinite(snap.at)){card.append(el('p','No verified reading yet.'));body.append(card);continue;}
 const age=Date.now()-snap.at;card.append(el('small','Read '+new Date(snap.at).toLocaleString()+(age>1200000?' · stale; refresh required':'')));
 if(a.provider==='google'&&Array.isArray(snap.data)){
 const approved=C.approvedGoogleRows(snap.data,catalog);
 if(!approved.length){card.append(el('p','No verified dashboard reading for currently approved Google models.'));body.append(card);continue;}
 const table=el('table');const tr=el('tr');for(const h of ['Model','RPM peak / limit','TPM peak / limit','RPD peak / limit'])tr.append(el('th',h));table.append(tr);
 for(const v of approved){const r=el('tr');r.append(el('td',v.name));for(const k of ['RPM','TPM','RPD'])r.append(el('td',v[k]?.label||'—'));table.append(r);}card.append(table,el('small','Provider dashboard, 1-day peaks. Exact remaining quota is not reported.'));
 }else if(a.provider==='cloudflare'&&snap.data&&Number.isFinite(snap.data.used)&&snap.data.limit===10000){
 const v=snap.data,same=Math.floor(snap.at/86400000)===Math.floor(Date.now()/86400000);
 card.append(el('p',v.label+' neurons used'+(same?' · '+(v.approx?'about ':'')+format(v.remaining)+' left at reading':' · previous UTC quota window')));
 const progress=el('progress');progress.max=v.limit;progress.value=Math.min(v.used,v.limit);card.append(progress,el('small','Shared Workers AI daily allocation for the account, not per-model. Daily reset: 00:00 UTC.'));
 }
 body.append(card);}
 }
 void paint();
 // The single storage listener repaints only the active panel through a local event.
 panel.addEventListener('cqc-refresh',()=>void paint());
}
function schedule(){if(!scheduled){scheduled=true;requestAnimationFrame(()=>{scheduled=false;mount()});}}
new MutationObserver(schedule).observe(document.documentElement,{childList:true,subtree:true});
chrome.storage.onChanged.addListener((changes,area)=>{if(area==='local'&&changes.coveQuotaCompanionV1)panel?.dispatchEvent(new Event('cqc-refresh'));});
window.addEventListener('popstate',schedule);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)panel?.dispatchEvent(new Event('cqc-refresh'));});
setInterval(()=>{if(!document.hidden&&location.pathname==='/cove/quotas')panel?.dispatchEvent(new Event('cqc-refresh'));},60000);
schedule();
})();