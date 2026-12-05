/* Real rendered Atlas; requires the fixture routes documented in atlas-placement.cjs.
   LIVE=1 omits synthetic routes/failures. Only reads public production pages/assets.
   Uses native Chromium multi-touch input; WebKit exercises PointerEvent pinch handling.
   This is browser simulation, not a physical-device claim. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium, webkit} = require(process.env.PLAYWRIGHT_PATH || 'playwright');
const base = process.env.BASE_URL, evidence = process.env.EVIDENCE_DIR;
assert(base); if (evidence) fs.mkdirSync(evidence, {recursive:true});
const camera = p => p.locator('canvas').evaluate(e => ({lam:+e.dataset.lam,phi:+e.dataset.phi,zoom:+e.dataset.zoom,labels:JSON.parse(e.dataset.labels||'[]')}));
const settled = p => p.waitForTimeout(520);
async function locate(p) {
  await p.getByRole('button',{name:'explore New York City'}).click();
  await p.waitForFunction(()=>document.querySelector('canvas').dataset.detail==='ready'); await settled(p);
}
// Independent inverse orthographic calculation: verify the geographic point under input.
async function at(p,x,y) {
  const v=await camera(p), b=await p.locator('canvas').boundingBox(), rad=Math.PI/180;
  const r=Math.min(b.width,b.height)*.4*v.zoom, nx=(x-b.x-b.width/2)/r, ny=-(y-b.y-b.height/2)/r;
  const z=Math.sqrt(1-nx*nx-ny*ny), lat=v.phi*rad;
  return [v.lam+Math.atan2(nx,z*Math.cos(lat)-ny*Math.sin(lat))/rad, Math.asin(z*Math.sin(lat)+ny*Math.cos(lat))/rad];
}
async function screen(p, name) { if(evidence) await p.screenshot({path:path.join(evidence,name+'.png')}); }
(async()=>{
  const results=[];
  for(const engine of ['chromium','webkit']){
    const browser=await ({chromium,webkit}[engine]).launch({headless:true,...(engine==='webkit'&&process.env.WEBKIT_EXECUTABLE?{executablePath:process.env.WEBKIT_EXECUTABLE}:{})});
    try{for(const width of [390,1440]){
      const context=await browser.newContext({viewport:{width,height:844},hasTouch:width===390,deviceScaleFactor:width===390?3:1});
      try{
        const p=await context.newPage(), errors=[], details=[];
        p.on('pageerror',e=>errors.push(e.message));
        p.on('request',r=>{if(r.url().includes('/geo/nyc-region.json'))details.push(r.url());});
        await p.goto(base+'/atlas');
        await p.waitForFunction(()=>Number(document.querySelector('canvas').dataset.land)>0);
        assert.equal(details.length,0,'detail must be lazy');
        await locate(p);
        const overview=await camera(p);
        for(const name of ['Manhattan','Brooklyn','Queens','Bronx','Staten Island'])assert(overview.labels.includes(name),JSON.stringify(overview));
        assert(overview.zoom>100);assert.equal(details.length,1);
        await screen(p,engine+'-'+width+'-nyc');
        // Consecutive taps must accumulate the destination, not restart from each tween frame.
        for(let i=0;i<10;i++)await p.getByRole('button',{name:'zoom in',exact:true}).click();
        await settled(p);assert.equal((await camera(p)).zoom,2048);
        assert((await camera(p)).labels.length>2);
        await screen(p,engine+'-'+width+'-close');
        await p.getByRole('button',{name:'zoom out',exact:true}).click();await settled(p);
        let b=await p.locator('canvas').boundingBox();
        const x=Math.round(b.x+b.width*.35),y=Math.round(b.y+b.height*.55);
        const beforeWheel=await at(p,x,y), oldZoom=(await camera(p)).zoom;
        await p.mouse.move(x,y);await p.mouse.wheel(0,-140);await p.waitForTimeout(150);
        assert((await camera(p)).zoom>oldZoom);
        const afterWheel=await at(p,x,y);
        assert(Math.hypot(beforeWheel[0]-afterWheel[0],beforeWheel[1]-afterWheel[1])<.00001,JSON.stringify({check:'wheel focal drift',engine,width,beforeWheel,afterWheel}));
        const beforeDrag=await at(p,x,y);
        await p.mouse.move(x,y);await p.mouse.down();await p.mouse.move(x+35,y+20,{steps:5});await p.mouse.up();await p.waitForTimeout(80);
        const afterDrag=await at(p,x+35,y+20);
        assert(Math.hypot(beforeDrag[0]-afterDrag[0],beforeDrag[1]-afterDrag[1])<.00003,'drag should follow pointer');
        await locate(p);
        const startZoom=(await camera(p)).zoom, cx=Math.round(width/2),cy=430;
        const fingerAnchor=await at(p,cx,cy);
        if(engine==='chromium'&&width===390){
          const cdp=await context.newCDPSession(p);
          const touches=distance=>[{x:cx-distance,y:cy,id:1},{x:cx+distance,y:cy,id:2}];
          await cdp.send('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:touches(30)});
          for(let d=35;d<=60;d+=5)await cdp.send('Input.dispatchTouchEvent',{type:'touchMove',touchPoints:touches(d)});
          await cdp.send('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});await cdp.detach();
        }else{
          await p.locator('canvas').evaluate((canvas,{cx,cy})=>{
            const send=(type,id,x)=>canvas.dispatchEvent(new PointerEvent(type,{pointerId:id,pointerType:'touch',clientX:x,clientY:cy,bubbles:true}));
            send('pointerdown',11,cx-30);send('pointerdown',12,cx+30);
            for(let d=35;d<=60;d+=5){send('pointermove',11,cx-d);send('pointermove',12,cx+d);}
            send('pointercancel',11,cx-60);send('pointerup',12,cx+60);
          },{cx,cy});
        }
        await p.waitForTimeout(100);
        assert(Math.abs((await camera(p)).zoom/startZoom-2)<.01,'pinch doubles zoom');
        const afterPinch=await at(p,cx,cy);
        assert(Math.hypot(fingerAnchor[0]-afterPinch[0],fingerAnchor[1]-afterPinch[1])<.00002,'pinch focal drift');
        assert.equal(await p.locator('canvas').evaluate(c=>c.classList.contains('is-dragging')),false);
        await p.locator('canvas').focus();await p.keyboard.press('Home');await settled(p);
        assert.equal((await camera(p)).zoom,1);assert.equal((await camera(p)).labels.length,0);
        // Reduced motion uses instant state, never removes controls or detailed geography.
        await p.emulateMedia({reducedMotion:'reduce'});await locate(p);
        await p.getByRole('button',{name:'reset globe',exact:true}).click();await p.waitForTimeout(40);
        assert.equal((await camera(p)).zoom,1);
        assert.equal(details.length,1,'detail stays cached in this page');
        assert.equal(await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
        assert.deepEqual(errors,[]);
        results.push({engine,width,overview,max:2048,wheelAnchor:true,drag:true,pinch:engine==='chromium'&&width===390?'native-browser-multitouch':'pointer-event-sequence',reducedMotion:true,detailRequests:details.length,errors});
      }finally{await context.close();}
    }}finally{await browser.close();}
  }
  if(!process.env.LIVE){
    const browser=await chromium.launch();
    try{
      const p=await browser.newPage({viewport:{width:390,height:844}}), errors=[];
      p.on('pageerror',e=>errors.push(e.message));
      let requests=0;
      await p.route('**/geo/nyc-region.json',async route=>{requests++;await route.fulfill({status:503,body:'unavailable'});});
      await p.goto(base+'/atlas-empty');await p.getByRole('button',{name:'explore New York City'}).click();
      await p.waitForFunction(()=>document.querySelector('canvas').dataset.detail==='unavailable');await settled(p);
      for(let i=0;i<3;i++)await p.getByRole('button',{name:'zoom in',exact:true}).click();await settled(p);
      assert.equal(requests,1,'failed detail cannot cause a fetch loop');
      assert((await camera(p)).zoom>100);assert.equal(await p.locator('[data-atlas-marker]').count(),0);
      await p.getByRole('button',{name:'reset globe',exact:true}).click();await settled(p);assert.equal((await camera(p)).zoom,1);
      await p.unroute('**/geo/nyc-region.json');
      await p.route('**/geo/nyc-region.json',async route=>{await new Promise(r=>setTimeout(r,1700));await route.continue();});
      await p.reload();await p.getByRole('button',{name:'explore New York City'}).click();
      await p.waitForFunction(()=>document.querySelector('canvas').dataset.detail==='loading');
      await p.getByRole('button',{name:'reset globe',exact:true}).click();
      await p.waitForFunction(()=>document.querySelector('canvas').dataset.detail==='ready');await settled(p);
      assert.equal((await camera(p)).zoom,1,'late data cannot move camera');
      await locate(p);assert((await camera(p)).labels.includes('Brooklyn'));
      assert.equal(await p.locator('[data-atlas-marker]').count(),0);
      await p.unroute('**/geo/nyc-region.json');
      await p.goto(base+'/atlas-occupied');await locate(p);
      assert((await camera(p)).labels.includes('Manhattan'),'borough label must avoid its city marker');
      assert.deepEqual(errors,[]);results.push({emptyMap:true,failureUsable:true,noRetryFlood:true,lateLoadReset:true,errors});
    }finally{await browser.close();}
  }
  if(evidence)fs.writeFileSync(path.join(evidence,'results.json'),JSON.stringify(results,null,2));
  console.log(JSON.stringify(results));
})().catch(e=>{console.error(e);process.exitCode=1});
