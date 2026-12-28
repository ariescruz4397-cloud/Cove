const {chromium}=require(process.env.PLAYWRIGHT_PATH || 'playwright-core')
const assert=require('node:assert/strict'),fs=require('fs'),path=require('path')
let base='https://192.168.100.92:8445'
const local=process.env.COVE_LOOPBACK==='1'
const site=path.resolve(process.env.COVE_STATIC || 'qa-private/project-ui')
const managed=process.env.COVE_MANAGED_FIXTURE ? JSON.parse(fs.readFileSync(process.env.COVE_MANAGED_FIXTURE,'utf8')) : null
const appPrefix='/api/v1/cove/managed-app/'
function resource(url){
 const token=url.split('/')[5]
 const item=managed[url.slice(appPrefix.length+44)]
 assert(item,'Unexpected managed asset')
 const headers={...item.headers}
 headers['content-security-policy']=headers['content-security-policy'].replaceAll('https://192.168.100.92:8445',base).replaceAll('x'.repeat(43),token)
 return {headers,body:Buffer.from(item.body,'base64')}
}
async function main(){
 fs.mkdirSync('qa-private',{recursive:true})
 const browser=await chromium.launch({channel:process.env.COVE_BROWSER || 'msedge',chromiumSandbox:true})
 const server=local?require('node:http').createServer({requestTimeout:3000}):null
 let handler
 try{
 if(server){
  server.on('request',async(req,res)=>{
   try{
    if(managed && req.method==='GET' && req.url.startsWith(appPrefix) && req.headers.host===new URL(base).host){
      const url=new URL(req.url,base).pathname
      if(url.endsWith('/')){
       assert.equal(req.headers['sec-fetch-dest'],'iframe')
       assert.equal(req.headers['sec-fetch-site'],'same-origin')
      }else assert.equal(req.headers.origin,'null')
      const {headers,body}=resource(url)
      res.writeHead(200,headers);res.end(body);return
    }
    if(req.headers.origin!==base || req.headers.host!==new URL(base).host ||
      !/^\/api\/v1\/cove\/projects\/fixture_code\/(host-diagnostics|deployment\/(approve|cancel|review|session))$/.test(req.url) ||
      !['PUT','POST'].includes(req.method) || !handler)throw Error('invalid request')
    let body=''
    for await(const chunk of req){body+=chunk;if(body.length>2048)throw Error('too long')}
    const out=handler(req.url,req.method,JSON.parse(body),req.headers)
    res.writeHead(out.status||200,{'Content-Type':'application/json'});res.end(JSON.stringify(out.json))
   }catch(e){console.error(e.message);res.writeHead(403);res.end()}
  })
  await new Promise((ok,fail)=>server.once('error',fail).listen(0,'127.0.0.1',ok))
  base='http://127.0.0.1:'+server.address().port
 }
 for(const width of [375,1300])for(const tone of ['light','dark'])for(const role of ['admin','user']){
 const pid='fixture_code', model='cove:model:fixture/qa',errors=[],loaded=new Set(),ops=[];
 const plan={summary:'Private dashboard <b>literal</b>',runtime:'python-fastapi',hostDiagnostics:true,
  build:['fixture build'],start:'fixture start',healthPath:'/health',testEvidence:'Synthetic only'};
 const chat={id:pid,mode:'code',title:'Fixture Pulse',engine:'codex',profile:model,hostDiagnosticsEnabled:false,files:[],messages:['official-cli','cc-clone'].map((executionMode,i)=>({id:'msg'+i,role:'assistant',content:'Fixture '+i,engine:'claude',executionMode})),checkpoints:[{rev:'abcd1234'}]};
 const record={projectId:pid,digest:'b'.repeat(64),requestId:'c'.repeat(32),revision:'abcd1234',fileCount:2,bytes:1234,plan,
  files:['cove-deploy.json','main.py'].map(name=>({name,size:617,sha256:'e'.repeat(64)}))};
 let reject=false, sessions=0, submitted=[]
 let testOnly={status:'idle'},testOps=[],blocked=false
 const testDecision={mode:'test-build',requestId:'f'.repeat(32),digest:'d'.repeat(64)}
 const worker={status:'idle',available:!!managed}
 const response=()=>({json:{review:chat.deploymentReview,managed:worker}})
 const p=await browser.newPage({viewport:{width,height:width>600?870:820},colorScheme:tone,serviceWorkers:'block'})
 p.setDefaultTimeout(7000)
 p.on('pageerror',e=>{errors.push(e.message);console.log(e.message.slice(0,120))})
 await p.routeWebSocket('**/*',ws=>{})
 await p.addInitScript(t=>{if(window.top===window){localStorage.theme=t;void 0}},tone)
 const user={id:'test',role,name:'Tester',email:'tester@example.invalid',permissions:{features:{},chat:{},workspace:{}}}
 function mutate(key,method,data,headers){
   const action=key.split('/').at(-1)
   ops.push(action)
   // Playwright intercepts before Chrome adds Sec-Fetch-Site. Check the
   // final transport separately and never manufacture a header for this test.
   if(headers.origin!==base || !headers['content-type']?.startsWith('application/json') ||
      ((local || 'sec-fetch-site' in headers) && headers['sec-fetch-site']!=='same-origin'))errors.push('unexpected origin, content type or fetch metadata')
   if(action==='host-diagnostics'){
    assert.equal(method,'PUT');chat.hostDiagnosticsEnabled=data.enabled
    return ({json:{chat}})
   }
   assert.equal(method,'POST')
   if(action==='session'){
    assert.equal(worker.status,'published');assert.deepEqual(data,{})
    return {json:{url:appPrefix+(++sessions===1?'x':'y').repeat(43)+'/',expiresIn:600,sandbox:'allow-scripts'}}
   }
   if(action==='review'){
    assert.deepEqual(data,{})
    if(!chat.deploymentReview || chat.deploymentReview.status==='cancelled')chat.deploymentReview={...record,status:'pending-review'}
   }else{
    assert.deepEqual(data,{requestId:record.requestId,digest:record.digest,...(managed&&action==='approve'?{managed:true}:{})})
    if(reject)return ({status:422,json:{detail:'Project changed. Review again.'}})
    if(managed) Object.assign(worker,{status:action==='approve'?'published':'stopped',requestId:record.requestId,health:200})
    chat.deploymentReview.status=action==='approve'?'approved-awaiting-deployer':'cancelled'
   }
   return response()
 }
 handler=mutate
 await p.route('**/*',async r=>{
  const u=new URL(r.request().url())
  if((r.request().postData()||'').includes('synthetic-ui-only')||u.href.includes('synthetic-ui-only'))errors.push('form residue in request')
  if(u.origin===base&&u.pathname.endsWith('.js'))loaded.add(u.pathname)
  if(u.origin!==base)return r.abort()
  const url=u.pathname
  if(managed && url.startsWith(appPrefix))return local?r.continue():r.fulfill(resource(url))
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
  if(key==='status')return r.fulfill({json:{providerMode:'fixture',engines:{claude:{available:true,allowedProfiles:[model]},codex:{available:true,allowedProfiles:[model]}}}})
  if(key==='chats')return r.fulfill({json:{chats:[chat]}})
  if(key==='build')return r.fulfill({json:{chat,chats:[chat]}})
  if(key==='routing')return r.fulfill({json:{freeOnly:true,routes:{[model]:{}},models:[{id:'fixture/qa',profile:model,ready:true,free:true,code:true}],combos:[],providers:[]}})
  if(key==='code/send'){
   submitted.push(r.request().postDataJSON())
   return r.fulfill({json:{chat}})
  }
  if(key.startsWith('projects/'+pid+'/test-build/')){
    assert.equal(role,'admin')
    const req=r.request(), op=key.split('/').at(-1)
    if(op==='status'){
      assert.equal(req.method(),'GET')
      if(testOnly.status==='building')testOnly={...testOnly,status:'passed',message:'Temporary output removed.',results:['pytest: 2 passed','Vite build · exit 0']}
    }else{
      assert.equal(req.method(),'POST')
      assert.deepEqual(req.postDataJSON(),op==='review'?{}:testDecision)
      testOps.push(op)
      if(op==='review')testOnly={...testDecision,projectId:pid,revision:record.revision,bytes:1234,fileCount:2,runtime:'python-fastapi + Vite',
        steps:['Install offline wheels and run pytest -q backend/tests.'],status:blocked?'blocked':'pending-review',
        message:blocked?'Pin vite 6.4.6 and save again.':'Ready for one isolated run.'}
      else if(op==='approve')testOnly.status='building'
      else {assert.equal(op,'cancel');testOnly.status='cancelled'}
    }
    return r.fulfill({json:{check:testOnly}})
  }
  if(key==='projects/'+pid+'/deployment/status')return r.fulfill({json:{managed:worker}})
  if(key.startsWith('projects/'+pid+'/')){
   if(local)return r.continue()
   const req=r.request()
   return r.fulfill(mutate(key,req.method(),req.postDataJSON(),await req.allHeaders()))
  }
  if(r.request().method()!=='GET')errors.push(key)
  return r.fulfill({json:{}})
 })
 const btn=(name)=>p.getByRole('button',{name,exact:true})
 const dialog=p.getByRole('dialog',{name:'Deployment review'})
 const shot=stage=>p.screenshot({path:'qa-private/project-'+(local?'loopback-':'')+stage+'-'+width+'-'+tone+'.png'})
 const confirm=ok=>p.once('dialog',d=>ok?d.accept():d.dismiss())
 const load=async()=>{await p.goto(base+'/?coveEngine=codex&coveProject='+pid);await p.locator('#project-select').waitFor()}
 try{
 await load()
 const cloneOption=p.locator('select[aria-label="Project engine"] option[value="claude"]')
 assert.equal(await cloneOption.textContent(),'Claude Code (cc-clone)')
 assert.equal(await cloneOption.isDisabled(),false)
 await p.locator('.message-label').filter({hasText:'Claude Code (official CLI)'}).first().waitFor({timeout:5000})
 await p.locator('.message-label').filter({hasText:'Claude Code (cc-clone)'}).first().waitFor({timeout:5000})
 const picker=p.locator('select[aria-label="Project engine"]')
 const composer=p.getByRole('textbox',{name:'Code request'})
 await composer.fill('Create hello.txt')
 await picker.selectOption('claude',{timeout:6000})
 assert.equal(await composer.inputValue(),'Create hello.txt')
 if(role==='admin'){
  await p.getByText('Host diagnostics unavailable in cc-clone',{exact:true}).waitFor({timeout:5000})
  assert.equal(await btn('Allow host diagnostics').count(),0)
  await shot('clone')
  const reviewButton=btn('Review deployment')
  await reviewButton.click({trial:true,timeout:4500})
  assert(await reviewButton.evaluate(el=>{const r=el.getBoundingClientRect();return el.contains(document.elementFromPoint(r.left+r.width/2,r.top+r.height/2))}))
 }
 const sent=p.waitForResponse(res=>res.url().endsWith('/code/send'),{timeout:8000})
 await btn('Send to Claude Code (cc-clone)').click({timeout:6000})
 await sent
 assert.equal(submitted.length,1)
 assert.deepEqual([submitted[0].engine,submitted[0].profile,submitted[0].id,submitted[0].text],['claude',model,pid,'Create hello.txt'])
 await load()
 await picker.selectOption('codex')
 assert.equal(await picker.inputValue(),'codex')
 const review=btn('Review deployment')
 if(role!=='admin'){
  assert.equal(await btn('Test / build · MacNAS').count(),0)
  assert.equal(await review.count(),0);assert.equal(await btn('Allow host diagnostics').count(),0)
 }else{
  await review.waitFor();assert.equal(await review.count(),1)
  const testButton=btn('Test / build · MacNAS')
  const modal=p.getByRole('dialog',{name:'Test / build only · MacNAS'})
  const code=p.getByRole('textbox',{name:'Code request'})
  await testButton.click()
  await modal.getByText(/abcd1234/).waitFor()
  await shot('test-review')
  await btn('Cancel test').click()
  await modal.getByText('cancelled',{exact:true}).waitFor()
  await modal.getByRole('button',{name:'Close'}).click()
  for(const phrase of ['run test here','run tests','run the tests here','test this project']){
    blocked=phrase==='run test here'
    await code.fill(phrase)
    if(phrase==='run tests')await code.press('Control+Enter')
    else await btn('Review MacNAS test and build').click()
    if(blocked){
      await modal.getByText(/Pin vite 6.4.6/).waitFor()
      assert.equal(await btn('Approve test / build once').count(),0)
    }else{
      await btn('Approve test / build once').waitFor()
      if(phrase==='test this project'){
        await btn('Approve test / build once').click()
        await modal.getByText(/Vite build · exit 0/).waitFor()
        await shot('test-result')
      }
    }
    await modal.getByRole('button',{name:'Close'}).click()
  }
  assert.deepEqual(testOps,['review','cancel','review','review','review','review','approve'])
  assert.equal(ops.length,0)
  await code.fill('Fix the tests and explain your changes')
  assert.equal(await btn('Review MacNAS test and build').count(),0)
  await code.fill('')
  confirm(false);await btn('Allow host diagnostics').click();assert.equal(ops.length,0)
  confirm(true);await btn('Allow host diagnostics').click()
  await btn('Turn off host diagnostics').click();await btn('Allow host diagnostics').waitFor()
  await review.click();await dialog.waitFor()
  assert.equal(await dialog.locator('b').count(),0)
  if(managed){
   confirm(true);await btn('Approve & deploy').click()
   const open=btn('Open managed app');await open.waitFor()
   assert.equal(await open.count(),1)
   await open.click()
   const view=p.getByRole('dialog',{name:'Private preview'})
   const frame=view.frameLocator('iframe')
   for(const token of ['x','y']){
     await view.locator('iframe[src*="'+token.repeat(43)+'"]').waitFor()
     await frame.getByText('QA verified 7',{exact:true}).waitFor()
     assert.equal(await frame.locator('main').evaluate(()=>{
       if(window.origin!=='null')return false
       try{void parent.document;return false}catch{}
       try{void localStorage;return false}catch{}
       return true
     }),true)
     if(token==='x'){await shot('managed');await view.getByRole('button',{name:'Restart'}).click()}
   }
   assert.equal(sessions,2)
   await view.getByRole('button',{name:'Close'}).click()
   await review.click();await btn('Cancel request').click()
   await dialog.getByText(/Deployment request cancelled/).waitFor()
   assert.deepEqual(ops,['host-diagnostics','host-diagnostics','review','approve','session','session','review','cancel'])
  }else{
  assert.equal(await btn('Approve handoff').count(),1)
  assert(await dialog.evaluate(d=>d.matches(':modal')&&d.scrollWidth<=d.clientWidth+1))
  await btn('Approve handoff').scrollIntoViewIfNeeded()
  assert(await btn('Approve handoff').evaluate(b=>{
    const box=b.getBoundingClientRect(), parent=b.closest('dialog').getBoundingClientRect()
    return box.bottom<=parent.bottom && box.right<=parent.right && box.top>=parent.top
  }))
  await shot('review')
  await dialog.locator('summary').click()
  assert((await dialog.innerText()).includes('main.py'))
  assert(await dialog.evaluate(d=>d.scrollWidth<=d.clientWidth+1))
  confirm(false);await btn('Approve handoff').click();assert(!ops.includes('approve'))
  confirm(true);await btn('Approve handoff').click()
  await dialog.getByText(/Approved · awaiting/).waitFor()
  assert.equal(await btn('Approve handoff').count(),0)
  await dialog.evaluate(d=>d.scrollTop=0)
  await shot('approved')
  await dialog.getByRole('button',{name:'Close'}).click()
  await review.click();await btn('Cancel request').click()
  await dialog.getByText(/Deployment request cancelled/).waitFor()
  await p.keyboard.press('Escape');await dialog.waitFor({state:'detached'})
  reject=true;await review.click();confirm(true);await btn('Approve handoff').click()
  await dialog.getByRole('alert').waitFor()
  assert.equal(await btn('Approve handoff').count(),0)
  await p.keyboard.press('Escape');await dialog.waitFor({state:'detached'})
  chat.busy=true;await load();await review.waitFor()
  assert(await review.isDisabled());assert(await btn('Allow host diagnostics').isDisabled())
  assert.deepEqual(ops,['host-diagnostics','host-diagnostics','review','approve','review','cancel','review','approve'])
  }
 }
 assert.deepEqual(errors,[])
 console.log('PASS',width,tone,role,[...loaded].filter(x=>x.includes('/entry/app.')))
 }catch(e){await shot('error');console.error((await p.locator('body').innerText()).slice(0,470),errors,ops);throw e}
 finally{handler=null;await p.close()}
 }
 }finally{if(server){server.closeAllConnections();await new Promise(ok=>server.close(ok));console.log('Loopback fixture closed')}await browser.close()}
}
main().catch(e=>{console.error(e);process.exitCode=1})
