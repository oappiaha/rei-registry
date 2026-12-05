/* Actual destination.html + local static fixture, no DB/provider/credentials.
   Requires /atlas, /atlas-empty and the version:1 world-cities.json dataset.
   BASE_URL must be loopback. PLAYWRIGHT_PATH / WEBKIT_EXECUTABLE select installed
   browsers. EVIDENCE_DIR saves results, real canvas text, timings and screenshots.
   WORLD_DATA optionally supplies the exact expected dataset for a byte hash check. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {createHash} = require('node:crypto');
const {chromium, webkit} = require(process.env.PLAYWRIGHT_PATH || 'playwright');
const base = process.env.BASE_URL, evidence = process.env.EVIDENCE_DIR;
assert(base && ['127.0.0.1', 'localhost', '[::1]'].includes(new URL(base).hostname), 'local fixture required');
if (evidence) fs.mkdirSync(evidence, {recursive:true});
const hash = bytes => createHash('sha256').update(bytes).digest('hex');
const sourceHash = hash(fs.readFileSync(path.resolve(__dirname, '../../app/static/atlas.js')));
const results = [];
const engines = (process.env.ENGINES || 'chromium,webkit').split(',');
assert(engines.every(engine => ['chromium','webkit'].includes(engine)));
const record = result => {
  results.push(result);
  if(evidence)fs.writeFileSync(path.join(evidence,'results.json'),JSON.stringify(results,null,2));
  console.log('passed',result.engine,result.width || (result.httpFailureAndRetry ? 'recovery' : 'controlled data'));
};
const worldURL = '**/geo/world-cities.json';
const camera = p => p.locator('canvas').evaluate(c => ({lam:+c.dataset.lam, phi:+c.dataset.phi, zoom:+c.dataset.zoom,
  world:c.dataset.world, candidates:+c.dataset.worldCandidates, labels:JSON.parse(c.dataset.labels || '[]'), worldLabels:JSON.parse(c.dataset.worldLabels || '[]')}));
const settle = p => p.waitForTimeout(80);
const click = (p, name) => p.getByRole('button', {name, exact:true}).click();
const ready = p => p.waitForFunction(() => document.querySelector('canvas').dataset.world === 'ready');
async function shot(p, name) { if (evidence) await p.screenshot({path:path.join(evidence, name + '.png')}); }

