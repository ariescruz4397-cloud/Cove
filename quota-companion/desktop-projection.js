(function(){
'use strict';
const origin='https://192.168.100.92:8445', number=x=>typeof x==='number'&&Number.isFinite(x)&&x>=0&&x<=1e12;
const time=x=>Number.isSafeInteger(x)&&x>0&&x<=Date.now();
const pair=p=>p&&number(p.used)&&number(p.limit)&&p.limit>0?{used:p.used,limit:p.limit,approx:p.approx===true}:null;
function project(s,enabled){
 const accounts=[],counts={google:0,cloudflare:0};
 if(enabled===true&&Array.isArray(s?.accounts))for(const a of s.accounts.slice(0,12)){
  if(!a||!['google','cloudflare'].includes(a.provider)||typeof a.label!=='string'||!a.label.trim()||a.label.length>60||/[\x00-\x1f\x7f]/.test(a.label))continue;
  let snapshot=null;const v=a.snapshot;
  if(v&&time(v.at)){
   if(a.provider==='cloudflare'){const p=pair(v.data);if(p&&p.limit===10000)snapshot={at:v.at,data:p};}
   else if(Array.isArray(v.data)){const rows=[];for(const row of v.data.slice(0,50)){
    if(!row||typeof row.name!=='string'||!/^(Gemini|Gemma)[ -][a-z0-9][a-z0-9 .-]{0,89}$/i.test(row.name))continue;
    const out={name:row.name};for(const k of ['RPM','TPM','RPD']){const p=pair(row[k]);if(p)out[k]=p;}if(Object.keys(out).length>1)rows.push(out);
   }if(rows.length)snapshot={at:v.at,data:rows};}
  }
  accounts.push({provider:a.provider,label:'Mapping '+(++counts[a.provider]),paused:a.paused===true,auto:a.auto===true,snapshot});
 }
 return {version:1,origin,enabled:enabled===true,accounts};
}
const api={project};globalThis.CoveDesktopProjection=api;if(typeof module!=='undefined')module.exports=api;
})();
