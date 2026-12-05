/* Garden motion system (GARDEN_MOTION.md). Loaded synchronously in <head> so the view-transition
   hooks (pageswap/pagereveal) are registered before the first frame. No library: CSS, the Web
   Animations API and cross-document View Transitions. Without this file every page works the same.
   Rules: nothing animates if it is already on screen; nothing waits at opacity 0 for a scroll;
   prefers-reduced-motion turns off the intro, float, shake and slides (state still changes). */
(() => {
  'use strict';
  const doc = document.documentElement;
  const EASE = {out: 'cubic-bezier(.16,1,.3,1)', in: 'cubic-bezier(.7,0,.84,0)', inOut: 'cubic-bezier(.65,0,.35,1)'};
  const mq = matchMedia('(prefers-reduced-motion: reduce)');
  const reduced = () => mq.matches;
  const store = {
    get: (k) => { try { return sessionStorage.getItem(k); } catch (e) { return null; } },
    set: (k, v) => { try { sessionStorage.setItem(k, v); } catch (e) { /* storage off */ } },
    drop: (k) => { try { sessionStorage.removeItem(k); } catch (e) { /* ignore */ } },
  };
  const NAV = 'rei:nav';
  // WebKit can complete named cross-document transitions while painting their new
  // layers blank. Keep tab navigation instant on that engine until its renderer
  // passes the captured-frame regression; other motion remains enabled. iOS Chrome
  // and Firefox also use WebKit (CriOS/FxiOS, not desktop Chrome/Chromium).
  const webkitTabFallback = /AppleWebKit/.test(navigator.userAgent)
    && !/(Chrome|Chromium|Edg|OPR)\//.test(navigator.userAgent);

  const navEntry = () => { try { return performance.getEntriesByType('navigation')[0] || null; } catch (e) { return null; } };
  const backForward = () => { const n = navEntry(); return !!n && n.type === 'back_forward'; };

  /* ---------- small motion helpers (spec section 3) ---------- */
  function burst(host, {n = 8, dist = 22, size = 4, color = '#0b0b0b'} = {}) {
    if (reduced() || !host || !host.animate) return;
    if (getComputedStyle(host).position === 'static') host.style.position = 'relative';
    for (let k = 0; k < n; k++) {
      const d = document.createElement('i');
      d.className = 'burst-dot';
      d.setAttribute('aria-hidden', 'true');
      d.style.width = d.style.height = size + 'px';
      d.style.margin = (-size / 2) + 'px';
      d.style.background = color;
      host.append(d);
      const a = (k / n) * Math.PI * 2 + Math.random() * 0.3;
      const anim = d.animate([
        {transform: 'translate(0,0) scale(1)', opacity: 1},
        {transform: `translate(${Math.cos(a) * dist}px,${Math.sin(a) * dist}px) scale(.2)`, opacity: 0},
      ], {duration: 520, easing: EASE.out});
      anim.onfinish = anim.oncancel = () => d.remove();
    }
  }
  function shake(el, amp = 1) {
    if (reduced() || !el || !el.animate) return;
    el.style.transformOrigin = '50% 85%';
    const anim = el.animate([0, -6, 5, -3.5, 2, -1, 0].map((r) => ({transform: `rotate(${r * amp}deg)`})),
      {duration: 520, easing: 'cubic-bezier(.3,.7,.4,1)'});
    anim.onfinish = anim.oncancel = () => { el.style.transformOrigin = ''; if (!el.getAttribute('style')) el.removeAttribute('style'); };
  }
  function pop(el, to = 1.35) {
    if (reduced() || !el || !el.animate) return;
    el.animate([{transform: 'scale(1)'}, {transform: `scale(${to})`}, {transform: 'scale(1)'}], {duration: 380, easing: EASE.out});
  }
  // box: <span class="cnt" data-n="3"><span>3</span></span>. The number lives in box.dataset.n and is
  // set at once on every change, so callers never read the transient "old+new" text of a roll.
  // Rolls up when the number grows, down when it shrinks; an overlapping roll cancels the previous
  // one and starts from the number then on screen, leaving exactly one digit span behind.
  const countOf = (box) => {
    if (!box) return 0;
    const n = Number(box.dataset.n);
    return Number.isFinite(n) ? n : (parseInt(box.textContent, 10) || 0);
  };
  function rollCount(box, to, {quiet = false} = {}) {
    if (!box) return;
    to = Math.max(0, Math.round(Number(to) || 0));
    const from = countOf(box);
    box.dataset.n = String(to);
    for (const el of box.children) el.getAnimations().forEach((a) => a.cancel());
    const nu = document.createElement('span');
    nu.textContent = String(to);
    if (from === to || quiet || reduced() || !nu.animate) { box.replaceChildren(nu); return; }
    const up = to > from;
    const old = document.createElement('span');
    old.textContent = String(from);
    old.setAttribute('aria-hidden', 'true');
    nu.className = 'cnt-in';
    box.replaceChildren(old, nu);
    const out = old.animate([{transform: 'none'}, {transform: `translateY(${up ? -100 : 100}%)`}], {duration: 360, easing: EASE.out, fill: 'forwards'});
    out.onfinish = () => old.remove();
    const inn = nu.animate([{transform: `translateY(${up ? 100 : -100}%)`}, {transform: 'none'}], {duration: 360, easing: EASE.out});
    inn.onfinish = () => nu.removeAttribute('class');
  }
  // Wrap the leading number of an element's text in a rolling counter box (text stays identical).
  function counter(el) {
    if (!el) return null;
    const existing = el.querySelector(':scope > .cnt');
    if (existing) return existing;
    const node = el.firstChild;
    if (!node || node.nodeType !== 3) return null;
    const m = /^(\s*)(\d+)/.exec(node.data);
    if (!m) return null;
    const box = document.createElement('span');
    box.className = 'cnt';
    box.dataset.n = m[2];
    const digits = document.createElement('span');
    digits.textContent = m[2];
    box.append(digits);
    node.data = node.data.slice(m[0].length);
    el.insertBefore(box, node);
    if (m[1]) el.insertBefore(document.createTextNode(m[1]), box);
    return box;
  }

  /* ---------- where a navigation is going (kept for the next page in sessionStorage) ---------- */
  const tabOf = (path) => (/^\/(garden|v\/|world(?:\/|$)|tv(?:\/|$)|journal(?:\/|$))/.test(path) ? 0 : path === '/atlas' ? 1 : path === '/you' ? 2 : -1);
  const isRei = (path) => /^\/v\/[^/]+$/.test(path);
  const isGarden = (path) => /^\/garden\/[^/]+$/.test(path);
  const slugOf = (path) => decodeURIComponent(path.split('/')[2] || '');
  const GARDEN_PLACE = 'rei:garden-place';
  const TAB_PLACES = 'rei:tab-places';
  const scrollableTab = (path) => isGarden(path) || path === '/world' || path === '/journal' || path === '/you';
  function tabPlaces() {
    try { const places = JSON.parse(store.get(TAB_PLACES) || '{}'); return places && typeof places === 'object' && !Array.isArray(places) ? places : {}; }
    catch (e) { return {}; }
  }
  function savedPosition(path) {
    const y = tabPlaces()[path];
    return scrollableTab(path) && Number.isFinite(y) && y >= 0 ? y : null;
  }
  function gardenPlace() {
    try {
      const place = JSON.parse(store.get(GARDEN_PLACE) || 'null');
      return place && /^\/garden\/[a-zA-Z0-9_-]+$/.test(place.path)
        && Number.isFinite(place.y) && place.y >= 0 ? place : null;
    } catch (e) { return null; }
  }
  function rememberGarden() {
    if (isGarden(location.pathname)) store.set(GARDEN_PLACE, JSON.stringify({path: location.pathname, y: scrollY}));
    if (scrollableTab(location.pathname)) {
      const places = tabPlaces();
      places[location.pathname] = scrollY;
      // Scroll offsets only: never persist account data, content or pull state.
      store.set(TAB_PLACES, JSON.stringify(places));
    }
  }
  addEventListener('pagehide', rememberGarden);
  let pending = null; // {kind, dir, slug, from, to, at, img}

  function intentFor(fromPath, toPath, link) {
    const rec = {kind: 'page', dir: 'forward', from: fromPath, to: toPath, at: Date.now()};
    // The shop is a separate application with its own navigation lifecycle. Even
    // when a review proxy places both apps on one origin, do not capture it here.
    if (link?.hasAttribute('data-native-navigation')) {
      rec.kind = 'native';
    } else if (isGarden(fromPath) && isRei(toPath)) {
      rec.kind = 'hero';
      rec.slug = slugOf(toPath);
    } else if (isRei(fromPath) && (isGarden(toPath) || toPath === '/garden')) {
      rec.kind = 'hero-back';
      rec.slug = slugOf(fromPath);
    } else if (isRei(fromPath) && isRei(toPath) && link && link.closest('.also-list')) {
      rec.kind = 'also';
    } else {
      const a = tabOf(fromPath), b = tabOf(toPath);
      if (b >= 0 && a !== b && (link ? !!link.closest('.registry-nav') || a >= 0 : a >= 0)) {
        rec.kind = 'tab';
        rec.dir = a > b ? 'back' : 'forward';
        rec.fromTab = a;
        rec.toTab = b;
      }
    }
    return rec;
  }
  function remember(rec) {
    const {img, ...plain} = rec;
    store.set(NAV, JSON.stringify(plain));
  }
  document.addEventListener('click', (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest && event.target.closest('a[href]');
    if (!link || (link.target && link.target !== '_self') || link.hasAttribute('download')) return;
    const url = new URL(link.href, location.href);
    if (url.origin !== location.origin) return;
    if (link.closest('.registry-nav') && url.pathname === location.pathname && !url.search && !url.hash) { event.preventDefault(); return; }
    rememberGarden();
    const rec = intentFor(location.pathname, url.pathname, link);
    rec.img = link.querySelector('img');
    pending = rec;
    remember(rec);
  }, true);
  // Let other scripts (records.js) declare a navigation they start themselves.
  function declare(toPath, link) {
    const rec = intentFor(location.pathname, toPath, link);
    pending = rec;
    remember(rec);
    return rec;
  }
  // Leaving a rei page by any route (link, back button, tab): the Garden must not replay its intro.
  addEventListener('pagehide', () => {
    if (!isRei(location.pathname)) return;
    let rec = null;
    try { rec = JSON.parse(store.get(NAV) || 'null'); } catch (e) { rec = null; }
    if (!rec || rec.from !== location.pathname || Date.now() - rec.at > 2000) {
      store.set(NAV, JSON.stringify({kind: 'leave-rei', dir: 'forward', from: location.pathname, slug: slugOf(location.pathname), at: Date.now()}));
    }
  });

  function readIntent() {
    let rec = null;
    try { rec = JSON.parse(store.get(NAV) || 'null'); } catch (e) { rec = null; }
    store.drop(NAV);
    if (!rec || typeof rec.at !== 'number' || Date.now() - rec.at > 30000) return null;
    return rec;
  }

  const named = new Set();
  function nameIt(el, name) { if (!el) return; el.style.viewTransitionName = name; named.add(el); }
  function nameTabHeader() {
    const head = document.querySelector('.site-head');
    const box = head?.getBoundingClientRect();
    // Never resurrect a scrolled-off header at Atlas's zero-height header box.
    if (box && box.height > 0 && box.bottom > 0 && box.top < innerHeight) nameIt(head, 'site-head');
  }
  function clearNames() {
    for (const el of named) { el.style.viewTransitionName = ''; if (!el.getAttribute('style')) el.removeAttribute('style'); }
    named.clear();
    delete doc.dataset.vt;
    delete doc.dataset.navDir;
  }
  const cardImg = (slug) => {
    for (const link of document.querySelectorAll('.collection .rei-link')) {
      if (slugOf(new URL(link.href, location.href).pathname) === slug) return link.querySelector('img');
    }
    return null;
  };
  const heroImg = () => document.querySelector('.rei-hero');

  // Old page, just before it is captured.
  addEventListener('pageswap', (event) => {
    const vt = event.viewTransition;
    // Skipping the capture (intro / Safari tabs) rejects ready, by design.
    if (vt) { vt.ready.catch(() => {}); vt.updateCallbackDone.catch(() => {}); }
    if (!vt) { pending = null; return; }
    let rec = pending && Date.now() - pending.at < 5000 ? pending : null;
    const act = event.activation;
    if (act && act.entry && act.entry.url) {
      const to = new URL(act.entry.url).pathname;
      if (!rec || rec.to !== to) {
        rec = intentFor(location.pathname, to, null);
        remember(rec);
      }
    }
    pending = null;
    if (!rec) return;
    if (rec.kind === 'native') {
      vt.skipTransition();
      store.drop(NAV);
      clearNames();
      return;
    }
    if (rec.kind === 'tab' && webkitTabFallback) {
      vt.skipTransition();
      clearNames();
      return;
    }
    doc.dataset.vt = rec.kind;
    doc.dataset.navDir = rec.dir;
    if (rec.kind === 'tab') nameTabHeader();
    if (rec.kind === 'hero') nameIt((rec.img && rec.img.isConnected && rec.img) || cardImg(rec.slug), 'rei-hero');
    if (rec.kind === 'hero-back') nameIt(heroImg(), 'rei-hero');
    vt.finished.then(clearNames, clearNames);
  });

  /* ---------- tab indicator ---------- */
  function tabInk(fromIndex) {
    const nav = document.querySelector('.registry-nav');
    if (!nav) return;
    const links = [...nav.querySelectorAll(':scope > a')];
    const current = links.findIndex((a) => a.getAttribute('aria-current') === 'page');
    let ink = nav.querySelector('.tab-ink');
    if (!ink) {
      ink = document.createElement('span');
      ink.className = 'tab-ink';
      ink.setAttribute('aria-hidden', 'true');
      nav.append(ink);
    }
    const place = (i) => {
      const a = links[i];
      ink.style.width = a.offsetWidth + 'px';
      ink.style.transform = `translateX(${a.offsetLeft}px)`;
    };
    if (current < 0) { ink.classList.remove('is-set'); return; }
    doc.classList.add('has-tab-ink');
    ink.classList.add('is-set');
    if (fromIndex >= 0 && fromIndex !== current && links[fromIndex] && !reduced()) {
      ink.classList.remove('is-moving');
      place(fromIndex);
      void ink.offsetWidth;
      ink.classList.add('is-moving');
    }
    place(current);
    if (!nav.dataset.inkWatch) {
      nav.dataset.inkWatch = '1';
      let lastW = innerWidth;
      addEventListener('resize', () => {
        if (innerWidth === lastW) return; // mobile toolbars resize height only: keep the slide going
        lastW = innerWidth;
        ink.classList.remove('is-moving');
        place(links.findIndex((a) => a.getAttribute('aria-current') === 'page'));
      });
      if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => { const i = links.findIndex((a) => a.getAttribute('aria-current') === 'page'); if (i >= 0) place(i); });
    }
  }

  /* ---------- Garden intro: "Flash Array" (spec section 1) ---------- */
  const introSlug = doc.dataset.gardenIntro || '';
  const introKey = introSlug && 'rei:intro:' + introSlug;
  // Persist per event across tabs and browser restarts. Reserve before preload so
  // an early skip, interruption or failed load cannot keep replaying the welcome.
  // Promote the old tab-session marker for guests who already saw this event.
  function claimIntro() {
    try {
      if (localStorage.getItem(introKey)) return false;
      if (store.get(introKey)) { localStorage.setItem(introKey, '1'); return false; }
      localStorage.setItem(introKey, '1');
      return localStorage.getItem(introKey) === '1';
    } catch (e) {
      // Without durable storage, show the Garden immediately rather than nagging.
      return false;
    }
  }
  let introResolve;
  const introDone = new Promise((resolve) => { introResolve = resolve; });
  let introPlayed = false;
  let coverTimer = 0;
  // Decided synchronously in <head>, before the first frame, so the page never flashes first.
  let introWanted = false;
  if (introSlug) {
    let rec = null;
    try { rec = JSON.parse(store.get(NAV) || 'null'); } catch (e) { rec = null; }
    const fromRei = !!rec && typeof rec.from === 'string' && isRei(rec.from) && Date.now() - rec.at < 30000;
    const returningTab = !!rec && rec.kind === 'tab' && gardenPlace()?.path === location.pathname;
    introWanted = !returningTab && !reduced() && !backForward() && !fromRei && !!Image.prototype.decode && claimIntro();
  }
  function releaseCover() { clearTimeout(coverTimer); doc.classList.remove('gi-pending'); }
  if (introWanted) {
    doc.classList.add('gi-pending');
    // Safety: whatever happens, the page is never held under the cover for more than 2.5s.
    coverTimer = setTimeout(() => { if (!introPlayed) { introWanted = false; releaseCover(); introResolve(false); } }, 2500);
  } else {
    introResolve(false);
  }

  const wait = (ms, signal) => new Promise((resolve, reject) => {
    if (signal.aborted) { reject(new DOMException('skip', 'AbortError')); return; }
    const t = setTimeout(resolve, ms);
    signal.addEventListener('abort', () => { clearTimeout(t); reject(new DOMException('skip', 'AbortError')); }, {once: true});
  });

  async function playIntro(data, titleEl) {
    const groups = (data.groups || []).filter((g) => g && g.images && g.images.length);
    const ctl = new AbortController();
    const {signal} = ctl;
    // Tap or key during the preload gate also means "just show me the page".
    const early = (e) => { if (e.type === 'pointerdown' || ['Escape', 'Enter', ' '].includes(e.key)) ctl.abort(); };
    addEventListener('pointerdown', early, true);
    addEventListener('keydown', early, true);
    const imgs = groups.flatMap((g) => g.images).map((src) => Object.assign(new Image(), {src, decoding: 'async'}));
    const ready = await Promise.race([
      Promise.all(imgs.map((i) => i.decode())).then(() => true, () => false),
      new Promise((r) => setTimeout(() => r(false), 1200)),
    ]);
    removeEventListener('pointerdown', early, true);
    removeEventListener('keydown', early, true);
    if (signal.aborted || !introWanted) { doc.dataset.introResult = signal.aborted ? 'skipped-early' : 'preload-timeout'; return false; }
    store.set(introKey, '1');
    introPlayed = true;
    doc.dataset.introResult = 'playing';
    doc.dataset.introImages = ready && groups.length ? 'ready' : 'text-fallback';

    const ov = document.createElement('div');
    ov.className = 'gi is-dark';
    ov.setAttribute('aria-hidden', 'true');
    ov.setAttribute('role', 'presentation');
    const stage = document.createElement('div'); stage.className = 'gi-stage';
    const frame = document.createElement('div'); frame.className = 'gi-frame';
    const label = document.createElement('div'); label.className = 'gi-label';
    stage.append(frame, label);
    const skipBtn = document.createElement('button');
    skipBtn.type = 'button'; skipBtn.className = 'gi-skip'; skipBtn.tabIndex = -1; skipBtn.textContent = 'skip';
    ov.append(stage, skipBtn);
    document.body.append(ov);
    doc.classList.add('gi-lock');
    releaseCover();

    const skip = () => { if (!signal.aborted) { doc.dataset.introResult = 'skipped'; ctl.abort(); } };
    ov.addEventListener('click', skip);
    const onKey = (e) => { if (['Escape', 'Enter', ' '].includes(e.key)) { e.preventDefault(); skip(); } };
    addEventListener('keydown', onKey, true);
    const line = (cls, text) => { const d = document.createElement('div'); d.className = cls; d.textContent = text; return d; };

    let flashed = false;
    try {
      if (data.vip) {
        stage.replaceChildren(line('gi-title', 'rei by Rei'), line('gi-welcome', 'VIP'));
        await wait(900, signal);
        stage.replaceChildren(frame, label);
      } else {
        await wait(450, signal);
      }
      ov.classList.remove('is-dark');
      for (const g of (ready ? groups : [])) {
        label.textContent = g.style;
        for (let i = 0; i < g.images.length; i++) {
          frame.replaceChildren(Object.assign(imgs.shift() || new Image(), {alt: ''}));
          await wait(g.ms * 2, signal);
        }
        // black frame between groups, inside the centred image frame only
        frame.replaceChildren(); label.textContent = '';
        frame.classList.add('is-black');
        await wait(60, signal);
        frame.classList.remove('is-black');
      }
      ov.classList.add('is-dark');
      const title = line('gi-title', 'The Garden'); title.hidden = true;
      stage.replaceChildren(line('gi-welcome', 'Welcome to'), title);
      await wait(450, signal);
      title.hidden = false;
      await wait(900, signal);
      stage.replaceChildren(line('gi-date', data.date || ''), line('gi-welcome', data.city || ''));
      await wait(1000, signal);
      // Hold the black door, then fade it away into the ready Garden.
      stage.replaceChildren();
      ov.classList.add('is-flash'); flashed = true;
      await wait(200, signal);
      doc.dataset.introResult = 'complete';
    } catch (e) {
      if (e.name !== 'AbortError') throw e;
    } finally {
      removeEventListener('keydown', onKey, true);
      ov.remove();
      doc.classList.remove('gi-lock');
      if (flashed && !signal.aborted) {
        const popLayer = document.createElement('div');
        popLayer.className = 'gi-pop';
        document.body.append(popLayer);
        const fade = popLayer.animate([{opacity: 1}, {opacity: 0}], {duration: 600, easing: EASE.out});
        // The reveal is part of the intro, not a detached effect. Native dialogs sit
        // above every z-index: resolving early makes onboarding jump over this fade.
        let safety;
        await Promise.race([
          fade.finished.catch(() => {}),
          new Promise(resolve => { safety = setTimeout(resolve, 1000); }),
        ]);
        clearTimeout(safety);
        fade.cancel();
        popLayer.remove();
      }
      if (titleEl) titleEl.focus({preventScroll: true});
    }
    return true;
  }

  /* ---------- Garden grid entrance: first visit only, first 8 cards in view (section 2) ---------- */
  function gridEntrance(slug, allowed) {
    const key = 'rei:grid-seen:' + slug;
    const seen = store.get(key);
    store.set(key, '1');
    if (!allowed || seen || reduced()) return;
    const vh = innerHeight;
    const cards = [...document.querySelectorAll('.collection > .rei-card')];
    const shown = cards.filter((c) => c.getBoundingClientRect().top < vh).slice(0, 8);
    shown.forEach((c, i) => c.animate(
      [{opacity: 0, transform: 'translateY(10px)'}, {opacity: 1, transform: 'none'}],
      {duration: 420, delay: i * 30, easing: EASE.out, fill: 'backwards'}));
    doc.dataset.gridEntrance = String(shown.length);
  }

  /* ---------- rei page arrival from the grid (section 5a) ---------- */
  function reiArrival(fromGrid, vt) {
    const wrap = document.querySelector('.rei-hero-wrap');
    const float = () => { if (wrap) wrap.classList.add('is-floating'); };
    if (!fromGrid || reduced()) { float(); return; }
    doc.dataset.reiArrival = 'grid';
    const blocks = [
      ...document.querySelectorAll('.record-body > .record-note, .record-body > h1, .record-body dl.rec > div, .record-body > .designer-notes, .record-body > .room-line, .record-body > .record-actions, main > .also'),
    ].slice(0, 12);
    blocks.forEach((el, i) => el.animate(
      [{opacity: 0, transform: 'translateY(10px)'}, {opacity: 1, transform: 'none'}],
      {duration: 520, delay: 300 + i * 45, easing: EASE.out, fill: 'backwards'}));
    doc.classList.add('rei-arrive');
    setTimeout(() => doc.classList.remove('rei-arrive'), 1600);
    if (vt) vt.finished.then(float, float); else setTimeout(float, 700);
  }

  /* ---------- first frame of each page ---------- */
  let booted = false;
  function boot(vt) {
    if (booted) return;
    booted = true;
    const rec = readIntent();
    const path = location.pathname;
    if (vt && reduced()) vt.skipTransition();
    if (vt && rec && rec.kind === 'tab') {
      doc.dataset.vt = 'tab';
      doc.dataset.navDir = rec.dir;
    }
    // Tabs are document navigations: retain the event and scroll position instead of
    // treating every return as a new Garden visit. Never cache authentication or pulls.
    const place = gardenPlace();
    const gardenPath = isGarden(path) ? path : place?.path;
    if (gardenPath) document.querySelectorAll('.registry-nav a[href="/garden"]').forEach((link) => { link.href = gardenPath; });
    const y = savedPosition(path) ?? (place?.path === path ? place.y : null);
    const returningTab = !!rec && rec.kind === 'tab' && y !== null;
    if (returningTab) {
      const restore = () => window.scrollTo({top: y, behavior: 'instant'});
      restore();
      if (document.readyState !== 'complete') addEventListener('pageshow', (event) => { if (!event.persisted) restore(); }, {once: true});
    }
    if (vt && rec && rec.kind === 'tab') nameTabHeader();
    tabInk(vt && rec && rec.kind === 'tab' ? rec.fromTab : -1);

    if (isGarden(path) && document.querySelector('main.mode-garden')) {
      const slug = slugOf(path);
      const title = document.getElementById('garden-title');
      if (vt && rec && (rec.kind === 'hero-back' || rec.kind === 'leave-rei') && rec.slug) {
        const img = cardImg(rec.slug);
        if (img) {
          const box = img.getBoundingClientRect();
          if (box.bottom < 0 || box.top > innerHeight) img.closest('.rei-card').scrollIntoView({block: 'center'});
          doc.dataset.vt = 'hero-back';
          nameIt(img, 'rei-hero');
        }
      }
      if (introWanted) {
        if (vt) vt.skipTransition();
        let data = null;
        try { data = JSON.parse(document.getElementById('garden-intro-data').textContent); } catch (e) { data = null; }
        if (!data) { introWanted = false; releaseCover(); introResolve(false); gridEntrance(slug, true); }
        else {
          playIntro(data, title).then((played) => {
            releaseCover();
            if (!played) gridEntrance(slug, true); else store.set('rei:grid-seen:' + slug, '1');
            introResolve(played);
          }, () => { releaseCover(); introResolve(false); });
        }
      } else {
        gridEntrance(slug, !returningTab && !vt && !backForward() && !(rec && rec.from && isRei(rec.from)));
      }
    }
    if (isRei(path) && document.querySelector('main.mode-colorway')) {
      const fromGrid = !!rec && rec.kind === 'hero' && rec.slug === slugOf(path);
      if (vt && fromGrid) { doc.dataset.vt = 'hero'; nameIt(heroImg(), 'rei-hero'); }
      if (rec && rec.kind === 'also' && !reduced()) {
        const area = document.querySelector('.record');
        if (area) area.animate([{opacity: 0}, {opacity: 1}], {duration: 420, easing: EASE.out, fill: 'backwards'});
        const wrap = document.querySelector('.rei-hero-wrap');
        if (wrap) wrap.classList.add('is-floating');
      } else {
        reiArrival(fromGrid, vt);
      }
    }
    if (vt) vt.finished.then(clearNames, clearNames);
  }
  addEventListener('pagereveal', (event) => {
    const vt = event.viewTransition || null;
    if (vt) { vt.ready.catch(() => {}); vt.updateCallbackDone.catch(() => {}); }
    if (booted) {
      // Restored from the back/forward cache: the page was already on screen. Clear leftovers only.
      clearNames();
      document.querySelectorAll('.record, .rei-card').forEach((el) => el.getAnimations().forEach((a) => a.cancel()));
      if (vt) vt.skipTransition();
      return;
    }
    // The transition kind is decided now, before the new page is captured, even if parsing goes on.
    if (vt) {
      let rec = null;
      try { rec = JSON.parse(store.get(NAV) || 'null'); } catch (e) { rec = null; }
      if (rec && rec.kind === 'tab' && Date.now() - rec.at < 30000) { doc.dataset.vt = 'tab'; doc.dataset.navDir = rec.dir; }
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => boot(vt), {once: true});
    else boot(vt);
  });
  if (!('onpagereveal' in window)) document.addEventListener('DOMContentLoaded', () => boot(null), {once: true});

  window.reiMotion = {EASE, reduced, store, burst, shake, pop, rollCount, counter, countOf, declare, introDone};
})();
