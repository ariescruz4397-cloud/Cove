const {chromium}=require(process.env.PLAYWRIGHT_PATH || 'playwright-core')
const assert=require('node:assert/strict'),fs=require('fs'),path=require('path')
const base='http://127.0.0.1:4274',site=path.resolve(process.env.COVE_STATIC || 'qa-private/ui')
async function main(){
 fs.mkdirSync('qa-private',{recursive:true})
 const browser=await chromium.launch({channel:'msedge',chromiumSandbox:true})
 try{
 for(const width of [375,1300])for(const tone of ['light','dark'])for(const guarded of [false,true]){
 const pid=guarded?'custom_'+'a'.repeat(32):'groq'
 let posts=[],errors=[],connected=true,deleted=false,samples=0
 const account={enabled:false,connected:false,state:'disabled',models:[]}
 const actions=[], loaded=new Set()
 const gateSource=fs.readFileSync(path.join(__dirname,'../fcc/src/free_claude_code/cove/free_credential.py'),'utf8')
 const reasons=JSON.parse('{'+gateSource.split('UNVERIFIED_PLANS = {')[1].split('}')[0].trim().replace(/,$/,'')+'}')
 assert.equal(Object.keys(reasons).length,4)
 // Read only the public literal directory, without importing provider clients.
 const directory=fs.readFileSync(path.join(__dirname,'../fcc/src/free_claude_code/cove/free_provider_directory.py'),'utf8')
 const pending=directory.split('PROVIDER_RESEARCH = (')[1].split(/\r?\n\)/)[0].trim().split(/\r?\n/).map(line=>{
   const [name,url,reason]=JSON.parse('['+line.trim().slice(1,-2)+']')
   return {name,url,reason}
 })
 assert.equal(pending.length,7)
 const other={provider:'sambanova',name:'Restart fixture',configured:false,state:'restart_required',freeModels:0,readyModels:0}
 let pendingRestart=false
 let blank=false
 const p=await browser.newPage({viewport:{width,height:width>600?870:820},colorScheme:tone,serviceWorkers:'block'})
 p.setDefaultTimeout(7000)
 p.on('pageerror',e=>{errors.push(e.message);console.log(e.message.slice(0,120))})
 await p.routeWebSocket('**/*',ws=>{})
 await p.addInitScript(t=>{if(window.top===window){localStorage.theme=t;void 0}},tone)
 const user={id:'test',role:'admin',name:'Tester',email:'tester@example.invalid',permissions:{features:{},chat:{},workspace:{}}}
 await p.route('**/*',async r=>{
  const u=new URL(r.request().url())
  if((r.request().postData()||'').includes('synthetic-ui-only')||u.href.includes('synthetic-ui-only'))errors.push('form residue in request')
  if(u.origin===base&&u.pathname.endsWith('.js'))loaded.add(u.pathname)
  if(u.origin!==base)return r.abort()
  const url=u.pathname
  if(url.includes('/profile/image')||url.includes('/profile/image.png'))return r.fulfill({path:path.join(site,'user.png')})
  if(!url.startsWith('/api/v1/cove/')){
    if(!url.startsWith('/api/')){
      const file=path.resolve(site,'.'+(url==='/'||url==='/auth'||url.startsWith('/cove/')?'/index.html':url))
      if(file.startsWith(site+path.sep)&&fs.existsSync(file)&&fs.statSync(file).isFile())return r.fulfill({path:file})
      return r.fulfill({status:404})
    }
    const data={'/api/v1/auths/sessions/refresh/browser':{expires_at:Math.floor(Date.now()/1000)+3600},'/api/config':{name:'Cove',version:'0.14.3',features:{auth:true,enable_login_form:true,enable_websocket:false},oauth:{providers:{}},default_models:'free',default_prompt_suggestions:[],audio:{tts:{},stt:{}},file:{},permissions:user.permissions},'/api/v1/auths/':user,'/api/v1/auths':user,'/api/v1/users/user/settings':{ui:{version:'0.14.3',theme:tone}},'/api/models':{data:[{id:'free',name:'Free'}]},'/api/version':{version:'0.14.3'},'/api/v1/chats/':[], '/api/v1/chats/list':[]}
    return r.fulfill({json:data[url]??[]})
  }
  const key=url.slice('/api/v1/cove/'.length)
  if(key==='subscription')return r.fulfill({json:account})
  if(key.startsWith('subscription/')){
    const action=key.split('/')[1]
    if(!account.enabled||r.request().method()!=='POST'||JSON.stringify(r.request().postDataJSON())!=='{}') errors.push('invalid account request')
    actions.push(action)
    Object.assign(account,{connected:false,state:action==='connect'?'connecting':'disconnected',
      verificationUrl:'https://auth.openai.com/codex/device',userCode:'FIXTURE-ONLY'})
    return r.fulfill({json:account})
  }
  if(key.startsWith('providers/')){
    const action=key.split('/')[1],body=r.request().postDataJSON()
    if(body.provider!==pid)errors.push('wrong provider')
    if(action==='delete' && body.confirmDelete!==true)errors.push('missing confirmation')
    posts.push(action)
    if(action==='connect' && !(body.freeConfirmed===true && body.noPaidFallbackConfirmed===true && body.key==='ui-demo'))errors.push('bad onboarding payload')
    connected=['reconnect','connect'].includes(action)
    deleted=action==='delete'
    return r.fulfill({json:{ok:true,connection:pid,total:3}})
  }
  const provider={provider:pid,onboardedAccount:guarded&&!deleted,name:guarded?'Project Google':'Groq',fccProvider:guarded?'google':'groq',configured:connected,freeModels:connected?3:0,readyModels:connected?3:0,deleted,canDelete:!deleted,
    disconnected:!connected,canReconnect:!connected&&!deleted,ready:connected,state:connected?'ready':'unconfigured',
    freeConfirmed:true,providerDocs:'https://console.groq.com/docs/rate-limits',deleteImpact:{profiles:3,combos:2,disabledCombos:1}}
  const extra=['open_router','google','cloudflare','kilo','sambanova','routeway','ollama','lmstudio','llamacpp']
    .map(provider=>({provider,name:provider,configured:false,ready:false,freeModels:0,readyModels:0,
      ...(['ollama','lmstudio','llamacpp'].includes(provider)?{credentialPresent:true,local:true,baseUrl:'http://localhost:8080/v1'}:{}),
      ...(provider==='sambanova'&&pendingRestart?other:{})}))
  if(pendingRestart){
    Object.assign(extra.find(x=>x.provider==='ollama'),{configured:true,localEnabled:true,state:'unverified'})
  }
  for(const [provider,verificationReason] of Object.entries(reasons)){
    extra.push({provider,verificationReason,providerDocs:'https://example.invalid/'+provider,
      configured:false,freeCredentialKind:'fixture',freeCredentialRequirement:'Owner attestation'})
  }
  const rows=blank?extra:[provider,...extra]
  const fixtureModels=blank||!connected?[]:[
    {id:'groq/sample',provider:'groq',ready:true,free:true,model:'fixture-free'},
    {id:'openai_subscription/manual',provider:'openai_subscription',ready:true,free:false,subscription:true,model:'manual-only'},
    {id:'other/private',provider:'other',ready:true,free:false,model:'unapproved-only'}]
  if(key==='quotas/refresh')samples++
  if(samples===5&&key==='quotas/refresh')return r.fulfill({status:503,json:{detail:'Fixture meter refresh failed'}})
  const q={scope:'OpenRouter free model requests for this account',provider:'open_router',label:'OpenRouter',kind:'openrouter',unit:'requests/day',source:'openrouter-get-/api/v1/key',fetchedAt:'2026-12-26T08:00:00+00:00',limit:64,used:samples===2?64:8,remaining:samples===2?0:56,counters:{credit_limit:0},stale:samples===3}
  if(samples>3)Object.assign(q,{kind:'unavailable',limit:null,remaining:null,used:null,detail:'No valid daily counter.'})
  const data={status:{routerReady:true,providerMode:'fixture'},routing:{connections:rows,combos:[],models:fixtureModels},
    providers:{providers:rows,researchProviders:pending},
    quotas:{quotas:[]},'quotas/refresh':{source:'fixture',quotas:[q]},'routing/catalog':{connection:'groq',models:[],items:[],total:0}}
  return r.fulfill({json:data[key]||{}})
 })
 const btn=name=>p.getByRole('button',{name,exact:true})
 try{
  const picker=p.locator('#providerSelect')
  const keyInput=p.locator('#providerKeyInput')
  const route=()=>p.goto(base+'/cove/routing')
  const accountCard=btn('Manage account')
  const noKey=async()=>{
    assert.equal(await keyInput.count(),0)
    assert.equal(await p.locator('#providerAccountInput,#providerNickname').count(),0)
    assert.equal(await btn('Save provider connection').count()+await btn('Test & add account').count(),0)
    assert.equal(await p.evaluate(()=>Object.values(localStorage).concat(Object.values(sessionStorage)).some(x=>x.includes('synthetic-ui-only'))),false)
  }
  blank=true
  await route()
  await picker.waitFor()
  assert.equal(await p.getByText('keys never shown',{exact:true}).count(),0)
  assert.equal(await accountCard.count(),0)
  assert.equal(await btn('Test all free models').count(),0)
  assert.equal(await picker.locator('optgroup').count(),3)
  assert.equal(await picker.locator('option').count(),22) // 10 available + 4 blocked on plan verification + account sign-in + 7 research
  const entry=fs.readFileSync(path.join(site,'index.html'),'utf8').match(/\/_app\/immutable\/entry\/app\.[\w-]+\.js/)?.[0]
  assert.ok(entry&&loaded.has(entry),'Browser booted from a different frontend')
  console.log('Loaded entry',entry)
  const loadedRoutingFiles=[...loaded].filter(url=>fs.readFileSync(path.join(site,url),'utf8').includes('Integration pending (information only)'))
  assert.ok(loadedRoutingFiles.length>0,'Missing compiled candidate provider selector')
  console.log('Loaded selector',loadedRoutingFiles.join(','))
  blank=false
  pendingRestart=true
  await route()
  await p.getByText('Restart required',{exact:true}).waitFor()
  assert.equal(await p.getByText('keys never shown',{exact:true}).count(),3)
  assert.equal(await p.getByText(/loopback: http/).count(),1)
  assert.equal(await p.getByText(/manual-only|unapproved-only/).count(),0)
  await p.getByText(/fixture.free/i).first().waitFor()
  if(guarded) await btn('+ Add Provider').click()
  const supported=await picker.locator('optgroup').first().locator('option').evaluateAll(els=>els.map(e=>e.value))
  assert.deepEqual(supported, ['open_router','google','cloudflare',...(guarded?[]:['groq','sambanova','kilo','routeway','clod','modelscope','nvidia_nim','cohere','ollama','lmstudio','llamacpp'])])
  if(guarded){
    await keyInput.fill('synthetic-ui-only')
    await p.locator('#providerNickname').fill('Temp')
    await p.getByLabel(/I confirm this is a free-tier/).check()
    await btn('Close').click()
    await btn('+ Add Provider').click()
    assert.equal(await p.locator('#providerNickname').inputValue(),'')
    assert.equal(await keyInput.inputValue(),'')
    assert.equal(await p.getByLabel(/I confirm this is a free-tier/).isChecked(),false)
  }else{
    await picker.selectOption('llamacpp')
    await p.getByPlaceholder('http://localhost:8080/v1',{exact:true}).waitFor()
    await picker.selectOption('cloudflare')
    await p.locator('#providerAccountInput').fill('a'.repeat(32))
  }
  await keyInput.fill('synthetic-ui-only')
  if(!guarded){
    for(const [id,reason] of Object.entries(reasons)){
      await picker.selectOption(id)
      await noKey()
      await p.getByText(reason,{exact:true}).waitFor()
      assert.equal(await p.getByRole('link',{name:'Official docs'}).getAttribute('href'),'https://example.invalid/'+id)
      await picker.press('Enter')
      await picker.press('Escape')
      if(id==='clod'){
        await picker.scrollIntoViewIfNeeded()
        await p.screenshot({path:'qa-private/batch-gate-'+tone+width+'.png'})
      }
      await picker.selectOption('cloudflare')
      assert.equal(await p.locator('#providerAccountInput').inputValue(),'')
      assert.equal(await keyInput.inputValue(),'')
      await keyInput.fill('synthetic-ui-only')
    }
    assert.deepEqual(posts,[])
  }
  for(const item of pending){
    await picker.selectOption('research:'+item.name)
    await p.getByText(item.reason,{exact:true}).waitFor()
    await noKey()
    assert.equal(await p.getByRole('link',{name:'Official docs'}).getAttribute('href'),item.url)
    assert.equal(await btn('Connect ChatGPT').count(),0)
    await picker.press('Enter')
  }
  assert.equal(await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1),false)
  if(guarded)await picker.press('Escape')
  await picker.scrollIntoViewIfNeeded()
  await p.screenshot({path:'qa-private/pending-'+tone+width+'.png'})
  await picker.selectOption('auth:chatgpt')
  await noKey()
  await p.getByText(/Subscription relay not enabled/).waitFor()
  assert.equal(await btn('Connect ChatGPT').count(),0)
  await btn('Check connection').click()
  assert.deepEqual(actions,[])
  account.enabled=true
  account.state='disconnected'
  await btn('Check connection').click()
  await btn('Connect ChatGPT').click()
  await btn('Cancel sign-in').waitFor()
  await p.getByText('FIXTURE-ONLY',{exact:true}).waitFor()
  await btn('Cancel sign-in').click()
  await btn('Connect ChatGPT').waitFor()
  assert.equal(await p.getByText('FIXTURE-ONLY',{exact:true}).count(),0)
  await btn('Connect ChatGPT').click()
  await btn('Cancel sign-in').waitFor()
  Object.assign(account,{connected:true,state:'connected'})
  await accountCard.waitFor()
  await picker.selectOption('google')
  assert.equal(await keyInput.inputValue(),'')
  await keyInput.fill('synthetic-ui-only')
  await accountCard.click()
  await noKey()
  assert.equal(await picker.inputValue(),'auth:chatgpt')
  await p.screenshot({path:'qa-private/account-'+tone+width+'.png'})
  const authPanel=p.locator('section').filter({has:picker})
  await authPanel.getByRole('button',{name:'Disconnect',exact:true}).click()
  await picker.selectOption('google')
  await accountCard.click()
  assert.equal(await btn('Confirm disconnect').count(),0)
  await authPanel.getByRole('button',{name:'Disconnect',exact:true}).click()
  await btn('Confirm disconnect').click()
  await accountCard.waitFor({state:'detached'})
  assert.deepEqual(actions,['connect','cancel','connect','disconnect'])
  assert.deepEqual(posts,[])
  pendingRestart=false
  await route()
  await btn('Disconnect').waitFor()
  await p.screenshot({path:'qa-private/overview-'+tone+width+'.png'})
  if(!guarded){
  const options=p.getByLabel('Free provider',{exact:true}).locator('option')
  const values=await options.evaluateAll(els=>els.map(el=>el.value))
  for(const name of ['groq','sambanova','routeway','kilo']) assert.ok(values.includes(name),name)
  await p.getByLabel('Free provider',{exact:true}).selectOption('kilo')
  await p.getByText(/No paid balance/).first().waitFor()
  await p.locator('#providerKeyInput').fill('synthetic-ui-only')
  await p.getByLabel('Free provider',{exact:true}).selectOption('groq')
  assert.equal(await p.locator('#providerKeyInput').inputValue(),'')
  }
  assert.equal(await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1),false)
  await btn('Disconnect').click()
  await btn('Reconnect').click()
  await btn('Disconnect').waitFor()
  await btn('Delete').click()
  await p.getByText(/3 saved models/).waitFor()
  await btn('Cancel').click()
  assert.deepEqual(posts,['disconnect','reconnect'])
  await btn('Delete').click()
  await p.getByText('Provider reconnected.',{exact:true}).waitFor({state:'hidden'})
  assert.equal(await p.getByText('undefined ready',{exact:true}).count(),0)
  await p.screenshot({path:'qa-private/delete-'+tone+width+'.png',fullPage:true})
  await btn('Confirm permanent delete').click()
  await btn('Confirm permanent delete').waitFor({state:'detached'})
  await btn('Delete').waitFor({state:'detached'})
  assert.deepEqual(posts,['disconnect','reconnect','delete'])
  assert.equal(await btn('Reconnect').count(),0)
  assert.equal(await p.getByText('keys never shown',{exact:true}).count(),0)
  assert.equal(await btn('Test all free models').count(),0)
  if(!guarded){
    await p.getByLabel('Free provider',{exact:true}).selectOption('groq')
    await p.locator('#providerKeyInput').fill('ui-demo')
    const save=btn('Save provider connection')
    assert.equal(await save.isEnabled(),false)
    await p.getByLabel(/I confirm this is a free-tier/).check()
    await p.getByLabel(/No paid balance/).check()
    await save.click()
    await btn('Disconnect').waitFor()
    assert.equal(await p.locator('#providerKeyInput').inputValue(),'')
    assert.deepEqual(posts,['disconnect','reconnect','delete','connect'])
  }
  await p.goto(base+'/cove/quotas')
  await p.getByText('56 left',{exact:true}).waitFor()
  await p.getByText('OpenRouter free model requests for this account',{exact:true}).waitFor()
  await p.getByText('Daily reset time unavailable',{exact:true}).waitFor()
  await p.getByText(/8 used of 64 requests\/day/).waitFor()
  await btn('Refresh direct meters').click()
  await p.getByText('0 left',{exact:true}).waitFor()
  await p.screenshot({path:'qa-private/quota-'+tone+width+'.png',fullPage:true})
  await btn('Refresh direct meters').click()
  await p.getByText(/Stale snapshot/).waitFor()
  await btn('Refresh direct meters').click()
  await p.getByText(/No valid daily counter/).waitFor()
  assert.equal(await p.getByText('56 left',{exact:true}).count(),0)
  assert.equal(await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1),false)
  await btn('Refresh direct meters').click()
  await p.getByText(/No valid daily counter/).waitFor({state:'detached'})
  assert.equal(await p.getByText('0 left',{exact:true}).count(),0)
  user.role='user'
  await route()
  await p.getByText(/Connecting or disconnecting shared provider credentials/).waitFor()
  await noKey()
  assert.equal(await btn('Delete').count()+await accountCard.count(),0)
  assert.deepEqual(errors,[])
  console.log(width,tone,guarded?'managed':'direct','passed')
  await p.close()
 }catch(e){console.log(p.url(),(await p.locator('body').innerText()).slice(0,420));await p.screenshot({path:'qa-private/ui-error.png'});throw e}
 }
 }finally{await browser.close()}
}
main().catch(e=>{console.error(e.message.slice(0,480),e.stack?.slice(-145));process.exitCode=1})
