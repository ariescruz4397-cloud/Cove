const C=CoveQuotaCore,$=id=>document.getElementById(id),msg=x=>chrome.runtime.sendMessage(x);
const status=s=>$('status').textContent=s;
const provider=$('provider');
const START={google:'https://aistudio.google.com/rate-limit',cloudflare:'https://dash.cloudflare.com/?to=/:account/ai/workers-ai'};
let discovery=null;
function guide(){const google=provider.value==='google';
 $('projectrow').hidden=!google;
 $('guide').textContent=google?'Open AI Studio, choose your API key’s project in Rate limits, then return here and select Use selected dashboard. Enter the exact project name shown there.':'Open Workers AI, select your API key’s account, then open Usage. Return here and select Use selected dashboard.';
}
provider.onchange=()=>{discovery=null;$('url').value='';$('project').value='';guide();};
guide();
$('openDashboard').onclick=async()=>{try{
 const selected=provider.value;const tab=await chrome.tabs.create({url:START[selected],active:true});
 discovery={provider:selected,tabId:tab.id};status('Choose the correct account or project on the opened dashboard, then return here.');
}catch{status('Could not open the official dashboard. You can paste its URL manually.');}};
$('captureDashboard').onclick=async()=>{try{
 const selected=provider.value;
 if(!discovery||discovery.provider!==selected)throw Error('Open the official dashboard first.');
 // Explicit user gesture grants only the same provider host permission already used by the companion.
 if(!await chrome.permissions.request({origins:[C.HOSTS[selected]]})){status('Read-only dashboard permission declined. No mapping saved.');return;}
 if(provider.value!==selected||!discovery||discovery.provider!==selected)throw Error('Provider changed. Open its dashboard again.');
 const tab=await chrome.tabs.get(discovery.tabId);
 // Validate and canonicalize only the chosen tab. Do not enumerate or read unrelated tabs.
 const candidate=C.config({provider:selected,label:'Dashboard selection',url:tab.url,projectName:selected==='google'?'Selected project':'',auto:false});
 $('url').value=candidate.url;
 if(!$('label').value)$('label').value=selected==='google'?'Google AI Studio':'Cloudflare Workers AI';
 status(selected==='google'?'Dashboard URL captured. Enter the exact project name and save.':'Dashboard URL captured. Review the nickname and save.');
}catch(e){status(e.message||'Could not use this dashboard. Select its Usage or Rate limits page and retry.');}};

function el(tag,text){const x=document.createElement(tag);if(text)x.textContent=text;return x}
let desktopEnabled=false;
async function render(){const s=await msg({op:'settings'});if(s.error){status(s.error);return;}
desktopEnabled=s.desktopShare===true;
$('desktopShare').textContent=desktopEnabled?'Disable desktop sharing':'Enable desktop sharing';
const root=$('accounts');root.replaceChildren();
for(const a of s.accounts){const box=el('article'),header=el('strong',a.label+' · '+a.provider),detail=el('small',a.paused?'Paused: '+(a.error||'manual pause'):a.auto?'Automatic refresh enabled':'One-click only');const actions=el('div'),refresh=el('button','Refresh now'),toggle=el('button',a.auto&&!a.paused?'Turn off automatic refresh':'Enable automatic refresh'),remove=el('button','Remove mapping');
refresh.onclick=async()=>{refresh.disabled=true;status('Reading the selected provider dashboard…');const r=await msg({op:'refresh',id:a.id});status(r.error||'Refresh finished.');await render();};toggle.onclick=async()=>{const r=await msg({op:'toggle',id:a.id,auto:!(a.auto&&!a.paused)});status(r.error||'Refresh preference saved.');await render();};remove.onclick=async()=>{if(confirm('Remove this dashboard mapping and its locally stored snapshot?')){await msg({op:'remove',id:a.id});await render();}};
actions.append(refresh,toggle,remove);box.append(header);if(a.provider==='google')box.append(el('small','Selected project: '+a.projectName));box.append(detail,actions);root.append(box);}
}
$('form').onsubmit=async ev=>{ev.preventDefault();try{const account=C.config({provider:provider.value,label:$('label').value,url:$('url').value,projectName:$('project').value,auto:$('auto').checked});
const allowed=await chrome.permissions.request({origins:[C.HOSTS[account.provider]]});if(!allowed){status('Permission was declined. No mapping saved.');return;}
const r=await msg({op:'put',account});if(r.error){status(r.error);return;}status('Mapping saved. Click Refresh now to verify it.');$('form').reset();provider.onchange();await render();}catch(e){status(e.message||'Could not save mapping.');}};
$('desktopShare').onclick=async()=>{
 const button=$('desktopShare'),out=$('desktopStatus'),enabled=!desktopEnabled;
 button.disabled=true;
 try{
  // Chrome requires a user gesture. No async settings read before request().
  if(enabled&&!await chrome.permissions.request({permissions:['nativeMessaging']})){out.textContent='Desktop sharing permission declined.';return;}
  const result=await msg({op:'desktopShare',enabled});
  out.textContent=result.error||(enabled?'Local sharing enabled.':'Local sharing disabled.');
  await render();
 }catch{out.textContent='Unable to update desktop sharing.';}finally{button.disabled=false;}
};
render();
