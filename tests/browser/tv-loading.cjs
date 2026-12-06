/* Rei TV loading on a slow or flaky connection: actual /tv with published question tapes, real films.
   BASE_URL must be loopback and serve at least two published TV tapes with ready media.
   PLAYWRIGHT_PATH / CHROMIUM_EXECUTABLE / WEBKIT_EXECUTABLE select installed browsers; ENGINES=chromium,webkit.
   EVIDENCE_DIR saves results.json and screenshots. TV_JS_FILE optionally serves another rei-tv.js (e.g. the
   previous release) in place of the candidate, to show what this test catches. Faults are injected with
   Playwright routes on film.mp4 only: a slow first response, a dropped connection, and a missing file. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium, webkit} = require(process.env.PLAYWRIGHT_PATH || 'playwright');
const base = process.env.BASE_URL, evidence = process.env.EVIDENCE_DIR;
assert(base && ['127.0.0.1', 'localhost', '[::1]'].includes(new URL(base).hostname), 'local fixture required');
if (evidence) fs.mkdirSync(evidence, {recursive: true});
const engines = (process.env.ENGINES || 'chromium,webkit').split(',');
const launchers = {chromium: [chromium, process.env.CHROMIUM_EXECUTABLE], webkit: [webkit, process.env.WEBKIT_EXECUTABLE]};
const results = [];
const FILM = '**/media/editorial-video/*/film.mp4';

async function open(browser, name, route) {
  const context = await browser.newContext({viewport: {width: 390, height: 844}, hasTouch: true});
  // This suite exercises the player. First-visit onboarding has its own interaction checks.
  await context.addInitScript(() => localStorage.setItem('rei-guide:tv-v1', 'dismissed'));
  if (process.env.TV_JS_FILE) {
    const body = fs.readFileSync(process.env.TV_JS_FILE);
    await context.route('**/static/rei-tv.js*', (r) => r.fulfill({status: 200, contentType: 'text/javascript', body}));
  }
  const films = [];
  await context.route(FILM, async (r) => {
    const media = new URL(r.request().url()).pathname.split('/')[3];
    films.push({media, at: Date.now()});
    return route ? route(r, media, films) : r.continue();
  });
  const page = await context.newPage();
  page.setDefaultTimeout(15000); // goto waits for domcontentloaded only: a held film must not hold the clock at `load`
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  return {context, page, films, errors, name};
}
const tapes = (p) => p.evaluate(() => document.querySelector('[data-rtv]').__rtv.tapes.map((t) => ({id: t.id, media: t.clips[0].src.split('/')[3]})));
const state = (p) => p.evaluate(() => {
  const v = document.querySelector('#rtv-video'), S = document.querySelector('[data-rtv]').__rtv.S;
  return {t: v.currentTime, paused: v.paused, media: (v.getAttribute('src') || '').split('/')[3] || '', mode: S.mode, cmd: S.cmd,
    lost: S.lost, why: S.lostReason, attempt: S.attempt, playing: S.playing,
    tl: document.querySelector('#osd-tl').textContent, bl: document.querySelector('#osd-bl').textContent,
    navs: performance.getEntriesByType('navigation').length, href: location.pathname + location.search};
});
const ready = (p) => p.waitForFunction(() => document.querySelector('[data-rtv]')?.dataset.ready === '1');
const playingNow = (p, ms = 12000) => p.waitForFunction(() => {
  const v = document.querySelector('#rtv-video'); const S = document.querySelector('[data-rtv]').__rtv.S;
  return S.playing && !S.lost && !v.paused && v.currentTime > 0.3;
}, null, {timeout: ms});
async function shot(c, step) { if (evidence) await c.page.screenshot({path: path.join(evidence, `${c.name}-${step}.png`)}); }
async function done(c, result) {
  assert.deepEqual(c.errors, [], 'no page errors');
  results.push(result);
  if (evidence) fs.writeFileSync(path.join(evidence, 'results.json'), JSON.stringify(results, null, 2));
  console.log('passed', c.name);
  await c.context.close();
}

