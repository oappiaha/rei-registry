/* Actual touch/hover regression for the cassette row. Loopback fixtures only; real published clips required.
   PLAYWRIGHT_PATH / CHROMIUM_EXECUTABLE / WEBKIT_EXECUTABLE select installed engines.
   BASE_URL and optional EVIDENCE_DIR. No customer/provider writes. */
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const {chromium,webkit}=require(process.env.PLAYWRIGHT_PATH||'playwright');
const base=process.env.BASE_URL,dir=process.env.EVIDENCE_DIR;
assert(base&&['127.0.0.1','localhost','[::1]'].includes(new URL(base).hostname),'loopback fixture required');
if(dir)fs.mkdirSync(dir,{recursive:true});
const results=[];
async function run(name,engine,exe){
 const browser=await engine.launch({headless:true,...(exe?{executablePath:exe}:{})});
 try{for(const [width,touch] of [[320,true],[390,true],[1440,false]]){
  const context=await browser.newContext({viewport:{width,height:844},hasTouch:touch,isMobile:touch});
  await context.addInitScript(()=>localStorage.setItem('rei-guide:tv-v1','dismissed'));
  const p=await context.newPage(),errors=[];p.on('pageerror',e=>errors.push(e.message));p.on('console',m=>{if(m.type()==='error')errors.push(m.text())});
  p.setDefaultTimeout(8000);p.setDefaultNavigationTimeout(10000);
  const label=`${name}-${width}-${touch?'touch':'mouse'}`;
  try{
   console.log('START',label);
   await p.goto(base+'/tv',{waitUntil:'domcontentloaded'});
   await p.waitForFunction(()=>document.querySelector('[data-rtv]')?.dataset.ready==='1');console.log('READY',label);
   const tape=p.locator('#rtv-stack .rtv-tape').nth(1);
   await tape.scrollIntoViewIfNeeded();
   const transform=()=>tape.evaluate(el=>{const m=new DOMMatrix(getComputedStyle(el).transform);return {x:m.e,y:m.f,hover:el.matches(':hover'),fine:matchMedia('(hover:hover) and (pointer:fine)').matches}});
   const before=await transform();assert(Math.abs(before.y)<.1,'resting tape has no translation');
   if(touch){
    await tape.tap();await p.waitForTimeout(550);
    const after=await transform();assert(!after.fine,'touch does not enable fine hover');assert(Math.abs(after.x)<.1&&Math.abs(after.y)<.1,'tap retains resting transform, even with compatibility hover');
    assert(await tape.getAttribute('aria-pressed')==='true','tap selects actual tape');
    await p.waitForFunction(()=>{const v=document.querySelector('#rtv-video');return !v.paused&&v.currentTime>.2});
    const seqPos=()=>p.evaluate(()=>document.querySelector('[data-rtv]').__rtv.S.seq.pos);
    const first=await seqPos();await p.locator('#rtv-sqskip').click();assert.equal(await seqPos(),first+1,'Skip advances one person');
    await p.locator('#rtv-sqback').click();assert.equal(await seqPos(),first,'Back returns to first answer');
    await p.locator('#rtv-stack').scrollIntoViewIfNeeded();await p.locator('#rtv-stack').evaluate(el=>el.scrollBy({left:180,behavior:'instant'}));await p.waitForTimeout(350);
    assert(Math.abs((await transform()).y)<.1,'horizontal scroll does not move tape vertically');
    await p.locator('#rtv-tbar .live').click();await p.waitForTimeout(500);assert(await tape.getAttribute('aria-pressed')==='false','LIVE returns tape');
    const nav=await p.locator('.registry-nav').boundingBox();assert(Math.abs(nav.y+nav.height-844)<1,'bottom tabs stay anchored while scrolling');
    await p.locator('.registry-nav a[href="/atlas"]').tap();await p.waitForURL(u=>u.pathname==='/atlas');await p.goBack();await p.waitForURL(u=>u.pathname==='/tv');await p.waitForTimeout(500);
    assert(await p.locator('.registry-nav').isVisible(),'tabs visible after Atlas/Back');
   }else{
    await tape.hover();await p.waitForTimeout(450);const hover=await transform();assert(hover.fine&&Math.abs(hover.y+3)<.1,'desktop hover retains3px lift');
    await p.mouse.move(0,0);await p.waitForTimeout(450);assert(Math.abs((await transform()).y)<.1,'desktop hover clears');
   }
   assert.deepEqual(errors,[],'no console/runtime errors');results.push({label,ok:true,before,after:await transform()});
  }catch(e){results.push({label,ok:false,error:e.message,errors});}finally{
   console.log('RESULT',JSON.stringify(results.at(-1)));
   if(dir)fs.writeFileSync(path.join(dir,'results.json'),JSON.stringify(results,null,2));
   await context.close();
  }
 }}finally{await browser.close();}
}
(async()=>{await run('chromium',chromium,process.env.CHROMIUM_EXECUTABLE);await run('webkit',webkit,process.env.WEBKIT_EXECUTABLE);if(dir)fs.writeFileSync(path.join(dir,'results.json'),JSON.stringify(results,null,2));console.log(JSON.stringify(results,null,2));if(results.some(x=>!x.ok))process.exitCode=1;})().catch(e=>{console.error(e);process.exitCode=1});
