/* Rei TV first-visit guide: actual /tv with published question tapes and real films, in real browsers.
   BASE_URL must be loopback. PLAYWRIGHT_PATH / CHROMIUM_EXECUTABLE / WEBKIT_EXECUTABLE select installed browsers;
   ENGINES=chromium,webkit. EVIDENCE_DIR saves results.json and screenshots. Each case uses a fresh context, so
   localStorage starts empty unless the case sets it. The guide must spotlight the real controls, never change
   playback, channel, sound or the URL, and leave the player fully usable afterwards. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium, webkit} = require(process.env.PLAYWRIGHT_PATH || 'playwright');
const base = process.env.BASE_URL, evidence = process.env.EVIDENCE_DIR;
assert(base && ['127.0.0.1', 'localhost', '[::1]'].includes(new URL(base).hostname), 'local fixture required');
if (evidence) fs.mkdirSync(evidence, {recursive: true});
const engines = (process.env.ENGINES || 'chromium,webkit').split(',');
const launchers = {chromium: [chromium, process.env.CHROMIUM_EXECUTABLE], webkit: [webkit, process.env.WEBKIT_EXECUTABLE]};
const KEY = 'rei-guide:tv-v1';
const results = [];
const PHONE = {width: 390, height: 844}, DESK = {width: 1440, height: 900};

async function open(browser, name, {viewport = PHONE, touch = true, reducedMotion, init} = {}) {
  const context = await browser.newContext({viewport, hasTouch: touch, reducedMotion: reducedMotion || 'no-preference'});
  if (init) await context.addInitScript(init);
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()); });
  return {context, page, errors, name};
}
const ready = (p) => p.waitForFunction(() => document.querySelector('[data-rtv]')?.dataset.ready === '1');
const guideOpen = (p) => p.evaluate(() => document.getElementById('rtv-guide').open);
const waitGuide = (p, ms = 6000) => p.waitForFunction(() => document.getElementById('rtv-guide').open, null, {timeout: ms});
const stored = (p) => p.evaluate((k) => { try { return localStorage.getItem(k); } catch (e) { return 'blocked'; } }, KEY);
// What the guide must never change.
const player = (p) => p.evaluate(() => {
  const S = document.querySelector('[data-rtv]').__rtv.S; const v = document.querySelector('#rtv-video');
  return {mode: S.mode, ch: S.ch, tape: S.tape && S.tape.id, cmd: S.cmd, muted: v.muted, href: location.pathname + location.search,
    hist: history.length, big: document.querySelector('#rtv-stage').classList.contains('is-big'), fs: !!document.fullscreenElement};
});
const stable = (a, b) => JSON.stringify([a.mode, a.ch, a.tape, a.cmd, a.muted, a.href, a.hist, a.big, a.fs]) === JSON.stringify([b.mode, b.ch, b.tape, b.cmd, b.muted, b.href, b.hist, b.big, b.fs]);
// Geometry of the open step: which control is spotlit, whether panel and spotlight are inside the viewport.
const geo = (p) => p.evaluate(() => {
  const d = document.getElementById('rtv-guide');
  const step = [...d.querySelectorAll('[data-tv-guide-step]')].findIndex((s) => !s.hidden);
  const box = (el) => { const r = el.getBoundingClientRect(); return {l: r.left, t: r.top, r: r.right, b: r.bottom, w: r.width, h: r.height}; };
  const spot = box(d.querySelector('.rtv-guide-spot')); const panel = box(d.querySelector('.rtv-guide-panel'));
  const vw = document.documentElement.clientWidth, vh = innerHeight;
  // The spotlight is drawn 5px around the control it explains (inert page content is not hit-testable under a modal).
  const hit = [...document.querySelectorAll('#rtv-sound, #rtv-screen, #rtv-stack .rtv-tape, #rtv-tbar .live')].find((el) => {
    const r = el.getBoundingClientRect();
    return r.width > 0 && Math.abs(r.left - 5 - spot.l) < 1.5 && Math.abs(r.top - 5 - spot.t) < 1.5 && Math.abs(r.width + 10 - spot.w) < 1.5 && Math.abs(r.height + 10 - spot.h) < 1.5;
  });
  const sel = hit ? (hit.id ? '#' + hit.id : hit.classList.contains('live') ? 'LIVE' : hit.classList.contains('is-gone') ? 'gone-tape' : 'tape') : 'none';
  return {step, spot, panel, vw, vh, target: sel, side: d.dataset.side, overflowX: document.documentElement.scrollWidth > vw + 1,
    panelIn: panel.l >= 0 && panel.t >= 0 && panel.r <= vw + 0.5 && panel.b <= vh + 0.5,
    spotIn: spot.t >= -1 && spot.b <= vh + 1 && spot.l >= -1 && spot.r <= vw + 1,
    overlap: !(panel.r <= spot.l + 5 || panel.l >= spot.r - 5 || panel.b <= spot.t + 5 || panel.t >= spot.b - 5),
    focus: d.contains(document.activeElement) ? (document.activeElement.textContent || '').trim() : 'OUTSIDE:' + document.activeElement.tagName,
    title: d.querySelector('[data-tv-guide-step]:not([hidden]) h2').textContent,
    anim: getComputedStyle(d.querySelector('.rtv-guide-panel')).animationName,
    buttons: [...d.querySelectorAll('.rtv-guide-actions button:not([hidden])')].map((b) => { const cs = getComputedStyle(b); return [b.textContent, cs.color, cs.backgroundColor]; })};
});
// No screenshots in WebKit: each page.screenshot() there injects Playwright's own inline style, which the page's
// CSP style-src correctly refuses and logs as a console error (instrumentation, not the app; root-verified with
// securitypolicyviolation telemetry). Skipping the shot keeps the strict no-console-error assertion meaningful.
async function shot(c, step) {
  if (!evidence || c.name.startsWith('webkit-')) return;
  await c.page.screenshot({path: path.join(evidence, `${c.name}-${step}.png`)});
}
const playingNow = (p, ms = 15000) => p.waitForFunction(() => {
  const v = document.querySelector('#rtv-video'); const S = document.querySelector('[data-rtv]').__rtv.S;
  return S.playing && !S.lost && !v.paused && v.currentTime > 0.3;
}, null, {timeout: ms});
async function advances(p) {
  const t0 = await p.evaluate(() => document.querySelector('#rtv-video').currentTime);
  await p.waitForFunction((t) => document.querySelector('#rtv-video').currentTime > t + 0.5, t0, {timeout: 15000});
  return true;
}

async function walk(c, label, expectTargets) {
  const seen = [];
  for (let i = 0; i < 3; i++) {
    await c.page.waitForTimeout(260); // after the .2s step fade
    const g = await geo(c.page);
    seen.push(g);
    for (const [text, fg, bg] of g.buttons) assert.notEqual(fg, bg, `${label}: ${text} text visible (${fg} on ${bg})`);
    await shot(c, `${label}-step${i + 1}`);
    assert.equal(g.step, i, `${label}: step ${i + 1} visible`);
    assert(g.panelIn, `${label}: step ${i + 1} panel inside viewport ${JSON.stringify(g.panel)} ${g.vw}x${g.vh}`);
    assert(g.spotIn, `${label}: step ${i + 1} spotlight inside viewport ${JSON.stringify(g.spot)}`);
    assert(!g.overflowX, `${label}: no horizontal overflow`);
    assert.equal(g.target, expectTargets[i], `${label}: step ${i + 1} spotlights ${expectTargets[i]}`);
    assert(!g.overlap || g.side === 'over', `${label}: panel does not cover the target (${g.side})`);
    assert(!g.focus.startsWith('OUTSIDE'), `${label}: focus inside the guide`);
    if (i < 2) await c.page.click('[data-tv-guide-next]');
  }
  assert(await c.page.isVisible('[data-tv-guide-done]') && !(await c.page.isVisible('[data-tv-guide-next]')), `${label}: last step offers done`);
  return seen.map((g) => ({title: g.title, target: g.target, side: g.side, panel: g.panel, focus: g.focus, buttons: g.buttons}));
}

async function run(engine) {
  const [launcher, executablePath] = launchers[engine];
  const browser = await launcher.launch({headless: true, ...(executablePath ? {executablePath} : {})});
  const check = async (name, fn, opts) => {
    const c = await open(browser, `${engine}-${name}`, opts);
    try {
      const detail = await fn(c);
      assert.deepEqual(c.errors, [], `${name}: no page errors`);
      results.push({engine, name, ok: true, detail});
    } catch (e) { results.push({engine, name, ok: false, error: e.message, errors: c.errors}); }
    finally { await c.context.close(); }
  };

  // 1. First visit opens by itself on a phone and walks the three real controls; done remembers; nothing else changes.
  for (const [vname, viewport] of [['390', PHONE], ['1440', DESK]]) {
    await check(`first-visit-${vname}`, async (c) => {
      await c.page.goto(`${base}/tv`, {waitUntil: 'domcontentloaded'});
      await ready(c.page);
      const before = await player(c.page);
      const t0 = Date.now();
      await waitGuide(c.page);
      const openedAfter = Date.now() - t0;
      // modal arrow keys must not tune (rei-tv.js listens for ArrowUp/Down on document)
      for (const k of ['ArrowUp', 'ArrowDown', 'ArrowUp', '1', 'Enter']) if (k !== 'Enter') await c.page.keyboard.press(k);
      await c.page.mouse.click(5, viewport.height - 5); // a tap on the veil: focus may drop to body, keys must still be held
      await c.page.keyboard.press('ArrowUp');
      assert(await guideOpen(c.page), 'veil tap does not close');
      const steps = await walk(c, `first-${vname}`, ['#rtv-sound', 'tape', 'LIVE']);
      await c.page.click('[data-tv-guide-done]');
      assert(!(await guideOpen(c.page)), 'done closes');
      assert.equal(await stored(c.page), 'dismissed');
      const after = await player(c.page);
      assert(stable(before, after), `guide changed nothing: ${JSON.stringify([before, after])}`);
      await c.page.reload({waitUntil: 'domcontentloaded'}); await ready(c.page); await c.page.waitForTimeout(2500);
      assert(!(await guideOpen(c.page)), 'reload does not reopen');
      assert(await c.page.isVisible('[data-tv-guide-open]'), 'replay link shown');
      await c.page.click('[data-tv-guide-open]');
      await waitGuide(c.page, 2000);
      assert.equal((await geo(c.page)).step, 0, 'replay starts at step 1');
      await c.page.keyboard.press('Escape');
      assert(!(await guideOpen(c.page)), 'Escape closes replay');
      const focus = await c.page.evaluate(() => document.activeElement.matches('[data-tv-guide-open]'));
      assert(focus, 'focus returns to how it works');
      return {openedAfterMs: openedAfter, steps, before, after};
    }, {viewport, touch: viewport === PHONE});
  }

  // 2. Skip and Escape remember; Back does not reopen; leaving before it opens + Back never opens it (back_forward).
  await check('skip-remembered', async (c) => {
    await c.page.goto(`${base}/tv`); await waitGuide(c.page);
    await c.page.click('[data-tv-guide-skip]');
    assert.equal(await stored(c.page), 'dismissed');
    await c.page.reload(); await ready(c.page); await c.page.waitForTimeout(2500);
    assert(!(await guideOpen(c.page)));
    return {stored: 'dismissed'};
  });
  // A quick manual replay -> Skip before the automatic delay: the pending automatic open must not follow.
  await check('replay-skip-before-auto', async (c) => {
    await c.page.goto(`${base}/tv`, {waitUntil: 'domcontentloaded'}); await ready(c.page);
    await c.page.click('[data-tv-guide-open]'); await waitGuide(c.page, 2000);
    await c.page.click('[data-tv-guide-skip]');
    const opened = await c.page.evaluate(() => new Promise((res) => { let n = 0; const d = document.getElementById('rtv-guide');
      const t = setInterval(() => { if (d.open) n++; }, 25); setTimeout(() => { clearInterval(t); res(n); }, 2500); }));
    assert.equal(opened, 0, 'stays closed after the automatic delay');
    assert.equal(await stored(c.page), 'dismissed');
    return {openSamplesAfterSkip: opened};
  });
  await check('escape-back', async (c) => {
    await c.page.goto(`${base}/world`); await c.page.goto(`${base}/tv`); await waitGuide(c.page);
    await c.page.keyboard.press('Escape');
    assert(!(await guideOpen(c.page)));
    assert.equal(await stored(c.page), 'dismissed');
    await c.page.click('.rtv-back'); await c.page.waitForURL('**/world');
    await c.page.goBack(); await ready(c.page); await c.page.waitForTimeout(2500);
    assert(!(await guideOpen(c.page)), 'Back does not reopen');
    return {stored: 'dismissed'};
  });
  await check('back-forward-never-auto', async (c) => {
    await c.page.goto(`${base}/tv`); await ready(c.page);
    await c.page.click('.rtv-back'); await c.page.waitForURL('**/world'); // left before the guide's delay
    assert.equal(await stored(c.page), null, 'nothing remembered yet');
    await c.page.goBack(); await ready(c.page); await c.page.waitForTimeout(3000);
    assert(!(await guideOpen(c.page)), 'a back/forward visit never opens it');
    const nav = await c.page.evaluate(() => performance.getEntriesByType('navigation')[0].type);
    return {nav, stored: await stored(c.page)};
  });
  await check('storage-blocked', async (c) => {
    await c.page.goto(`${base}/tv`); await ready(c.page); await c.page.waitForTimeout(3000);
    assert(!(await guideOpen(c.page)), 'no nag without storage');
    assert(await c.page.isVisible('[data-tv-guide-open]'));
    await c.page.click('[data-tv-guide-open]'); await waitGuide(c.page, 2000);
    await c.page.click('[data-tv-guide-next]'); await c.page.click('[data-tv-guide-next]'); await c.page.click('[data-tv-guide-done]');
    assert(!(await guideOpen(c.page)));
    return {stored: await stored(c.page)};
  }, {init: () => { Object.defineProperty(window, 'localStorage', {get() { throw new DOMException('denied', 'SecurityError'); }}); }});

  // 3. Small and landscape screens, focus containment, reduced motion.
  for (const [vname, viewport] of [['320', {width: 320, height: 568}], ['landscape', {width: 844, height: 390}]]) {
    await check(`fit-${vname}`, async (c) => {
      await c.page.goto(`${base}/tv`); await waitGuide(c.page);
      const tabs = [];
      for (let i = 0; i < 4; i++) { await c.page.keyboard.press('Tab'); tabs.push((await geo(c.page)).focus); }
      for (let i = 0; i < 3; i++) { await c.page.keyboard.press('Shift+Tab'); tabs.push((await geo(c.page)).focus); }
      assert(tabs.every((f) => !f.startsWith('OUTSIDE')), `focus stays in the guide: ${tabs}`);
      await c.page.focus('[data-tv-guide-next]');
      const steps = await walk(c, `fit-${vname}`, ['#rtv-sound', 'tape', 'LIVE']);
      await c.page.click('[data-tv-guide-done]');
      const lock = await c.page.evaluate(() => [document.documentElement.className, getComputedStyle(document.documentElement).overflow, getComputedStyle(document.body).overflow, document.querySelectorAll('[inert]').length]);
      assert(!/rtv-lock/.test(lock[0]) && lock[1] !== 'hidden' && lock[2] !== 'hidden' && lock[3] === 0, `no leftover lock/inert: ${lock}`);
      return {tabs, steps};
    }, {viewport});
  }
  await check('reduced-motion', async (c) => {
    await c.page.goto(`${base}/tv`); await ready(c.page);
    const t0 = Date.now(); await waitGuide(c.page, 3000);
    const g = await geo(c.page);
    assert.equal(g.anim, 'none', 'no guide animation');
    return {openedAfterMs: Date.now() - t0, anim: g.anim};
  }, {reducedMotion: 'reduce'});

  // 4. After the guide the real flow still works and the picture moves: tape -> Skip -> Back -> LIVE.
  for (const [vname, viewport] of [['390', PHONE], ['1440', DESK]]) {
    await check(`player-after-guide-${vname}`, async (c) => {
      await c.page.goto(`${base}/tv`); await waitGuide(c.page);
      await c.page.click('[data-tv-guide-skip]');
      await c.page.click('#rtv-stack .rtv-tape');
      await c.page.waitForFunction(() => document.querySelector('[data-rtv]').__rtv.S.mode === 'tape');
      await playingNow(c.page); await advances(c.page);
      await c.page.click('#rtv-sqskip');
      await c.page.waitForFunction(() => document.querySelector('[data-rtv]').__rtv.S.seq.pos === 1);
      await playingNow(c.page); await advances(c.page);
      await c.page.click('#rtv-sqback');
      await c.page.waitForFunction(() => document.querySelector('[data-rtv]').__rtv.S.seq.pos === 0);
      await playingNow(c.page); await advances(c.page);
      await c.page.click('#rtv-tbar .live');
      await c.page.waitForFunction(() => document.querySelector('[data-rtv]').__rtv.S.mode === 'live');
      await playingNow(c.page); await advances(c.page);
      assert(!(await guideOpen(c.page)), 'guide stays closed while using the player');
      await shot(c, 'after-live');
      return await player(c.page);
    }, {viewport, touch: viewport === PHONE});
  }

  // Watch big (desktop) and the phone menu: the guide never stacks on top of them.
  await check('no-stack-watch-big', async (c) => {
    await c.page.goto(`${base}/tv`); await ready(c.page);
    await c.page.evaluate(() => { window.__stack = 0; setInterval(() => { if (document.getElementById('rtv-guide').open && (document.querySelector('.rtv-stage.is-big') || document.fullscreenElement)) window.__stack++; }, 50); });
    await c.page.click('#rtv-big');
    await c.page.waitForTimeout(3000);
    assert(!(await guideOpen(c.page)), 'not over Watch big');
    await c.page.click('#rtv-close');
    await waitGuide(c.page, 8000); // still unseen: it may follow once the set is small again
    assert.equal(await c.page.evaluate(() => window.__stack), 0);
    await c.page.keyboard.press('Escape');
    return {stacked: 0};
  }, {viewport: DESK, touch: false});
  await check('no-stack-menu', async (c) => {
    await c.page.goto(`${base}/tv`); await ready(c.page);
    await c.page.evaluate(() => { window.__stack = 0; setInterval(() => { if (document.getElementById('rtv-guide').open && document.getElementById('store-menu')?.open) window.__stack++; }, 50); });
    await c.page.click('.store-head .store-menu-toggle');
    await c.page.waitForTimeout(3000);
    assert(!(await guideOpen(c.page)), 'not over the menu');
    await c.page.click('.store-menu-close');
    await waitGuide(c.page, 8000);
    assert.equal(await c.page.evaluate(() => window.__stack), 0);
    return {stacked: 0};
  });
  await browser.close();
}

(async () => {
  for (const engine of engines) await run(engine);
  if (evidence) fs.writeFileSync(path.join(evidence, 'results.json'), JSON.stringify(results, null, 2));
  for (const r of results) console.log(`${r.ok ? 'ok  ' : 'FAIL'} ${r.engine} ${r.name}${r.ok ? '' : ' :: ' + r.error + (r.errors && r.errors.length ? ' :: ' + r.errors.join(' | ') : '')}`);
  const failed = results.filter((r) => !r.ok).length;
  console.log(`${results.length - failed}/${results.length} passed`);
  process.exit(failed ? 1 : 0);
})();