async function run(engine) {
  const [launcher, executablePath] = launchers[engine];
  const browser = await launcher.launch({headless: true, executablePath});
  try { // a failed assertion must still close the browser, or Node never exits
  const first = async () => { const c = await open(browser, `${engine}-probe`); await c.page.goto(base + '/tv', {waitUntil: 'domcontentloaded'}); await ready(c.page); const t = await tapes(c.page); await c.context.close(); return t; };
  const [A, B] = await first();
  assert(A && B, 'two published tapes are required');

  // 1. A cold first load whose first response takes 22s is still loading at 21s (not NO SIGNAL), then plays by itself.
  {
    let held = 0;
    const c = await open(browser, `${engine}-slow-first-response`, async (r) => {
      if (!held++) await new Promise((ok) => setTimeout(ok, 22000));
      return r.continue().catch(() => {});
    });
    await c.page.goto(`${base}/tv?film=${A.id}`, {waitUntil: 'domcontentloaded'}); await ready(c.page);
    await c.page.waitForTimeout(21000);
    const at21 = await state(c.page);
    await shot(c, 'at-21s');
    assert.equal(at21.lost, false, 'a slow response is not a lost signal');
    assert.equal(at21.tl, 'LOADING…');
    assert.equal(at21.bl, 'weak signal. still tuning in.');
    await playingNow(c.page, 15000);
    const after = await state(c.page);
    assert.equal(after.media, A.media); assert.equal(after.attempt, 0, 'no reload was needed');
    await done(c, {engine, check: 'slow first response', at21, after});
  }

  // 2. A dropped first connection recovers in place with an automatic retry: same document, same tape.
  {
    let dropped = 0;
    const c = await open(browser, `${engine}-dropped-first-request`, (r) => (dropped++ ? r.continue() : r.abort('connectionreset')));
    await c.page.goto(`${base}/tv?film=${A.id}`, {waitUntil: 'domcontentloaded'}); await ready(c.page);
    await playingNow(c.page);
    const s = await state(c.page);
    await shot(c, 'recovered');
    assert.equal(s.navs, 1); assert.equal(s.href, `/tv?film=${A.id}`); assert.equal(s.media, A.media);
    assert.equal(s.attempt, 1, 'one automatic retry');
    await done(c, {engine, check: 'dropped first request recovers', s, requests: c.films.length});
  }

  // 3. Pause while a retry is pending cancels it; Play then reloads at once.
  {
    let fail = true;
    const c = await open(browser, `${engine}-pause-cancels-retry`, (r) => (fail ? r.abort('connectionreset') : r.continue()));
    await c.page.goto(`${base}/tv?film=${A.id}`, {waitUntil: 'domcontentloaded'}); await ready(c.page);
    await c.page.waitForFunction(() => document.querySelector('#osd-bl').textContent === 'weak signal. still tuning in.');
    await c.page.locator('#rtv-tbar button[data-c="pause"]').click();
    const n = c.films.length;
    await c.page.waitForTimeout(7000);
    const paused = await state(c.page);
    await shot(c, 'paused');
    assert.equal(c.films.length, n, 'no automatic request after Pause');
    assert.equal(paused.tl, 'PAUSE ❙❙'); assert.equal(paused.lost, false);
    fail = false;
    await c.page.locator('#rtv-tbar button[data-c="play"]').click();
    await playingNow(c.page);
    await done(c, {engine, check: 'pause cancels pending retry; play reloads', paused, requestsAtPause: n});
  }

  // 4. Changing tape while a retry is pending cancels the old tape's retry; the new tape plays.
  {
    const c = await open(browser, `${engine}-change-tape-cancels-retry`, (r, media) => (media === A.media ? r.abort('connectionreset') : r.continue()));
    await c.page.goto(`${base}/tv?film=${A.id}`, {waitUntil: 'domcontentloaded'}); await ready(c.page);
    await c.page.waitForFunction(() => document.querySelector('#osd-bl').textContent === 'weak signal. still tuning in.');
    await c.page.locator(`#rtv-stack .rtv-tape[data-id="${B.id}"]`).click();
    await playingNow(c.page);
    const atSwitch = Date.now();
    await c.page.waitForTimeout(6000);
    const s = await state(c.page);
    assert.equal(s.media, B.media); assert.equal(s.lost, false);
    assert.equal(c.films.filter((f) => f.media === A.media && f.at > atSwitch).length, 0, 'no stale retry of the old tape');
    await done(c, {engine, check: 'changing tape cancels stale retry', s});
  }

  // 5. A genuinely missing file is honest after the bounded retries, and automatic work then stops.
  {
    const c = await open(browser, `${engine}-missing-file`, (r, media) => (media === A.media ? r.fulfill({status: 404, body: ''}) : r.continue()));
    await c.page.goto(`${base}/tv?film=${A.id}`, {waitUntil: 'domcontentloaded'}); await ready(c.page);
    await c.page.waitForFunction(() => document.querySelector('[data-rtv]').__rtv.S.lost === true, null, {timeout: 15000});
    const n = c.films.length;
    await c.page.waitForTimeout(6000);
    const s = await state(c.page);
    await shot(c, 'no-signal');
    assert.equal(s.tl, 'NO SIGNAL'); assert.equal(s.bl, 'no signal. press play to retry.');
    assert.equal(s.why, 'file missing or unsupported'); assert.equal(s.attempt, 2);
    assert.equal(c.films.length, n, 'no further automatic requests once lost');
    await done(c, {engine, check: 'missing file terminal after bounded retries', s, requests: n});
  }

  // 6. Normal network: Skip, Back and LIVE still work.
  {
    const c = await open(browser, `${engine}-normal-transport`);
    await c.page.goto(`${base}/tv?film=${A.id}`, {waitUntil: 'domcontentloaded'}); await ready(c.page); await playingNow(c.page);
    const answer = () => c.page.locator('#rtv-sqa [aria-hidden="true"]').textContent();
    const a1 = await answer();
    await c.page.locator('#rtv-sqskip').click(); await playingNow(c.page);
    const a2 = await answer();
    await c.page.locator('#rtv-sqback').click(); await playingNow(c.page);
    const a3 = await answer();
    assert.notEqual(a1, a2); assert.equal(a1, a3);
    await c.page.locator('#rtv-tbar button.live').click(); await playingNow(c.page);
    const live = await state(c.page);
    await shot(c, 'live');
    assert.equal(live.mode, 'live'); assert.equal(live.attempt, 0);
    await done(c, {engine, check: 'skip/back/live', answers: [a1, a2, a3], live});
  }
  } finally { await browser.close(); }
}

(async () => { for (const engine of engines) await run(engine); console.log(`all ${results.length} TV loading checks passed`); })()
  .catch((e) => { console.error(e); process.exitCode = 1; });
