/* Real-browser regression: serve destination.html with the four public map records,
   plus /atlas-empty and /atlas-dense (30 bags in Brooklyn). No database or user session.
   PLAYWRIGHT_PATH may point to an existing installation; BASE_URL is mandatory.
   EVIDENCE_DIR is optional. Run again with LIVE=1 to omit synthetic routes. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium, webkit} = require(process.env.PLAYWRIGHT_PATH || 'playwright');
const base = process.env.BASE_URL;
assert(base, 'BASE_URL required');
const evidence = process.env.EVIDENCE_DIR;
if (evidence) fs.mkdirSync(evidence, {recursive:true});
async function positions(page, view) {
  const errors = await page.evaluate(v => {
    const c = document.querySelector('canvas'), rect = c.getBoundingClientRect();
    const r = Math.min(rect.width,rect.height)*.4*v.zoom, rad=Math.PI/180;
    return [...document.querySelectorAll('[data-atlas-marker]:not([hidden])')].map(m => {
      const lon=Number(m.dataset.lon)*rad, lat=Number(m.dataset.lat)*rad;
      const lam=v.lam*rad, phi=v.phi*rad, b=m.getBoundingClientRect();
      const x=rect.x+rect.width/2+r*Math.cos(lat)*Math.sin(lon-lam);
      const y=rect.y+rect.height/2-r*(Math.cos(phi)*Math.sin(lat)-Math.sin(phi)*Math.cos(lat)*Math.cos(lon-lam));
      return {city:m.dataset.city,error:Math.hypot(b.x+b.width/2-x,b.y+b.height/2-y)};
    });
  }, view);
  assert(errors.length>0);
  errors.forEach(x=>assert(x.error<1, JSON.stringify(x)));
  return errors;
}
async function loaded(page, route='/atlas') {
  const response=await page.goto(base+route);assert.equal(response.status(),200);
  await page.waitForFunction(()=>Number(document.querySelector('canvas').dataset.land)>0);
  await page.waitForTimeout(500);
}
(async()=>{
  const results=[];
  for(const engine of ['chromium','webkit']){
    const browser=await ({chromium,webkit}[engine]).launch({headless:true,...(engine==='webkit'&&process.env.WEBKIT_EXECUTABLE?{executablePath:process.env.WEBKIT_EXECUTABLE}:{})});
    try{for(const width of [390,1440]){
      const context=await browser.newContext({viewport:{width,height:844},hasTouch:width===390,deviceScaleFactor:width===390?3:1});
      try{
        const page=await context.newPage(),errors=[];page.on('pageerror',e=>errors.push(e.message));
        await loaded(page);
        const home={lam:-74,phi:30,zoom:1};
        const markerCount=await page.locator('[data-atlas-marker]').count();
        if(process.env.LIVE)assert(markerCount>=4);else assert.equal(markerCount,4);
        const anchor=page.locator('[data-atlas-marker][data-city="Brooklyn"]:not([hidden])');
        assert.equal(await anchor.count(),1);assert.equal(await anchor.innerText(),'2');
        const initial=await positions(page,home);
        let interactionView=home;
        if(process.env.LIVE){
          // Nearby NYC and Brooklyn anchors overlap at world scale. Zoom separates
          // their real coordinates; no synthetic displacement or forced click.
          await page.getByRole('button',{name:'explore New York City'}).click();await page.waitForTimeout(550);
          await page.getByRole('button',{name:'zoom in',exact:true}).click();await page.waitForTimeout(550);
          interactionView=await page.locator('canvas').evaluate(c=>({lam:+c.dataset.lam,phi:+c.dataset.phi,zoom:+c.dataset.zoom}));
        }
        if(width===390)await anchor.tap();else await anchor.click();
        await page.locator('#atlas-sample:not([hidden])').waitFor();
        assert.match(await page.locator('[data-sample-name]').innerText(),/Abena/);
        assert.equal(await page.locator('[data-sample-count]').innerText(),'1 / 2');
        await page.getByRole('button',{name:'next Rei in Brooklyn',exact:true}).click();
        assert.match(await page.locator('[data-sample-name]').innerText(),/Venom/);
        assert.equal(await page.locator('[data-sample-count]').innerText(),'2 / 2');
        await page.locator('[data-sample-photo]').evaluate(i=>i.decode());
        await positions(page,interactionView);
        if(evidence)await page.screenshot({path:path.join(evidence,engine+'-'+width+'.png')});
        await page.getByRole('button',{name:'previous Rei in Brooklyn',exact:true}).click();
        assert.match(await page.locator('[data-sample-name]').innerText(),/Abena/);
        await page.keyboard.press('Escape');assert(await page.locator('#atlas-sample').isHidden());
        assert(await anchor.evaluate(n=>document.activeElement===n));
        await page.keyboard.press('Enter');assert(await page.locator('#atlas-sample').isVisible());
        await page.getByRole('button',{name:'close details',exact:true}).click();
        if(width===1440){
          await page.mouse.move(5,5);await anchor.hover();assert(await page.locator('#atlas-sample').isVisible());
          await page.mouse.move(5,5);await page.waitForTimeout(210);assert(await page.locator('#atlas-sample').isHidden());
        }
        if(process.env.LIVE){await page.getByRole('button',{name:'reset globe',exact:true}).click();await page.waitForTimeout(550);}
        await page.getByRole('button',{name:'zoom in',exact:true}).click();await page.waitForTimeout(550);
        await positions(page,{...home,zoom:1.6});
        await page.locator('canvas').focus();await page.keyboard.press('ArrowRight');await page.waitForTimeout(100);
        await positions(page,{...home,lam:-67.75,zoom:1.6});
        await page.getByRole('button',{name:'reset globe',exact:true}).click();await page.waitForTimeout(550);
        await positions(page,home);
        await page.setViewportSize({width:width===390?430:1200,height:750});await page.waitForTimeout(100);await positions(page,home);
        const seen=[];
        for(let i=0;i<markerCount;i++){
          await page.getByRole('button',{name:'next Rei',exact:true}).click();await page.waitForTimeout(60);
          seen.push(await page.locator('[data-sample-name]').innerText());
        }
        assert.equal(new Set(seen).size,markerCount);assert(seen.some(x=>x.includes('Abena'))&&seen.some(x=>x.includes('Venom')));
        assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
        if(!process.env.LIVE){
          await loaded(page,'/atlas-dense');
          assert.equal(await page.locator('[data-atlas-marker]:not([hidden])').count(),1);
          assert.equal(await page.locator('.is-cluster').innerText(),'30');await positions(page,home);
          await page.locator('.is-cluster').click();
          const all=[];for(let i=0;i<30;i++){
            all.push(await page.locator('[data-sample-name]').innerText());
            await page.getByRole('button',{name:'next Rei in Brooklyn',exact:true}).click();
          }
          assert.equal(new Set(all).size,30);assert.equal(await page.locator('[data-sample-count]').innerText(),'1 / 30');
          await loaded(page,'/atlas-empty');assert.equal(await page.locator('[data-atlas-marker]').count(),0);
          await page.getByRole('button',{name:'zoom in',exact:true}).click();await page.waitForTimeout(550);
          assert.equal(await page.locator('canvas').getAttribute('data-zoom'),'1.60');
          await context.close();
        }
        assert.deepEqual(errors,[]);
        results.push({engine,width,initial,clusterBrowse:true,keyboardAndTouch:true,globalCycle:markerCount,dense:process.env.LIVE?null:30,errors});
      }finally{await context.close()}
    }}finally{await browser.close()}
  }
  if(evidence)fs.writeFileSync(path.join(evidence,'results.json'),JSON.stringify(results,null,2));
  console.log(JSON.stringify(results));
})().catch(e=>{console.error(e);process.exitCode=1});
