/* Real destination.html fixture: /atlas (5), /atlas-empty, /atlas-occupied
   (+Manhattan), /atlas-100 (one city), /atlas-500 (ten worldwide cities),
   /atlas-cities (500 unique nearby centres). No database or provider credentials. */
const assert=require('node:assert/strict'), fs=require('node:fs'), path=require('node:path');
const {createHash}=require('node:crypto');
const {chromium,webkit}=require(process.env.PLAYWRIGHT_PATH||'playwright');
const base=process.env.BASE_URL, evidence=process.env.EVIDENCE_DIR;
assert(['127.0.0.1','localhost'].includes(new URL(base).hostname));
fs.mkdirSync(evidence,{recursive:true});
const hash=b=>createHash('sha256').update(b).digest('hex');
const candidate=hash(fs.readFileSync(path.resolve(__dirname,'../../app/static/atlas.js')));
const click=(p,sel)=>p.locator(sel).click();
const settle=p=>p.waitForTimeout(120);
async function layout(p){
 const state=await p.evaluate(()=>{
  const c=document.querySelector('canvas'), b=c.getBoundingClientRect(), rad=Math.PI/180;
  const lam=+c.dataset.lam*rad, phi=+c.dataset.phi*rad, r=Math.min(b.width,b.height)*.4*+c.dataset.zoom;
  const rows=[...document.querySelectorAll('[data-atlas-marker]')].map(m=>{
   const lo=+m.dataset.lon*rad,la=+m.dataset.lat*rad;
   const ax=b.width/2+r*Math.cos(la)*Math.sin(lo-lam), ay=b.height/2-r*(Math.cos(phi)*Math.sin(la)-Math.sin(phi)*Math.cos(la)*Math.cos(lo-lam));
   const front=Math.sin(phi)*Math.sin(la)+Math.cos(phi)*Math.cos(la)*Math.cos(lo-lam)>0;
   const q=m.getBoundingClientRect();
   return {name:m.dataset.name,city:m.dataset.city,hidden:m.hidden,ax,ay,front,x:(q.left+q.right)/2-b.left,y:(q.top+q.bottom)/2-b.top,count:+m.innerText||1,w:q.width,h:q.height};
  });
  return {rows,expected:rows.filter(m=>m.front&&m.ax>=0&&m.ax<=b.width&&m.ay>=0&&m.ay<=b.height).length,tethers:window.tethers||0,overflow:document.documentElement.scrollWidth>innerWidth};
 });
 const shown=state.rows.filter(m=>!m.hidden);
 assert.equal(shown.reduce((n,m)=>n+m.count,0),state.expected,'Every projected visible bag counted exactly once');
 for(const m of shown){
  assert(Math.hypot(m.x-m.ax,m.y-m.ay)<.15,JSON.stringify({displaced:m}));
  assert.equal(m.w,44);assert.equal(m.h,44);
  for(const n of shown.filter(x=>x!==m)) assert(Math.abs(n.x-m.x)>=44||Math.abs(n.y-m.y)>=44,'non-overlapping touch targets');
 }
 assert.equal(state.tethers,0,'no geographic tether paint');assert.equal(state.overflow,false);
 return {expected:state.expected,shown};
}
(async()=>{
 const results=[];
 for(const engine of (process.env.ENGINES||'chromium,webkit').split(',')){
  const browser=await ({chromium,webkit}[engine]).launch({headless:true,...(engine==='webkit'?{executablePath:process.env.WEBKIT_EXECUTABLE}:{})});
  try{for(const width of [390,1440]){
   const context=await browser.newContext({viewport:{width,height:844},hasTouch:width===390,reducedMotion:'reduce'});
   await context.addInitScript(()=>{
    const p=CanvasRenderingContext2D.prototype,clear=p.clearRect,stroke=p.stroke;
    p.clearRect=function(...a){if(this.canvas.matches('.atlas-globe'))window.tethers=0;return clear.apply(this,a);};
    p.stroke=function(...a){if(this.canvas.matches('.atlas-globe')&&this.strokeStyle==='#999999'&&Math.abs(this.lineWidth-.65)<.001)window.tethers++;return stroke.apply(this,a);};
   });
   const p=await context.newPage(),errors=[],bad=[],foreign=[];
   p.on('pageerror',e=>errors.push(e.message));p.on('console',m=>{if(m.type()==='error')errors.push(m.text());});
   p.on('response',r=>{if(r.status()>=400)bad.push([r.status(),r.url()]);});
   p.on('request',r=>{if(new URL(r.url()).origin!==new URL(base).origin)foreign.push(r.url());});
   async function load(route='/atlas'){
    const loaded=p.waitForResponse(r=>new URL(r.url()).pathname==='/static/atlas.js');
    assert.equal((await p.goto(base+route)).status(),200);
    assert.equal(hash(await(await loaded).body()),candidate);
    await p.waitForFunction(()=>+document.querySelector('canvas').dataset.land>0);await settle(p);
   }
   await load();let state=await layout(p);assert.equal(state.shown.length,3);assert.equal(state.expected,5);
   const cluster=p.locator('[data-atlas-marker].is-cluster:not([hidden])');
   if(width===390)await cluster.tap();else await cluster.click();
   assert(await p.locator('#atlas-sample').isVisible());
   assert.equal(await p.locator('[data-sample-picker] option').count(),3);
   await p.locator('[data-sample-picker]').focus();
   await p.locator('[data-sample-picker]').selectOption('1');
   assert(await p.locator('[data-sample-picker]').evaluate(el=>el===document.activeElement),'picker focus survives selection');
   assert((await p.locator('[data-sample-name]').innerText()).includes('Venom'));
   await p.locator('[data-sample-next]').focus();await p.keyboard.press('Enter');assert((await p.locator('[data-sample-name]').innerText()).includes('New York fixture'));
   assert(await p.locator('[data-sample-next]').evaluate(el=>el===document.activeElement),'pager focus survives selection');
   await p.keyboard.press('Escape');assert(await p.locator('#atlas-sample').isHidden());
   assert(await cluster.evaluate(el=>el===document.activeElement));
   await p.keyboard.press('Enter');assert(await p.locator('#atlas-sample').isVisible());await click(p,'[data-sample-close]');
   await p.mouse.move(5,5);await cluster.hover();assert(await p.locator('#atlas-sample').isVisible());
   await p.mouse.move(5,5);await p.waitForTimeout(230);assert(await p.locator('#atlas-sample').isHidden());
   await p.screenshot({path:path.join(evidence,`${engine}-${width}-overview.png`)});
   await cluster.click();await click(p,'[data-sample-zoom]');await settle(p);
   state=await layout(p);assert(state.shown.length>=2);assert(state.shown.some(m=>m.city==='Brooklyn'&&m.count===2));assert(state.shown.some(m=>m.city==='New York'&&m.count===1));
   await click(p,'[data-atlas-reset]');await settle(p);assert.equal((await layout(p)).shown.length,3);
   // Global navigation reaches every record, including the far hemisphere.
   const names=new Set();for(let i=0;i<5;i++){await click(p,'[data-atlas-next]');await settle(p);names.add(await p.locator('[data-sample-name]').innerText());}
   assert.equal(names.size,5);
   await load('/atlas-100');state=await layout(p);assert.equal(state.shown.length,1);assert.equal(state.shown[0].count,100);
   await p.locator('[data-atlas-marker]:not([hidden])').click();assert.equal(await p.locator('[data-sample-picker] option').count(),100);
   await p.locator('[data-sample-picker]').selectOption('99');assert((await p.locator('[data-sample-name]').innerText()).includes('Bag 100'));
   await click(p,'[data-sample-next]');assert.equal(await p.locator('[data-sample-picker]').inputValue(),'0');
   assert(await p.locator('[data-sample-zoom]').isHidden(),'same-city bags stay grouped');
   await click(p,'[data-sample-close]');
   await load('/atlas-500');const overview500=await layout(p);assert(overview500.shown.length>=3&&overview500.shown.length<=10);assert(overview500.expected>100);
   await p.screenshot({path:path.join(evidence,`${engine}-${width}-500.png`)});
   await click(p,'[data-atlas-nyc]');await settle(p);await p.waitForFunction(()=>document.querySelector('canvas').dataset.detail==='ready');
   const nyc500=await layout(p);assert.equal(nyc500.shown.length,3);assert(nyc500.shown.every(m=>m.count===50));
   await p.screenshot({path:path.join(evidence,`${engine}-${width}-500-nyc.png`)});
   // Real drag, zoom controls and keyboard navigation remain available.
   const canvas=p.locator('canvas');await canvas.focus();await p.keyboard.press('ArrowRight');await settle(p);await layout(p);
   await click(p,'[data-atlas-reset]');await settle(p);
   const box=await canvas.boundingBox();await p.mouse.move(box.x+box.width/2,box.y+box.height/2);await p.mouse.down();await p.mouse.move(box.x+box.width/2+80,box.y+box.height/2+25,{steps:10});await p.mouse.up();await settle(p);await layout(p);
   await click(p,'[data-atlas-zoom="in"]');await settle(p);await layout(p);
   await load('/atlas-cities');const start=performance.now();await click(p,'[data-atlas-zoom="in"]');await settle(p);const dense=await layout(p);const elapsed=performance.now()-start;
   assert(dense.shown.length<100,'500 nearby cities stay compact');assert(elapsed<2000,'interaction remains responsive');
   await load('/atlas-empty');assert.equal((await layout(p)).shown.length,0);await click(p,'[data-atlas-zoom="in"]');await click(p,'[data-atlas-reset]');
   assert.equal(await p.locator('[data-atlas-next]').count(),0);
   assert.deepEqual(errors,[]);assert.deepEqual(bad,[]);assert.deepEqual(foreign,[]);
   results.push({engine,width,overview500,nyc500,denseClusters:dense.shown.length,denseInteractionMs:elapsed,loaded:candidate,errors,bad,foreign});
   fs.writeFileSync(path.join(evidence,'results.json'),JSON.stringify(results,null,2));
   await context.close();console.log('PASS',engine,width);
  }}finally{await browser.close();}
 }
})().catch(e=>{console.error(e);process.exitCode=1;});