async function watch(context) {
  // Observe actual paint calls; dataset signals alone cannot prove rendered labels.
  await context.addInitScript(() => {
    const proto = CanvasRenderingContext2D.prototype, clear = proto.clearRect, fill = proto.fillText;
    window.atlasPaint = []; window.atlasTimes = [];
    proto.clearRect = function(...args) { if (this.canvas.matches('.atlas-globe')) window.atlasPaint = []; return clear.apply(this, args); };
    proto.fillText = function(text, x, y, ...args) {
      if (this.canvas.matches('.atlas-globe')) window.atlasPaint.push({text, x, y, width:this.measureText(text).width, color:this.fillStyle});
      return fill.call(this, text, x, y, ...args);
    };
    const raf = window.requestAnimationFrame;
    window.requestAnimationFrame = callback => raf.call(window, t => {
      const start = performance.now(); callback(t);
      if (window.atlasTimes.length < 3000) window.atlasTimes.push(performance.now() - start);
    });
  });
}
async function load(p, route = '/atlas') {
  const script = p.waitForResponse(r => new URL(r.url()).pathname === '/static/atlas.js');
  assert.equal((await p.goto(base + route)).status(), 200);
  assert.equal(hash(await (await script).body()), sourceHash, 'browser loaded exact candidate bytes');
  await p.waitForFunction(() => +document.querySelector('canvas').dataset.land > 0);
  await settle(p);
}
const wrap = n => ((n + 540) % 360) - 180;
async function drag(p, dx, dy, steps = 3) {
  const b = await p.locator('canvas').boundingBox(), x = b.x + b.width * .38, y = b.y + b.height * .44;
  await p.mouse.move(x, y); await p.mouse.down();
  if(steps>=15) {
    // WebKit can coalesce a synchronous synthetic drag into one paint. Pace
    // performance samples across real frames, as a human drag would be.
    for(let i=1;i<=steps;i++){await p.mouse.move(x+dx*i/steps,y+dy*i/steps);await p.waitForTimeout(25);}
  } else await p.mouse.move(x + dx, y + dy, {steps});
  await p.mouse.up(); await settle(p);
}
async function panTo(p, lon, lat) {
  // Move only through pointer input, calculating the required drag from current scale.
  for (let i = 0; i < 45; i++) {
    const v = await camera(p), dl = wrap(lon - v.lam), dp = lat - v.phi;
    const b = await p.locator('canvas').boundingBox(), k = 180 / Math.PI / (Math.min(b.width, b.height) * .4 * v.zoom);
    // WebKit rounds native mouse coordinates to CSS pixels. Stop within one
    // pointer pixel instead of repeatedly requesting an unrepresentable move.
    const latitudeDone = Math.abs(dp) <= k * 1.1;
    if (latitudeDone && Math.abs(dl) <= k * 1.1 / Math.cos(v.phi * Math.PI / 180)) return;
    const dx = Math.max(-100, Math.min(100, -dl * Math.cos(v.phi * Math.PI / 180) / k));
    const dy = Math.max(-100, Math.min(100, dp / k));
    // Latitude first keeps horizontal scaling independent of intermediate pointer steps.
    await drag(p, latitudeDone ? dx : 0, latitudeDone ? 0 : dy);
  }
  assert.fail('pointer navigation failed to reach target ' + JSON.stringify({lon, lat, view:await camera(p)}));
}
async function zoomTo(p, zoom) {
  if(zoom===2048) {
    // Reach the hard limit through its control; native wheel precision cannot
    // reliably express the final fraction of a pixel at this magnification.
    for(let i=0;i<20 && (await camera(p)).zoom<2048;i++){await click(p,'zoom in');await settle(p);}
    assert.equal((await camera(p)).zoom,2048); return;
  }
  // Stay above the lazy-load boundary despite native wheel rounding. Chromium's
  // installed DPR3 runner scales wheel deltas; learn that scale from real input.
  if (zoom === 2) zoom = 2.05;
  const b = await p.locator('canvas').boundingBox();
  await p.mouse.move(b.x + b.width / 2, b.y + b.height / 2);
  let scale = 1;
  for(let i=0;i<6;i++) {
    const before = (await camera(p)).zoom;
    if(Math.abs(before-zoom)<.02)return;
    const wanted = Math.log(zoom/before);
    await p.mouse.wheel(0, -wanted*scale/.0015); await p.waitForTimeout(180);
    const after = (await camera(p)).zoom, actual = Math.log(after/before);
    if(Math.abs(actual)>.0001)scale = Math.max(.1,Math.min(8,scale*wanted/actual));
  }
  assert(Math.abs((await camera(p)).zoom-zoom)<.02,JSON.stringify({zoom,actual:await camera(p)}));
}
async function layout(p) {
  const state = await p.evaluate(() => {
    const c = document.querySelector('canvas'), b = c.getBoundingClientRect();
    const box = el => {const r = el.getBoundingClientRect(); return [r.left-b.left, r.top-b.top, r.right-b.left, r.bottom-b.top];};
    return {width:b.width, height:b.height, texts:window.atlasPaint, labels:JSON.parse(c.dataset.worldLabels),
      markers:[...document.querySelectorAll('[data-atlas-marker]:not([hidden])')].map(box),
      ui:[...document.querySelectorAll('.atlas-controls, .atlas-label, .atlas-attribution, #atlas-sample:not([hidden])')].map(box)};
  });
  const overlaps = (a,b) => a[0] < b[2] && a[2] > b[0] && a[1] < b[3] && a[3] > b[1];
  assert(state.labels.length <= Math.min(36, Math.max(8, Math.floor(state.width * state.height / 24000))));
  assert.equal(new Set(state.labels).size, state.labels.length);
  const worlds = state.texts.filter(t => state.labels.includes(t.text));
  assert.equal(worlds.length, state.labels.length, 'each signalled world label was painted exactly once');
  for (const text of worlds) {
    const b = [text.x-text.width/2-2, text.y-8, text.x+text.width/2+2, text.y+8];
    assert(b[0]>=0 && b[2]<=state.width && b[1]>=0 && b[3]<=state.height, 'label clipped');
    for (const other of state.texts.filter(t => t !== text)) {
      assert(!overlaps(b,[other.x-other.width/2-2,other.y-8,other.x+other.width/2+2,other.y+8]), JSON.stringify({collision:text, other}));
    }
    for (const occupied of [...state.markers,...state.ui]) assert(!overlaps(b,occupied), JSON.stringify({collision:text,occupied}));
  }
  return state;
}
async function instrument(p) {
  const errors = [], unexpected = [], requests = [];
  p.on('pageerror', e => errors.push(e.message));
  p.on('request', r => { if (r.url().includes('/geo/world-cities.json')) requests.push(r.url()); });
  p.on('response', r => {if(r.status()>=400 && !r.url().includes('/geo/world-cities.json'))unexpected.push([r.status(),r.url()]);});
  return {errors, unexpected, requests};
}

