(function(){
'use strict';
// Chrome match patterns cannot restrict port; enforce exact trusted origins here.
const ORIGINS=new Set(['http://127.0.0.1:4174','http://127.0.0.1:4274','https://192.168.100.92:8445']);
const isCoveOrigin=origin=>typeof origin==='string'&&ORIGINS.has(origin);
const HOSTS={google:'https://aistudio.google.com/*',cloudflare:'https://dash.cloudflare.com/*'};
const norm=s=>String(s??'').replace(/\s+/g,' ').trim();
function config(input){
 if(!input||!Object.hasOwn(HOSTS,input.provider))throw Error('Select a supported provider.');
 const label=norm(input.label);if(!label||label.length>60||/[\n\r]/.test(label))throw Error('Enter a short account nickname.');
 let u;try{u=new URL(input.url)}catch{throw Error('Paste the provider dashboard URL.');}
 if(u.username||u.password||u.hash)throw Error('Use the official dashboard URL without credentials or fragments.');
 let projectName='',url;
 if(input.provider==='google'){
  if(u.origin!=='https://aistudio.google.com'||u.pathname!=='/rate-limit')throw Error('Open the Google AI Studio Rate limits page.');
  const id=u.searchParams.get('project');
  if(!id||!/^[-a-zA-Z0-9_]{1,100}$/.test(id))throw Error('The Rate limits link must include the selected project.');
  projectName=norm(input.projectName);if(!projectName||projectName.length>100)throw Error('Enter the exact selected project name shown by AI Studio.');
  const dest=new URL('https://aistudio.google.com/rate-limit');dest.searchParams.set('project',id);dest.searchParams.set('timeRange','last-1-day');url=dest.href;
 }else{
  if(u.origin!=='https://dash.cloudflare.com'||!/^\/[a-f0-9]{32}\/ai\/workers-ai\/usage\/?$/i.test(u.pathname))throw Error('Use the Cloudflare Workers AI Usage page for the matching account.');
  url=u.origin+u.pathname.replace(/\/$/,'');
 }
 return {provider:input.provider,label,url,projectName,auto:input.auto===true};
}
function parsePair(s){
 const hits=[...norm(s).matchAll(/(?:^|[^\d.,])((?:\d[\d,.]*)\s*[KMB]?\s*\/\s*(?:\d[\d,.]*)\s*[KMB]?)(?=$|[^\d.,])/gi)];
 const labels=[...new Set(hits.map(x=>norm(x[1]).toUpperCase()))];if(labels.length!==1)return null;
 const m=labels[0].match(/^([\d,.]+)\s*([KMB]?)\s*\/\s*([\d,.]+)\s*([KMB]?)$/i);
 if(!m)return null;
 const n=(x,u)=>Number(x.replace(/,/g,''))*(({K:1e3,M:1e6,B:1e9})[u.toUpperCase()]||1);
 const used=n(m[1],m[2]),limit=n(m[3],m[4]);if(!Number.isFinite(used)||!Number.isFinite(limit)||used<0||used>1e12||limit<=0||limit>1e12)return null;
 return {used,limit,label:labels[0],approx:!!(m[2]||m[4])};
}
function parseGoogle(matrix){
 if(!Array.isArray(matrix)||matrix.length>150)return [];
 const h=matrix.findIndex(r=>Array.isArray(r)&&['MODEL','RPM','TPM','RPD'].every(k=>r.some(v=>norm(v).toUpperCase()===k)));if(h<0)return [];
 const header=matrix[h].map(x=>norm(x).toUpperCase());const result=[],seen=new Set();
 for(const line of matrix.slice(h+1)){if(!Array.isArray(line))continue;const category=norm(line[header.indexOf('CATEGORY')]);if(/^(Map|Search)\s+grounding$/i.test(category))continue;const name=norm(line[header.indexOf('MODEL')]);if(!/^(Gemini|Gemma)(?: |$)[\w .()+/-]{0,90}$/i.test(name)||seen.has(name))continue;
 const fields={};for(const k of ['RPM','TPM','RPD']){const v=parsePair(line[header.indexOf(k)]);if(v)fields[k]=v;}
 if(Object.keys(fields).length){result.push({name,...fields});seen.add(name);}if(result.length>=50)break;}
 return result;
}
function parseCloudflare(text){
 const m=norm(text).match(/^Neurons used today:\s*((?:\d[\d,]*)(?:\.\d+)?\s*[kKmM]?)\s*\/\s*((?:\d[\d,]*)(?:\.\d+)?\s*[kKmM]?)$/i);
 if(!m)return null;const p=parsePair(m[1]+' / '+m[2]);if(!p||p.limit!==10000)return null;return {...p,remaining:Math.max(0,p.limit-p.used)};
}
function permitted(sender){
 try{
  if(sender.frameId!==0)return false;
  const documentURL=new URL(sender.url);
  if(!isCoveOrigin(documentURL.origin)||
     (sender.origin!==undefined&&sender.origin!==documentURL.origin))return false;
  // Chrome keeps sender.url at initial load across pushState. Only trust the
  // browser's current top-level tab on that exact origin, never message data.
  const current=sender.tab===undefined?documentURL:new URL(sender.tab.url);
  return current.origin===documentURL.origin&&
   (current.pathname==='/cove/quotas'||current.pathname==='/cove/routing');
 }catch{return false;}
}
/* Match only exact provider model IDs from the active Cove free catalog.
   Route prefixes on guarded relays are not part of the provider model ID. */
const modelKey=s=>norm(s).toLowerCase().replace(/[\s-]+/g,'-');
function approvedCatalog(routing){
 if(!routing||routing.freeOnly!==true||!Array.isArray(routing.models))return null;
 const google=new Set(), providers=new Set();
 for(const m of routing.models){
  if(!m||m.free!==true||m.ready!==true||typeof m.model!=='string')continue;
  if(m.provider==='google'){
   const id=m.model.split('/').pop();
   if(/^(gemini|gemma)-[a-z0-9.-]+$/i.test(id)){google.add(modelKey(id));providers.add('google');}
  }else if(m.provider==='cloudflare')providers.add('cloudflare');
 }
 return {google,providers};
}
function approvedGoogleRows(rows,catalog){
 if(!catalog||!Array.isArray(rows))return [];
 return rows.filter(v=>v&&typeof v.name==='string'&&catalog.google.has(modelKey(v.name)));
}
async function fetchApprovedCatalog(origin,fetcher=globalThis.fetch){
 // Same-origin browser session only: no reading, storing or forwarding auth tokens or cookies.
 if(!isCoveOrigin(origin))return null;
 try{
  const response=await fetcher(origin+'/api/v1/cove/routing',{
   method:'GET',credentials:'same-origin',cache:'no-store',redirect:'error',
   headers:{Accept:'application/json'},signal:AbortSignal.timeout(8000)
  });
  return response.ok?approvedCatalog(await response.json()):null;
 }catch{return null;}
}
const api={ORIGINS,isCoveOrigin,HOSTS,config,parsePair,parseGoogle,parseCloudflare,permitted,approvedCatalog,approvedGoogleRows,fetchApprovedCatalog};globalThis.CoveQuotaCore=api;if(typeof module!=='undefined')module.exports=api;
})();
