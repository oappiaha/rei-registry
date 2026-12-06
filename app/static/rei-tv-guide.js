// Rei TV · first-visit guide. Optional and standalone: the TV works the same without this file.
// A native modal <dialog> (the browser makes the page inert behind it and handles Escape) spotlights the
// real controls one at a time: the sound button (or the screen when it is hidden), a question tape, and
// LIVE. It never presses, plays, mutes, tunes or changes the URL to demonstrate anything.
// Opens by itself once per browser, only after rei-tv.js has finished (data-ready) and the cabinet has
// arrived; never on a back/forward visit, a restored page, over Watch big, fullscreen or another dialog,
// and never when storage is unavailable (no nag). Skip, Done, Escape and leaving the page remember it in
// localStorage (no personal data). "how it works" replays it at any time.
(() => {
  'use strict';
  const KEY = 'rei-guide:tv-v1';
  const root = document.querySelector('[data-rtv]');
  const dlg = document.getElementById('rtv-guide');
  const replay = document.querySelector('[data-tv-guide-open]');
  if (!root || !dlg || typeof dlg.showModal !== 'function') return;

  const steps = [...dlg.querySelectorAll('[data-tv-guide-step]')];
  const dots = [...dlg.querySelectorAll('.rtv-guide-dots span')];
  const next = dlg.querySelector('[data-tv-guide-next]');
  const done = dlg.querySelector('[data-tv-guide-done]');
  const skip = dlg.querySelector('[data-tv-guide-skip]');
  const panel = dlg.querySelector('.rtv-guide-panel');
  const spot = dlg.querySelector('.rtv-guide-spot');
  const pointer = dlg.querySelector('.rtv-guide-pointer');
  const progress = dlg.querySelector('.rtv-guide-progress');
  const clamp = (n, lo, hi) => Math.max(lo, Math.min(n, hi));
  const visible = (el) => !!el && !el.hidden && !el.closest('[hidden]') && el.getClientRects().length > 0;
  const remember = () => { try { localStorage.setItem(KEY, 'dismissed'); } catch (e) { /* storage off */ } };
  const seen = () => { try { return localStorage.getItem(KEY) !== null; } catch (e) { return true; /* no storage: never nag */ } };
  let timer = 0; // the one pending automatic open; anything explicit cancels it
  const cancelAuto = () => { clearTimeout(timer); timer = 0; };

  // The step's own control when it is on screen; otherwise its fallback (sound hidden -> the screen).
  function anchorFor(step) {
    let el = null;
    for (const cand of document.querySelectorAll(step.dataset.target)) {
      if (!visible(cand)) continue;
      if (!el) el = cand;
      // A tape row scrolls sideways on phones: prefer a cassette already in view in that row.
      const row = cand.parentElement.getBoundingClientRect(); const r = cand.getBoundingClientRect();
      if (r.left >= row.left - 1 && r.right <= row.right + 1) { el = cand; break; }
    }
    const fallback = !el && step.dataset.fallback ? document.querySelector(step.dataset.fallback) : null;
    if (fallback && visible(fallback)) el = fallback;
    for (const alt of step.querySelectorAll('[data-tv-guide-when]')) alt.hidden = alt.dataset.tvGuideWhen !== (fallback && el === fallback ? 'fallback' : 'target');
    return el;
  }

  let at = 0;
  let anchor = null;
  let frame = 0;
  let opener = null;
  const observer = new ResizeObserver(() => schedule());
  observer.observe(panel);

  // Follow the anchor on scroll/resize. Never scrolls the page from here: no loop with the reader's own scroll.
  function place() {
    frame = 0;
    if (!dlg.open) return;
    const el = anchorFor(steps[at]);
    if (el !== anchor) { if (anchor) observer.unobserve(anchor); anchor = el; if (el) observer.observe(el); }
    if (!el) { dlg.close('unavailable'); return; }
    const r = el.getBoundingClientRect();
    const vw = document.documentElement.clientWidth;
    const vh = window.innerHeight;
    const gap = 14; const m = 12;
    panel.style.maxHeight = (vh - 2 * m) + 'px';
    const w = panel.offsetWidth; const h = panel.offsetHeight;
    const cx = clamp(r.left + r.width / 2 - w / 2, m, vw - w - m);
    let side; let x = cx; let y;
    if (vh - r.bottom >= h + gap + m) { side = 'below'; y = r.bottom + gap; }
    else if (r.top >= h + gap + m) { side = 'above'; y = r.top - gap - h; }
    else if (vw - r.right >= w + gap + m) { side = 'right'; x = r.right + gap; y = clamp(r.top + r.height / 2 - h / 2, m, vh - h - m); }
    else if (r.left >= w + gap + m) { side = 'left'; x = r.left - gap - w; y = clamp(r.top + r.height / 2 - h / 2, m, vh - h - m); }
    else { side = 'over'; y = r.top + r.height / 2 < vh / 2 ? vh - h - m : m; } // tiny screens: the far edge, inside the viewport
    dlg.dataset.side = side;
    panel.style.left = x + 'px';
    panel.style.top = y + 'px';
    const vert = side === 'below' || side === 'above';
    pointer.style.left = (vert ? clamp(r.left + r.width / 2, x + 14, x + w - 14) - 5 : (side === 'right' ? x - 5 : x + w - 5)) + 'px';
    pointer.style.top = (vert ? (side === 'below' ? y - 5 : y + h - 5) : clamp(r.top + r.height / 2, y + 14, y + h - 14) - 5) + 'px';
    spot.style.left = (r.left - 5) + 'px';
    spot.style.top = (r.top - 5) + 'px';
    spot.style.width = (r.width + 10) + 'px';
    spot.style.height = (r.height + 10) + 'px';
  }
  const schedule = () => { if (dlg.open && !frame) frame = requestAnimationFrame(place); };
  addEventListener('resize', schedule);
  addEventListener('scroll', (e) => { if (!(e.target instanceof Node) || !panel.contains(e.target)) schedule(); }, true);
  if (window.visualViewport) visualViewport.addEventListener('resize', schedule);

  function show(i) {
    at = i;
    steps.forEach((s, k) => { s.hidden = k !== i; });
    dots.forEach((d, k) => d.classList.toggle('on', k === i));
    const last = i === steps.length - 1;
    next.hidden = last; done.hidden = !last;
    progress.textContent = `Step ${i + 1} of ${steps.length}`;
    const el = anchorFor(steps[i]);
    if (el) { // one deliberate scroll per step, only when the control is not fully on screen
      const r = el.getBoundingClientRect();
      if (r.top < 12 || r.bottom > window.innerHeight - 12 || r.left < 0 || r.right > document.documentElement.clientWidth) {
        el.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
      }
    }
    place();
    if (dlg.open) (last ? done : next).focus({ preventScroll: true });
  }
  // Another modal, Watch big or fullscreen already owns the screen: never stack on top of it.
  const busy = () => document.hidden || !!document.fullscreenElement || !!document.querySelector('dialog[open]')
    || !!document.querySelector('.rtv-stage.is-big') || !!document.documentElement.dataset.vt;
  function open(from) {
    if (from) cancelAuto();
    if (dlg.open || busy()) return false;
    opener = from || (document.activeElement !== document.body ? document.activeElement : null);
    dlg.showModal();
    show(0);
    return true;
  }
  dlg.addEventListener('close', () => {
    cancelAuto();
    remember();
    cancelAnimationFrame(frame); frame = 0;
    if (anchor) { observer.unobserve(anchor); anchor = null; }
    const back = opener; opener = null;
    if (back && back.isConnected && typeof back.focus === 'function') back.focus({ preventScroll: true });
  });
  next.addEventListener('click', () => show(Math.min(at + 1, steps.length - 1)));
  // Remember synchronously too, so a navigation right after dismissing cannot lose it.
  done.addEventListener('click', () => { cancelAuto(); remember(); dlg.close('done'); });
  skip.addEventListener('click', () => { cancelAuto(); remember(); dlg.close('skip'); });
  dlg.addEventListener('cancel', () => { cancelAuto(); remember(); });
  // While open, no key reaches the TV's own shortcuts (arrows tune channels on document). Window capture runs
  // first even when focus has fallen to <body>. Default actions (Escape closes, Space/Enter press) still happen.
  addEventListener('keydown', (e) => {
    if (!dlg.open) return;
    e.stopPropagation();
    if (e.key !== 'Tab') return;
    const controls = [...dlg.querySelectorAll('button')].filter(visible);
    if (!controls.length) return;
    e.preventDefault();
    const i = controls.indexOf(document.activeElement); const n = controls.length;
    controls[i < 0 ? (e.shiftKey ? n - 1 : 0) : (i + (e.shiftKey ? -1 : 1) + n) % n].focus({ preventScroll: true });
  }, true);

  // Leaving the page (link, Back, bfcache) leaves the guide closed, with focus and the page as they were.
  // Remember first, synchronously: a frozen page may deliver the close event late.
  addEventListener('pagehide', () => { cancelAuto(); if (dlg.open) { remember(); dlg.close('leave'); } });
  addEventListener('pageshow', (e) => { if (e.persisted) { cancelAuto(); if (dlg.open) dlg.close('restore'); } });

  function start() {
    const tapes = root.querySelectorAll('#rtv-stack .rtv-tape').length;
    if (!tapes) return; // nothing to explain on an empty TV
    if (replay) { replay.hidden = false; replay.addEventListener('click', () => open(replay)); }
    let nav = null;
    try { nav = performance.getEntriesByType('navigation')[0] || null; } catch (e) { nav = null; }
    if (seen() || (nav && nav.type === 'back_forward')) return;
    // After the cabinet's one-time palette arrival (.9s + .1s); retry briefly if something else owns the screen.
    let tries = 0;
    const quiet = matchMedia('(prefers-reduced-motion: reduce)').matches;
    const attempt = () => {
      timer = 0;
      if (dlg.open || seen() || open(null)) return; // dismissed meanwhile (replay, another tab): never again
      if (++tries < 24) timer = setTimeout(attempt, 500);
    };
    timer = setTimeout(attempt, quiet ? 250 : 1200);
  }
  if (root.dataset.ready === '1') start();
  else {
    const mo = new MutationObserver(() => { if (root.dataset.ready === '1') { mo.disconnect(); start(); } });
    mo.observe(root, { attributes: true, attributeFilter: ['data-ready'] });
  }
})();