(async () => {
  for (const engine of engines) {
    const browser = await ({chromium,webkit}[engine]).launch({headless:true,
      ...(engine==='webkit' && process.env.WEBKIT_EXECUTABLE ? {executablePath:process.env.WEBKIT_EXECUTABLE} : {})});
    try {
      for (const width of [390,1440]) {
        const context = await browser.newContext({viewport:{width,height:844},hasTouch:width===390,deviceScaleFactor:width===390?3:1,reducedMotion:'reduce'});
        try {
          await watch(context);
          const p = await context.newPage(), observed = await instrument(p);
          await load(p,'/atlas-empty'); assert.equal(observed.requests.length,0); assert.equal((await camera(p)).worldLabels.length,0);
          await click(p,'zoom in'); await settle(p); assert.equal(observed.requests.length,0,'zoom 1.6 stays lazy');
          const dataResponse = p.waitForResponse(r => r.url().includes('/geo/world-cities.json'));
          await click(p,'zoom in'); await ready(p);
          const dataBytes = await (await dataResponse).body(), data = JSON.parse(dataBytes);
          assert.equal(data.version,1); assert(data.cities.length >= 30000,'exercise full global data');
          if(process.env.WORLD_DATA) assert.equal(hash(dataBytes),hash(fs.readFileSync(process.env.WORLD_DATA)));
          await settle(p); assert((await camera(p)).worldLabels.length>0); await layout(p);
          const continents = [];
          for (const [name,lon,lat] of [['London',-.1276,51.5072],['Lagos',3.3792,6.5244],['Tokyo',139.6917,35.6895],['Sydney',151.2093,-33.8688],['São Paulo',-46.6333,-23.5505]]) {
            await click(p,'reset globe'); await settle(p); await panTo(p,lon,lat); await zoomTo(p,8); await ready(p); await settle(p);
            const view = await camera(p); assert(view.worldLabels.includes(name),JSON.stringify({name,view}));
            const painted = await layout(p); continents.push({name,view,painted}); await shot(p,`${engine}-${width}-${name}`);
          }
          // Antimeridian and high-latitude cities use the same projection, not a NYC-only bounding box.
          for (const [names,lon,lat] of [[['Suva','Nasinu'],178.44149,-18.14161],[['Reykjavík'],-21.89541,64.13548]]) {
            await click(p,'reset globe'); await settle(p); await panTo(p,lon,lat); await zoomTo(p,16);
            // Nearby, more populous Nasinu may legitimately displace Suva.
            const view = await camera(p);
            assert(names.some(name=>view.worldLabels.includes(name)),JSON.stringify({names,view})); await layout(p);
          }
          assert.equal(observed.requests.length,1,'world data reused across all continents');
          await zoomTo(p,2048); await p.evaluate(() => {window.atlasTimes=[];});
          await drag(p,30,15,15); await layout(p);
          const worldTimes = await p.evaluate(() => window.atlasTimes.slice().sort((a,b)=>a-b));
          const worldP95 = worldTimes[Math.floor(worldTimes.length*.95)];
          assert(worldTimes.length>5 && worldP95<150,`world 2048 zoom draw p95 ${worldP95}ms`);
          const worldCandidates = (await camera(p)).candidates;
          assert(worldCandidates < data.cities.length / 20,'deep world zoom uses geographic bins');
          await load(p); await click(p,'zoom in'); await click(p,'zoom in'); await ready(p); await settle(p);
          const anchor = p.locator('[data-atlas-marker][data-city="Brooklyn"]:not([hidden])');
          if(width===390)await anchor.tap();else await anchor.click();
          await p.locator('#atlas-sample:not([hidden])').waitFor(); await settle(p); await layout(p);
          await click(p,'close details'); await settle(p);
          await click(p,'explore New York City');
          await p.waitForFunction(() => document.querySelector('canvas').dataset.detail==='ready'); await settle(p);
          const nyc = await camera(p);
          for (const name of ['Manhattan','Brooklyn','Queens','Bronx','Staten Island']) assert(nyc.labels.includes(name),JSON.stringify(nyc));
          assert(!nyc.worldLabels.includes('Brooklyn'),'borough text takes precedence');
          assert(!nyc.worldLabels.includes('The Bronx'),'Bronx and The Bronx are one borough label');
          await layout(p); await shot(p,`${engine}-${width}-NYC`);
          for(let i=0;i<10;i++)await click(p,'zoom in'); await settle(p);
          assert.equal((await camera(p)).zoom,2048); assert((await camera(p)).labels.length>2);
          const nycCandidates = (await camera(p)).candidates;
          assert(nycCandidates < data.cities.length / 20,'deep NYC zoom uses geographic bins');
          await p.evaluate(() => {window.atlasTimes=[];});
          await drag(p,30,15,15); await layout(p);
          const times = await p.evaluate(() => window.atlasTimes.slice().sort((a,b)=>a-b));
          assert(times.length>5); const p95 = times[Math.floor(times.length*.95)];
          assert(p95<150,`2048 zoom draw p95 ${p95}ms`);
          await shot(p,`${engine}-${width}-2048`);
          await click(p,'reset globe'); await settle(p);
          assert.equal((await camera(p)).zoom,1); assert.equal((await camera(p)).worldLabels.length,0);
          assert.equal(await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
          assert.deepEqual(observed.errors,[]); assert.deepEqual(observed.unexpected,[]);
          record({engine,width,sourceHash,dataHash:hash(dataBytes),rows:data.cities.length,continents,nyc,p95,worldP95,worldCandidates,nycCandidates,worldRequests:observed.requests.length,errors:observed.errors});
          // Fresh page/empty map still draws cities and accepts controls.
          await load(p,'/atlas-empty'); await click(p,'zoom in'); await click(p,'zoom in'); await ready(p); await settle(p);
          assert.equal(await p.locator('[data-atlas-marker]').count(),0); assert((await camera(p)).worldLabels.length>0); await layout(p);
          await shot(p,`${engine}-${width}-empty`);
        } finally { await context.close(); }
      }
      // Controlled overlap, population, zoom thresholds, invalid rows and duplicate names.
      const context = await browser.newContext({viewport:{width:390,height:844},reducedMotion:'reduce'});
      try {
        await watch(context); const p = await context.newPage(); const observed = await instrument(p);
        const cities = [['Priority',-74,30,9000000],['priority',-74,30,8000000],['Hidden rival',-74,30,7000000],
          ['Town',-72,30,40000],['Back hemisphere',106,-30,10000000],['Invalid',999,30,20000000],null];
        await p.route(worldURL,r=>r.fulfill({json:{version:1,cities}}));
        await load(p,'/atlas-empty'); await zoomTo(p,2); await ready(p); await settle(p);
        let labels = (await camera(p)).worldLabels;
        assert.equal(labels[0],'Priority'); assert(!labels.includes('priority')); assert(!labels.includes('Town'));
        assert(!labels.includes('Back hemisphere')); assert(!labels.includes('Invalid')); await layout(p);
        await zoomTo(p,16); assert((await camera(p)).worldLabels.includes('Town')); await layout(p);
        // An invalid schema is unavailable, never an unhandled rendering exception.
        await p.unroute(worldURL); await p.route(worldURL,r=>r.fulfill({json:{version:2,cities:[]}}));
        await load(p,'/atlas-empty'); await zoomTo(p,2);
        await p.waitForFunction(()=>document.querySelector('canvas').dataset.world==='unavailable');
        await click(p,'reset globe'); await settle(p); assert.equal((await camera(p)).zoom,1);
        assert.deepEqual(observed.errors,[]); record({engine,controlledPriority:true,progressiveTowns:true,duplicates:true,invalidRows:true,invalidSchema:true});
      } finally { await context.close(); }

      const negative = await browser.newContext({viewport:{width:390,height:844},reducedMotion:'reduce'});
      try {
        await watch(negative); const p = await negative.newPage(), observed = await instrument(p);
        let attempts=0;
        await p.route(worldURL,async r=>{attempts++; if(attempts===1)await r.fulfill({status:503,body:'fixture unavailable'});else await r.continue();});
        await load(p,'/atlas-empty'); await zoomTo(p,2);
        await p.waitForFunction(()=>document.querySelector('canvas').dataset.world==='unavailable');
        for(let i=0;i<4;i++)await click(p,'zoom in'); await drag(p,15,10);
        assert.equal(attempts,1,'no fetch flood after HTTP failure');
        await ready(p); assert.equal(attempts,2,'retry after backoff recovers without reload'); await layout(p);
        await p.unroute(worldURL);
        // A real eight-second abort, then backoff and recovery. No fake app clock.
        attempts=0;
        await p.route(worldURL,async r=>{attempts++; if(attempts===1){await new Promise(resolve=>setTimeout(resolve,9000));await r.fulfill({json:{version:1,cities:[['Stale response',-74,30,99999999]]}}).catch(()=>{});}else await r.continue();});
        await load(p,'/atlas-empty'); await zoomTo(p,2);
        await p.waitForFunction(()=>document.querySelector('canvas').dataset.world==='unavailable',null,{timeout:11000});
        await drag(p,10,10); assert.equal(attempts,1); assert(!(await camera(p)).worldLabels.includes('Stale response'));
        await ready(p); assert.equal(attempts,2); assert(!(await camera(p)).worldLabels.includes('Stale response')); await layout(p);
        await p.unroute(worldURL);
        await p.route(worldURL,async r=>{await new Promise(resolve=>setTimeout(resolve,1300));await r.continue();});
        await load(p,'/atlas-empty'); await zoomTo(p,2);
        await p.waitForFunction(()=>document.querySelector('canvas').dataset.world==='loading');
        await click(p,'reset globe'); await ready(p); await settle(p);
        assert.deepEqual({lam:(await camera(p)).lam,phi:(await camera(p)).phi,zoom:(await camera(p)).zoom},{lam:-74,phi:30,zoom:1});
        assert.equal((await camera(p)).worldLabels.length,0,'late response cannot restore labels after reset');
        await zoomTo(p,2); await layout(p); assert((await camera(p)).worldLabels.length>0);
        assert.deepEqual(observed.errors,[]); assert.deepEqual(observed.unexpected,[]);
        record({engine,httpFailureAndRetry:true,realTimeoutAndRecovery:true,lateReset:true,emptyMap:true,errors:observed.errors});
      } finally { await negative.close(); }
    } finally { await browser.close(); }
  }
  if(evidence)fs.writeFileSync(path.join(evidence,'results.json'),JSON.stringify(results,null,2));
  console.log(JSON.stringify(results.map(({continents,...r})=>({...r,continents:continents?.map(c=>({name:c.name,labels:c.view.worldLabels}))}))));
})().catch(e=>{if(evidence)fs.writeFileSync(path.join(evidence,'failure.txt'),e.stack);console.error(e);process.exitCode=1;});
