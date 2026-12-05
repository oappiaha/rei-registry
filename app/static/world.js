/* The World (/world). Reads the JSON block in the page and draws: season, films row, the Rei TV
   doorway, the vertical gallery archive (rail / chips / scrollspy) and the shared lightbox.
   No libraries, no inline handlers, no innerHTML with content: text goes through textContent and
   styles through the CSSOM, so the page works under `script-src 'self'; style-src 'self'`.
   Independent of any /tv script: the doorway carries its own tiny broadcast schedule. */

const doc = document;
const mqMotion = matchMedia('(prefers-reduced-motion: reduce)');
const reduced = () => mqMotion.matches;
const NS = 'http://www.w3.org/2000/svg';

/* ---------- tiny helpers ---------- */
const str = (v) => (typeof v === 'string' ? v.trim() : '');
const arr = (v) => (Array.isArray(v) ? v : []);
const num = (v) => (typeof v === 'number' && isFinite(v) ? v : 0);
const aspectOf = (v) => (/^\d{1,3}\/\d{1,3}$/.test(str(v)) ? str(v) : '4/5');
const ratio = (a) => { const [w, h] = a.split('/').map(Number); return h ? w / h : 0.8; };
const focusOf = (v) => (/^[\d.]+%? [\d.]+%?$|^(center|top|bottom|left|right)( (center|top|bottom|left|right))?$/.test(str(v)) ? str(v) : '50% 50%');
const pad2 = (n) => String(n).padStart(2, '0');
// A story's video: only https embeds on the two hosts the page's CSP frame-src allows. Anything else is ignored.
function embedOf(raw) {
  let u; try { u = new URL(str(raw)); } catch (e) { return null; }
  if (u.protocol !== 'https:' || u.username || u.password || u.port) return null;
  if (u.hostname === 'www.youtube-nocookie.com' && /^\/embed\/[A-Za-z0-9_-]{6,20}$/.test(u.pathname)) return { provider: 'youtube', href: u.href };
  if (u.hostname === 'player.vimeo.com' && /^\/video\/\d{1,12}$/.test(u.pathname)) return { provider: 'vimeo', href: u.href };
  return null;
}

function h(tag, props, ...kids) {
  const n = doc.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === 'class') n.className = v;
    else if (k === 'text') n.textContent = v;
    else if (k === 'vars') for (const [name, val] of Object.entries(v)) n.style.setProperty(name, val);
    else if (k === 'data') for (const [name, val] of Object.entries(v)) n.dataset[name] = val;
    else n.setAttribute(k, v === true ? '' : v);
  }
  for (const k of kids.flat()) if (k) n.append(k);
  return n;
}
function svg(tag, attrs, ...kids) {
  const n = doc.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) n.setAttribute(k, v);
  for (const k of kids) n.append(k);
  return n;
}
const playIcon = () => svg('svg', { viewBox: '0 0 24 24', width: 18, height: 18, focusable: 'false', 'aria-hidden': 'true' }, svg('path', { d: 'M8 5.5v13l11-6.5z', fill: 'currentColor' }));

function timecode(sec) {
  sec = Math.max(0, Math.round(sec));
  const hh = Math.floor(sec / 3600), mm = Math.floor((sec % 3600) / 60), ss = sec % 60;
  return hh ? `${hh}:${pad2(mm)}:${pad2(ss)}` : `${mm}:${pad2(ss)}`;
}
function words(n) {
  return ['no', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine'][n] || String(n);
}

/* ---------- boot ---------- */
function readBoot() {
  let raw = {};
  try { raw = JSON.parse(doc.getElementById('world-data')?.textContent || '{}') || {}; } catch (e) { raw = {}; }
  const c = raw.content && typeof raw.content === 'object' ? raw.content : {};
  const s = c.season && typeof c.season === 'object' ? c.season : null;
  const season = s ? {
    id: str(s.id), kicker: str(s.kicker), title: str(s.title), intro: str(s.intro),
    hero: { src: str(s.hero?.src), alt: str(s.hero?.alt), focus: focusOf(s.hero?.focus) },
    campaign: arr(s.campaign).map((x) => ({ src: str(x?.src), alt: str(x?.alt), caption: str(x?.caption) })).filter((x) => x.src).slice(0, 3),
    films: arr(s.films).map(str).filter(Boolean),
    doorwayChannel: str(s.doorwayChannel) || 'vignettes',
  } : null;
  const channels = arr(c.channels).map((x, i) => ({
    id: str(x?.id), number: num(x?.number) || i + 1, name: str(x?.name), tagline: str(x?.tagline),
    films: arr(x?.films).map(str).filter(Boolean),
  })).filter((x) => x.id).sort((a, b) => a.number - b.number);
  const films = new Map(arr(c.films).map((f) => [str(f?.id), {
    id: str(f?.id), title: str(f?.title), channel: str(f?.channel), duration: num(f?.duration),
    src: str(f?.src), poster: str(f?.poster),
  }]).filter(([id]) => id));
  const stories = arr(c.stories).map((x, i) => ({
    id: str(x?.id) || `room-${i + 1}`, title: str(x?.title), place: str(x?.place), date: str(x?.date),
    dateLabel: str(x?.dateLabel), body: typeof x?.body === 'string' ? x.body.trim() : '', quote: str(x?.quote),
    url: /^\/(world|journal)\/[a-z0-9]+(?:-[a-z0-9]+)*$/.test(str(x?.url)) ? str(x.url) : '',
    poster: str(x?.videoPoster), embed: embedOf(x?.embedUrl), videoAspect: /^\d{1,2}\/\d{1,2}$/.test(str(x?.videoAspect)) ? str(x.videoAspect) : '',
    photos: arr(x?.photos).map((p) => ({
      src: str(p?.src), alt: str(p?.alt), aspect: aspectOf(p?.aspect), caption: str(p?.caption), showQuote: p?.showQuote === true,
    })).filter((p) => p.src),
    order: i,
  }));
  // newest first; undated rooms keep their given order after the dated ones
  stories.sort((a, b) => (a.date && b.date ? (a.date < b.date ? 1 : a.date > b.date ? -1 : 0) : a.date ? -1 : b.date ? 1 : 0) || a.order - b.order);
  // root nests these inside content; a separate context var wins if present
  const serverNow = num(raw.serverNow) || num(c.serverNow), epochMs = num(raw.epochMs) || num(c.epochMs) || Date.UTC(2026, 0, 1, 5);
  return { season, channels, films, stories, serverNow, epochMs, isAdmin: raw.isAdmin === true };
}

/* ---------- the broadcast clock (doorway only) ---------- */
// Same fixed epoch for everyone. The viewer's clock is corrected by the server's time at response.
function clockSkew(serverNow) {
  if (!serverNow) return 0;
  let at = Date.now();
  try {
    const nav = performance.getEntriesByType('navigation')[0];
    if (nav && performance.timeOrigin) at = performance.timeOrigin + (nav.responseStart || 0);
  } catch (e) { /* fall back to now */ }
  return serverNow - at;
}
function airingAt(films, t) {
  const list = films.filter((f) => f.duration > 0);
  const loop = list.reduce((n, f) => n + f.duration, 0);
  if (!loop) return null;
  let x = ((t % loop) + loop) % loop;
  const loopStart = t - x;
  let acc = 0;
  for (let i = 0; i < list.length; i++) {
    if (x < list[i].duration) return { film: list[i], offset: x, end: loopStart + acc + list[i].duration };
    x -= list[i].duration; acc += list[i].duration;
  }
  return { film: list[0], offset: 0, end: loopStart + loop + list[0].duration };
}

/* ---------- lightbox ---------- */
const Lightbox = (() => {
  let root, track, cap, count, prevBtn, nextBtn, zoomBtn, closeBtn;
  let set = [], idx = 0, trigger = null, locked = 0, raf = 0, dragged = false, trackWidth = 0;

  function build() {
    closeBtn = h('button', { type: 'button', class: 'wd-lb-close' }, 'Close');
    zoomBtn = h('button', { type: 'button', class: 'wd-lb-zoom', 'aria-pressed': 'false' }, 'Zoom');
    count = h('span', { class: 'wd-lb-count', 'aria-live': 'polite', 'aria-atomic': 'true' });
    track = h('div', { class: 'wd-lb-track' });
    cap = h('p', { class: 'wd-lb-cap', 'aria-live': 'polite' });
    prevBtn = h('button', { type: 'button', 'aria-label': 'Previous image' }, '←');
    nextBtn = h('button', { type: 'button', 'aria-label': 'Next image' }, '→');
    root = h('div', { class: 'wd-lb', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Image viewer', hidden: true },
      h('div', { class: 'wd-lb-top' }, count, h('div', { class: 'wd-lb-tools' }, zoomBtn, closeBtn)),
      track,
      h('div', { class: 'wd-lb-bot' }, cap, h('div', { class: 'wd-lb-nav' }, prevBtn, nextBtn)));
    doc.body.append(root);

    closeBtn.addEventListener('click', close);
    prevBtn.addEventListener('click', () => go(idx - 1));
    nextBtn.addEventListener('click', () => go(idx + 1));
    zoomBtn.addEventListener('click', () => toggleZoom(slideAt(idx)));
    track.addEventListener('scroll', onScroll, { passive: true });
    track.addEventListener('click', onClick);
    track.addEventListener('wheel', onWheel, { passive: false });
    track.addEventListener('pointerdown', onPointerDown);
    doc.addEventListener('keydown', onKey);
    addEventListener('resize', alignAfterResize);
    if (typeof ResizeObserver !== 'undefined') new ResizeObserver(alignAfterResize).observe(track);
  }

  const slideAt = (i) => track.children[i] || null;
  const zoomed = () => !!track.querySelector('.is-z');

  function ensure(i) {
    for (let k = i - 1; k <= i + 1; k++) {
      const s = slideAt(k);
      if (!s || s.dataset.ready) continue;
      s.dataset.ready = '1';
      const item = set[k];
      const img = h('img', { alt: item.alt || item.caption || '', decoding: 'async', draggable: 'false' });
      img.addEventListener('error', () => { img.replaceWith(h('div', { class: 'wd-blank', role: 'img', 'aria-label': 'Image unavailable' }, h('span', { text: 'image unavailable' }))); });
      img.src = item.src;
      s.append(img);
    }
  }
  function unzoomAll() {
    for (const s of track.querySelectorAll('.is-z')) {
      s.classList.remove('is-z', 'is-drag');
      s.scrollLeft = 0; s.scrollTop = 0;
    }
    zoomBtn.setAttribute('aria-pressed', 'false');
    zoomBtn.textContent = 'Zoom';
  }
  function alignAfterResize() {
    if (root.hidden || track.clientWidth === trackWidth) return;
    cancelAnimationFrame(raf);
    trackWidth = track.clientWidth;
    // Keep the selected photograph when a phone rotates; don't interpret the
    // old pixel offset using the new slide width as a different photograph.
    unzoomAll();
    track.scrollLeft = idx * trackWidth;
  }
  function toggleZoom(slide, ev) {
    const img = slide && slide.querySelector('img');
    if (!img) return;
    if (slide.classList.contains('is-z')) { unzoomAll(); return; }
    const r = img.getBoundingClientRect();
    const fx = ev ? (ev.clientX - r.left) / Math.max(1, r.width) : 0.5;
    const fy = ev ? (ev.clientY - r.top) / Math.max(1, r.height) : 0.5;
    slide.classList.add('is-z');
    zoomBtn.setAttribute('aria-pressed', 'true');
    zoomBtn.textContent = 'Fit';
    requestAnimationFrame(() => {
      slide.scrollLeft = fx * img.offsetWidth - slide.clientWidth / 2;
      slide.scrollTop = fy * img.offsetHeight - slide.clientHeight / 2;
    });
  }
  function paint() {
    const item = set[idx];
    if (!item) return;
    count.textContent = `${idx + 1} / ${set.length}`;
    cap.textContent = item.caption;
    prevBtn.disabled = idx <= 0;
    nextBtn.disabled = idx >= set.length - 1;
    ensure(idx);
  }
  function go(i) {
    i = Math.max(0, Math.min(set.length - 1, i));
    if (i === idx && !zoomed()) return;
    unzoomAll();
    track.scrollTo({ left: i * track.clientWidth, behavior: reduced() ? 'auto' : 'smooth' });
    if (reduced()) onScroll();
  }
  function onScroll() {
    cancelAnimationFrame(raf);
    raf = requestAnimationFrame(() => {
      if (track.clientWidth !== trackWidth) { alignAfterResize(); return; }
      const i = Math.round(track.scrollLeft / Math.max(1, track.clientWidth));
      if (i !== idx && i >= 0 && i < set.length) { idx = i; unzoomAll(); paint(); }
    });
  }
  function onClick(e) {
    if (dragged) { dragged = false; return; }
    const slide = e.target.closest('.wd-lb-slide');
    if (slide && e.target.tagName === 'IMG') toggleZoom(slide, e);
    else if (slide && !zoomed() && e.target === slide) close();
  }
  function onWheel(e) {
    if (zoomed()) return; // native pan
    if (Math.abs(e.deltaX) > Math.abs(e.deltaY)) return; // trackpad sideways swipe scrolls the track itself
    e.preventDefault();
    const now = performance.now();
    if (now < locked || Math.abs(e.deltaY) < 8) return;
    locked = now + 450;
    go(idx + (e.deltaY > 0 ? 1 : -1));
  }
  // mouse drag pans a zoomed image (touch pans natively)
  function onPointerDown(e) {
    const slide = e.target.closest('.wd-lb-slide.is-z');
    if (!slide || e.pointerType !== 'mouse' || e.button !== 0) return;
    let x = e.clientX, y = e.clientY;
    dragged = false;
    const move = (m) => {
      const dx = m.clientX - x, dy = m.clientY - y;
      if (!dragged && Math.abs(dx) + Math.abs(dy) < 4) return;
      dragged = true; slide.classList.add('is-drag');
      slide.scrollLeft -= dx; slide.scrollTop -= dy; x = m.clientX; y = m.clientY;
    };
    const up = () => { removeEventListener('pointermove', move); removeEventListener('pointerup', up); slide.classList.remove('is-drag'); setTimeout(() => { dragged = false; }, 0); };
    addEventListener('pointermove', move); addEventListener('pointerup', up);
  }
  function focusables() {
    return [closeBtn, zoomBtn, prevBtn, nextBtn].filter((b) => !b.disabled);
  }
  function onKey(e) {
    if (!root || root.hidden) return;
    if (e.key === 'Escape') { e.preventDefault(); close(); return; }
    if (e.key === 'Tab') {
      // drive Tab ourselves: Safari skips buttons by default, so native order can leak out of the dialog
      const f = focusables();
      if (!f.length) return;
      e.preventDefault();
      const at = f.indexOf(doc.activeElement);
      const next = at < 0 ? (e.shiftKey ? f.length - 1 : 0) : (at + (e.shiftKey ? -1 : 1) + f.length) % f.length;
      f[next].focus();
      return;
    }
    const arrows = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
    if (arrows[e.key] && !e.altKey && !e.metaKey && !e.ctrlKey) {
      const z = track.querySelector('.is-z');
      if (z) { e.preventDefault(); z.scrollBy({ left: arrows[e.key][0] * 90, top: arrows[e.key][1] * 90 }); }
      else if (e.key === 'ArrowLeft') { e.preventDefault(); go(idx - 1); }
      else if (e.key === 'ArrowRight') { e.preventDefault(); go(idx + 1); }
    } else if ((e.key === '+' || e.key === '=') && !zoomed()) { toggleZoom(slideAt(idx)); }
    else if ((e.key === '-' || e.key === '0') && zoomed()) { unzoomAll(); }
  }
  function setInert(on) {
    for (const n of doc.body.children) {
      if (n === root || n.tagName === 'SCRIPT') continue;
      if (on) { if (!n.hasAttribute('inert')) { n.setAttribute('inert', ''); n.dataset.wdInert = '1'; } }
      else if (n.dataset.wdInert) { n.removeAttribute('inert'); delete n.dataset.wdInert; }
    }
  }
  function open(items, i, from) {
    if (!items.length) return;
    if (!root) build();
    set = items; idx = Math.max(0, Math.min(items.length - 1, i)); trigger = from || null;
    track.replaceChildren(...items.map(() => h('div', { class: 'wd-lb-slide' })));
    unzoomAll();
    root.hidden = false;
    trackWidth = track.clientWidth;
    setInert(true);
    doc.documentElement.classList.add('wd-lb-open');
    track.style.scrollBehavior = 'auto';
    track.scrollLeft = idx * track.clientWidth;
    paint();
    closeBtn.focus();
  }
  function close() {
    if (!root || root.hidden) return;
    // hand focus back to the photo now on screen (it may differ from the one that opened the viewer)
    const key = set[idx]?.key;
    root.hidden = true;
    setInert(false);
    doc.documentElement.classList.remove('wd-lb-open');
    track.replaceChildren();
    let back = key ? doc.querySelector(`[data-lb-key="${CSS.escape(key)}"]`) : null;
    if (!back || !back.isConnected) back = trigger && trigger.isConnected ? trigger : null;
    if (back) back.focus();
    trigger = null;
  }
  return { open, close, get isOpen() { return !!root && !root.hidden; } };
})();

/* ---------- season ---------- */
function renderSeason(S) {
  const s = S.season;
  if (!s || !(s.title || s.intro || s.hero.src || s.campaign.length)) return null;
  const set = [];
  const add = (item) => { item.key = `season:${set.length}`; set.push(item); return item.key; };
  const seasonName = [s.title, s.kicker].filter(Boolean)[0] || '';

  let hero;
  if (s.hero.src) {
    const key = add({ src: s.hero.src, alt: s.hero.alt, caption: seasonName });
    const img = h('img', { src: s.hero.src, alt: s.hero.alt, fetchpriority: 'high', decoding: 'async', width: 1600, height: 1000, vars: { 'object-position': s.hero.focus } });
    hero = h('button', { type: 'button', class: 'wd-zoom wd-hero', 'aria-label': `Open image${seasonName ? ': ' + seasonName : ''}`, data: { lbKey: key } }, img);
    img.addEventListener('error', () => { hero.replaceChildren(h('span', { class: 'wd-label', text: 'image unavailable' })); hero.classList.add('is-missing'); });
  } else {
    hero = h('div', { class: 'wd-hero is-missing', role: 'img', 'aria-label': 'Season image not published yet' }, h('span', { class: 'wd-label', text: 'image to come' }));
  }
  const camp = s.campaign.map((c, i) => {
    const key = add({ src: c.src, alt: c.alt, caption: c.caption || seasonName });
    const img = h('img', { src: c.src, alt: c.alt, loading: 'lazy', decoding: 'async', width: 800, height: 1000 });
    const b = h('button', { type: 'button', class: 'wd-zoom', 'aria-label': `Open campaign image ${i + 1}${c.alt ? ': ' + c.alt : ''}`, data: { lbKey: key } }, img);
    img.addEventListener('error', () => { b.replaceChildren(h('div', { class: 'wd-blank' }, h('span', { text: 'image unavailable' }))); });
    return b;
  });
  const side = h('div', { class: 'wd-season-side' },
    s.kicker && h('p', { class: 'wd-label wd-season-kicker', text: s.kicker }),
    s.title && h('h2', { class: 'wd-season-title', text: s.title }),
    s.intro && h('p', { class: 'wd-season-intro', text: s.intro }),
    camp.length && h('div', { class: 'wd-camp' }, camp));
  const sec = h('section', { class: 'wd-season' + (side.childElementCount ? '' : ' is-solo'), 'aria-label': seasonName || 'Season' }, hero, side.childElementCount ? side : null);
  sec.addEventListener('click', (e) => {
    const b = e.target.closest('button[data-lb-key]');
    if (b) Lightbox.open(set, set.findIndex((x) => x.key === b.dataset.lbKey), b);
  });
  return sec;
}

/* ---------- films row ---------- */
function renderFilms(S) {
  const ids = S.season ? S.season.films : [];
  const list = ids.map((id) => S.films.get(id)).filter((f) => f && f.title);
  if (!list.length) return null;
  const chName = (id) => S.channels.find((c) => c.id === id)?.name || '';
  const row = h('div', { class: 'wd-filmrow', role: 'region', 'aria-label': 'Season films', tabindex: '0' }, list.map((f) => {
    const img = f.poster ? h('img', { src: f.poster, alt: '', loading: 'lazy', decoding: 'async', width: 640, height: 360 }) : null;
    if (img) img.addEventListener('error', () => img.remove());
    return h('a', { class: 'wd-film', href: `/tv?film=${encodeURIComponent(f.id)}` },
      h('span', { class: 'wd-th' }, img, f.duration > 0 && h('span', { class: 'wd-tc', text: timecode(f.duration) }), h('span', { class: 'wd-disc', 'aria-hidden': 'true' }, playIcon())),
      h('span', { class: 'wd-film-title', text: f.title }),
      h('span', { class: 'wd-label wd-film-meta', text: [chName(f.channel), 'plays on Rei TV'].filter(Boolean).join(' · ') }));
  }));
  // a vertical mouse wheel scrolls the row sideways; the page carries on at either end
  row.addEventListener('wheel', (e) => {
    if (e.ctrlKey || Math.abs(e.deltaY) <= Math.abs(e.deltaX)) return;
    const max = row.scrollWidth - row.clientWidth;
    if (max <= 2) return;
    if ((row.scrollLeft <= 0 && e.deltaY < 0) || (row.scrollLeft >= max - 2 && e.deltaY > 0)) return;
    row.scrollLeft += e.deltaY;
    e.preventDefault();
  }, { passive: false });
  return h('section', { class: 'wd-films', 'aria-labelledby': 'wd-films-h' },
    h('div', { class: 'wd-rowhd' }, h('h2', { class: 'wd-h2', id: 'wd-films-h', text: 'Films' }), h('a', { class: 'wd-link', href: '/tv', text: 'All on Rei TV →' })),
    row);
}

/* ---------- Rei TV doorway ---------- */
function renderDoorway(S) {
  const wanted = S.season ? S.season.doorwayChannel : 'vignettes';
  const resolve = (ch) => ch.films.map((id) => S.films.get(id)).filter((f) => f && f.duration > 0 && f.src);
  let channel = S.channels.find((c) => c.id === wanted);
  if (!channel || !resolve(channel).length) channel = S.channels.find((c) => resolve(c).length) || channel || null;
  const films = channel ? resolve(channel) : [];
  if (!films.length) return null; // nothing to broadcast: no off-air shell (the header still links to Rei TV)
  const skew = clockSkew(S.serverNow);
  const now = () => (Date.now() + skew - S.epochMs) / 1000;

  const poster = h('img', { class: 'wd-poster', alt: '', decoding: 'async', hidden: true });
  const canvas = h('canvas', { class: 'wd-static', width: 80, height: 60, 'aria-hidden': 'true' });
  const osd = h('span', { class: 'wd-osd', 'aria-hidden': 'true' }, h('i', { text: '●' }), ' LIVE');
  const offMsg = h('span', { class: 'wd-off', text: 'nothing on.', hidden: true });
  const screen = h('div', { class: 'wd-screen is-static', 'aria-hidden': 'true' }, poster, canvas, h('span', { class: 'wd-lines' }), osd, offMsg);
  const onNow = h('span', { class: 'wd-door-on', text: '● ON NOW' });
  const count = S.channels.length;
  const door = h('a', { class: 'wd-door', href: '/tv' },
    h('span', { class: 'wd-minitv' }, screen),
    h('span', { class: 'wd-door-text' },
      onNow,
      h('span', { class: 'wd-door-title', text: 'Rei TV' }),
      h('span', { class: 'wd-door-line', text: count ? `the broadcast from inside the world. ${words(count)} channel${count === 1 ? '' : 's'}, always on.` : 'the broadcast from inside the world.' }),
      h('span', { class: 'wd-btn', text: 'Tune in →' })));

  /* static: a tiny noise canvas, redrawn while visible; one frozen frame under reduced motion */
  const ctx = canvas.getContext('2d');
  const frame = ctx ? ctx.createImageData(canvas.width, canvas.height) : null;
  const noise = () => {
    if (!ctx) return;
    const d = frame.data;
    for (let i = 0; i < d.length; i += 4) { const v = (Math.random() * 255) | 0; d[i] = d[i + 1] = d[i + 2] = v; d[i + 3] = 255; }
    ctx.putImageData(frame, 0, 0);
  };
  let noiseTimer = 0;
  const staticOn = () => { screen.classList.add('is-static'); noise(); if (!noiseTimer && !reduced()) noiseTimer = setInterval(noise, 90); };
  const staticOff = () => { screen.classList.remove('is-static'); clearInterval(noiseTimer); noiseTimer = 0; };

  let video = null, current = null, visible = false, driftTimer = 0, tuneCap = 0;
  const conn = navigator.connection || {};
  const lowData = !!conn.saveData || /(^|-)2g$/.test(conn.effectiveType || '') || matchMedia('(prefers-reduced-data: reduce)').matches;
  const stillOnly = lowData || reduced() || !films.length;

  function label() {
    const a = films.length ? airingAt(films, now()) : null;
    if (!a) { onNow.textContent = '● OFF AIR · nothing on right now'; return a; }
    onNow.textContent = `● ON NOW · CH ${pad2(channel.number)} ${channel.name.toUpperCase()} · ${a.film.title}`;
    return a;
  }
  function showPoster(a) {
    const p = a && a.film.poster;
    if (p) { poster.src = p; poster.hidden = false; screen.classList.remove('is-off'); }
    else { poster.hidden = true; screen.classList.add('is-off'); }
    if (!p) offMsg.hidden = false; else offMsg.hidden = true;
  }
  function tune(a) {
    if (!a) return;
    current = a;
    showPoster(a);
    if (!video) {
      video = h('video', { muted: true, playsinline: true, loop: false, preload: 'auto', tabindex: '-1', 'aria-hidden': 'true', disablepictureinpicture: true, disableremoteplayback: true });
      video.muted = true; video.defaultMuted = true; video.playsInline = true;
      screen.insertBefore(video, canvas);
      video.addEventListener('playing', () => { clearTimeout(tuneCap); screen.classList.add('is-playing'); staticOff(); });
      video.addEventListener('ended', () => { if (visible) tune(label()); });
      video.addEventListener('error', () => { fallback(); });
    }
    if (video.getAttribute('src') === a.film.src && video.readyState > 0) {
      // same file again (a one-film channel loops): rejoin in place, no reload, no static
      try { video.currentTime = a.offset; } catch (e) { /* ignore */ }
      const again = video.play(); if (again && again.catch) again.catch(fallback);
      return;
    }
    screen.classList.remove('is-playing');
    staticOn();
    clearTimeout(tuneCap);
    tuneCap = setTimeout(() => { if (!screen.classList.contains('is-playing')) staticOff(); }, 1500); // never hold static past ~1.5s
    const start = () => { try { video.currentTime = a.offset; } catch (e) { /* seek on loadedmetadata */ } const p = video.play(); if (p && p.catch) p.catch(fallback); };
    video.onloadedmetadata = () => { try { video.currentTime = Math.min(a.offset, Math.max(0, (video.duration || a.film.duration) - 0.5)); } catch (e) { /* ignore */ } };
    video.src = a.film.src;
    video.poster = a.film.poster || '';
    start();
  }
  function fallback() {
    if (video) { video.pause(); video.removeAttribute('src'); video.load(); }
    screen.classList.remove('is-playing');
    staticOff();
    showPoster(current);
  }
  function stop() {
    clearInterval(driftTimer); driftTimer = 0;
    if (video) video.pause();
    clearInterval(noiseTimer); noiseTimer = 0;
  }
  function play() {
    const a = label();
    if (!a) { showPoster(null); return; }
    if (video && current && current.film.id === a.film.id && video.readyState > 0) {
      // back on screen: rejoin the broadcast where it is now, not where we left it
      try { video.currentTime = a.offset; } catch (e) { /* ignore */ }
      const p = video.play(); if (p && p.catch) p.catch(fallback);
    } else tune(a);
    clearInterval(driftTimer);
    driftTimer = setInterval(() => {
      const n = label();
      if (!n || !current) return;
      if (n.film.id !== current.film.id) { tune(n); return; }
      if (video && !video.paused && Math.abs(video.currentTime - n.offset) > 2) { try { video.currentTime = n.offset; } catch (e) { /* ignore */ } }
    }, 10000);
  }

  label();
  if (stillOnly) {
    // data saver / reduced motion / nothing to air: the poster under frozen grain, no video request at all
    const a = films.length ? airingAt(films, now()) : null;
    showPoster(a);
    screen.classList.remove('is-static');
    screen.classList.toggle('is-grain', !!(a && a.film.poster));
    screen.classList.toggle('is-static', !!a && !a.film.poster);
    screen.classList.toggle('is-off', !a);
    noise();
    const t = setInterval(() => { const n = label(); if (n && current && n.film.id !== current.film.id) { current = n; showPoster(n); } }, 15000);
    current = a;
    doc.addEventListener('visibilitychange', () => { if (doc.hidden) clearInterval(t); });
  } else if ('IntersectionObserver' in window) {
    // a short dwell: scrolling past the doorway must not start a video download
    let dwell = 0;
    const begin = () => { clearTimeout(dwell); dwell = setTimeout(() => { if (visible && !doc.hidden) play(); }, 350); };
    const end = () => { clearTimeout(dwell); stop(); };
    const io = new IntersectionObserver((entries) => {
      for (const en of entries) { visible = en.isIntersecting; if (visible && !doc.hidden) begin(); else end(); }
    }, { threshold: 0.25 });
    io.observe(screen);
    doc.addEventListener('visibilitychange', () => { if (doc.hidden) end(); else if (visible) begin(); });
  } else {
    // no observer: stay on the poster, never autoplay unseen
    const a = label(); showPoster(a); screen.classList.remove('is-static'); screen.classList.toggle('is-grain', !!(a && a.film.poster)); noise();
  }
  return door;
}

/* ---------- archive ---------- */
const HP = [['1 / span 6', '0px', 1], ['8 / span 4', '90px', 0], ['2 / span 4', '0px', 0], ['7 / span 6', '40px', 1], ['1 / span 5', '0px', 0], ['7 / span 3', '140px', 0], ['3 / span 7', '0px', 1], ['1 / span 4', '0px', 0], ['6 / span 5', '60px', 0]];
const MW = [['1 / span 6', '0px'], ['2 / span 5', '0px']];
const MN = [['1 / span 3', '0px'], ['4 / span 3', '48px']];

// Desktop keeps the prototype's rhythm by index (left/right pairs, staggered drops); the work's own
// aspect decides its size inside the slot: landscape works get the wide slots' label-beside layout,
// portraits are held to 4 columns, landscape in a narrow slot is widened to 5.
function placements(photos) {
  const out = photos.map((p, i) => {
    const land = ratio(p.aspect) > 1.1;
    const slot = HP[i % HP.length];
    const [, start, span] = /^(\d+) \/ span (\d+)$/.exec(slot[0]).map(Number);
    let n = span, beside = false;
    if (slot[2] && land) beside = true;
    else if (slot[2]) n = Math.min(span, 4);
    else if (land) n = Math.min(Math.max(span, 5), 13 - start);
    return { land, beside, col: `${start} / span ${n}`, dy: slot[1], colm: '1 / span 6', dym: '0px' };
  });
  // phone: landscape works run the full 6 columns; portraits pair up left/right with a stagger
  let w = 0, k = 0, first = null;
  out.forEach((o) => {
    if (o.land) { const m = MW[w++ % MW.length]; o.colm = m[0]; o.dym = m[1]; k = 0; first = null; }
    else {
      const m = MN[k % MN.length]; o.colm = m[0]; o.dym = m[1];
      if (k === 0) { o.lone = true; first = o; k = 1; } else { if (first) first.lone = false; k = 0; first = null; }
    }
  });
  out.forEach((o, i) => { if (o.lone && (i === out.length - 1 || out[i + 1].land)) { o.colm = '2 / span 4'; o.dym = '0px'; } });
  return out;
}
function dateText(s) {
  const iso = /^\d{4}-\d{2}-\d{2}$/;
  // an empty label, or a label that is just the ISO date, is shown as a readable date
  if (s.dateLabel && !iso.test(s.dateLabel)) return s.dateLabel;
  const raw = iso.test(s.date) ? s.date : iso.test(s.dateLabel) ? s.dateLabel : '';
  if (raw) {
    const d = new Date(Date.UTC(+raw.slice(0, 4), +raw.slice(5, 7) - 1, +raw.slice(8, 10)));
    return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' });
  }
  return '';
}

// the italic museum-label line: the work's own caption, unless it only repeats the bold title line
function labelLine(caption, title, fallback) {
  const norm = (t) => t.toLowerCase().replace(/[\s.,·]+/g, ' ').trim();
  return caption && norm(caption) !== norm(title) ? caption : fallback;
}

function renderRoom(s, i) {
  const date = dateText(s);
  const meta = [s.place, date].filter(Boolean).join(' · ');
  const shortPlace = s.place.split(',')[0].trim();
  const quoteAt = s.quote && s.photos.length ? (s.photos.some((p) => p.showQuote) ? -1 : Math.min(2, s.photos.length - 1)) : -2;
  const set = s.photos.map((p, k) => ({
    key: `${s.id}:${k}`, src: p.src, alt: p.alt,
    caption: p.caption || [`${s.title}, no. ${k + 1}`, shortPlace, date].filter(Boolean).join(' · '),
  }));
  const place = placements(s.photos);
  const works = s.photos.map((p, k) => {
    const pl = place[k];
    const img = h('img', { src: p.src, alt: p.alt, loading: 'lazy', decoding: 'async', width: 800, height: Math.round(800 / ratio(p.aspect)), vars: { '--ar': p.aspect } });
    const mat = h('span', { class: 'wd-mat' }, img);
    const b = h('button', {
      type: 'button', class: 'wd-work' + (pl.beside ? ' is-wide' : ''), data: { lbKey: set[k].key },
      vars: { '--col': pl.col, '--dy': pl.dy, '--colm': pl.colm, '--dym': pl.dym },
    }, mat,
    h('span', { class: 'wd-tag' },
      h('b', { text: `${s.title || 'Room'}, no. ${k + 1}` }),
      labelLine(p.caption, `${s.title || 'Room'}, no. ${k + 1}`, [shortPlace, date].filter(Boolean).join(', ')) && h('i', { text: labelLine(p.caption, `${s.title || 'Room'}, no. ${k + 1}`, [shortPlace, date].filter(Boolean).join(', ')) }),
      s.quote && (p.showQuote || k === quoteAt) ? h('q', { text: s.quote }) : null));
    img.addEventListener('error', () => { mat.replaceChildren(h('div', { class: 'wd-blank', vars: { '--ar': p.aspect } }, h('span', { text: 'image unavailable' }))); });
    return b;
  });
  const hang = works.length ? h('div', { class: 'wd-hang' }, works) : null;
  if (hang) hang.addEventListener('click', (e) => {
    const b = e.target.closest('button[data-lb-key]');
    if (b) Lightbox.open(set, set.findIndex((x) => x.key === b.dataset.lbKey), b);
  });
  const paras = s.body ? s.body.split(/\n{2,}/).map((t) => t.trim()).filter(Boolean) : [];
  return h('section', { class: 'wd-room', id: `room-${s.id}`, data: { room: String(i) }, 'aria-labelledby': `room-${s.id}-h` },
    h('div', { class: 'wd-vinyl' },
      !doc.querySelector('[data-journal]') && h('p', { class: 'wd-label wd-room-kicker', text: `Room ${pad2(i + 1)}` }),
      h('h3', { class: 'wd-room-title', id: `room-${s.id}-h`, text: s.title || 'Untitled' }),
      meta && h('p', { class: 'wd-room-meta', text: meta }),
      paras.map((t) => h('p', { class: 'wd-room-txt', text: t })),
      s.url && h('p', { class: 'wd-room-txt' }, h('a', { class: 'wd-link', href: s.url, text: 'Read →' })),
      quoteAt === -2 && s.quote ? h('p', { class: 'wd-room-quote', text: s.quote }) : null),
    hang,
    h('div', { class: 'wd-floor', 'aria-hidden': 'true' }));
}

function skyline() {
  const p = svg('path', { d: 'M0 150V110h60v-30h40v40h50V60h70v55h30V40h60v75h40v-45h50v45h70V30h20V15h20v15h20v85h60v-55h50v55h40V70h80v45h40V50h60v65h50v-35h50v35h40v-60h70v95' });
  return h('div', { class: 'wd-city' }, svg('svg', { viewBox: '0 0 1100 150', preserveAspectRatio: 'none', 'aria-hidden': 'true', focusable: 'false' }, p));
}

function renderArchive(S) {
  const stories = S.stories;
  if (!stories.length) return { sec: null, api: null }; // the page-level empty state speaks for an empty room
  const head = h('div', { class: 'wd-rowhd' }, h('h2', { class: 'wd-h2', id: 'wd-archive-h', text: 'The archive' }));
  const sec = h('section', { class: 'wd-archive', 'aria-labelledby': 'wd-archive-h' }, head);
  const idOf = (s) => `room-${s.id}`;
  const chips = h('nav', { class: 'wd-chips', 'aria-label': 'Rooms' }, stories.map((s) => h('a', { href: `#${idOf(s)}`, data: { room: s.id }, text: s.title || 'Untitled' })));
  const rail = h('nav', { class: 'wd-rail', 'aria-label': 'Rooms' }, stories.map((s) => {
    const d = dateText(s);
    return h('a', { href: `#${idOf(s)}`, data: { room: s.id } }, h('b', { text: s.title || 'Untitled' }), d && h('small', { text: d }));
  }));
  const rooms = h('div', { class: 'wd-rooms' }, stories.map(renderRoom), skyline());
  sec.append(chips, h('div', { class: 'wd-arch' }, rail, rooms));

  /* scrollspy + navigation */
  const links = () => [...rail.children, ...chips.children];
  let active = -2, lockUntil = 0, ticking = false;
  const chipsOn = () => getComputedStyle(chips).display !== 'none';
  function measure() { sec.style.setProperty('--wd-stick', (chipsOn() ? chips.offsetHeight + 12 : 24) + 'px'); }
  function setActive(i, centre) {
    if (i === active) return;
    active = i;
    links().forEach((a, k) => {
      const on = k % stories.length === i;
      a.classList.toggle('is-on', on);
      if (on) a.setAttribute('aria-current', 'location'); else a.removeAttribute('aria-current');
    });
    const chip = chips.children[i];
    if (chip && chipsOn()) chips.scrollTo({ left: chip.offsetLeft - (chips.clientWidth - chip.offsetWidth) / 2, behavior: centre && !reduced() ? 'smooth' : 'auto' });
  }
  function spy() {
    ticking = false;
    if (performance.now() < lockUntil) return;
    const els = [...rooms.querySelectorAll('.wd-room')];
    const probe = (chipsOn() ? chips.offsetHeight : 0) + innerHeight * 0.25;
    let cur = -1;
    els.forEach((el, i) => { if (el.getBoundingClientRect().top <= probe) cur = i; });
    // at the very bottom the last rooms may never reach the probe line
    if (innerHeight + scrollY >= doc.documentElement.scrollHeight - 4) {
      els.forEach((el, i) => { if (el.getBoundingClientRect().top < innerHeight * 0.6) cur = Math.max(cur, i); });
    }
    setActive(cur, true);
  }
  let settle = 0;
  const onScroll = () => {
    // while a click-initiated scroll is gliding, hold the highlight on the target until it settles
    if (performance.now() < lockUntil) { clearTimeout(settle); settle = setTimeout(() => { lockUntil = 0; spy(); }, 160); return; }
    if (!ticking) { ticking = true; requestAnimationFrame(spy); }
  };
  addEventListener('scroll', onScroll, { passive: true });
  addEventListener('resize', () => { measure(); onScroll(); });
  measure();
  sec.addEventListener('click', (e) => {
    const a = e.target.closest('.wd-rail a, .wd-chips a');
    if (!a || e.metaKey || e.ctrlKey || e.shiftKey || e.button) return;
    e.preventDefault();
    const target = doc.getElementById(`room-${a.dataset.room}`);
    if (!target) return;
    measure();
    lockUntil = performance.now() + 2500;
    setActive(stories.findIndex((s) => s.id === a.dataset.room), true);
    target.scrollIntoView({ behavior: reduced() ? 'auto' : 'smooth', block: 'start' });
    try { history.replaceState(null, '', `#${idOf(stories.find((s) => s.id === a.dataset.room))}`); } catch (er) { /* ignore */ }
    clearTimeout(settle); settle = setTimeout(() => { lockUntil = 0; spy(); }, 400); // also covers a click that needs no scroll
  });
  return { sec, api: { onScroll, measure } };
}

/* ---------- Journal: its own editorial page ---------- */
// Each entry: date and a full-width title, then text beside the primary media (stacked on phones).
// A video plays inline only after an explicit Play; still photos keep the image viewer. No invented numbering.
function renderJournalEntry(s) {
  const date = dateText(s);
  const iso = /^\d{4}-\d{2}-\d{2}$/.test(s.date) ? s.date : /^\d{4}-\d{2}-\d{2}$/.test(s.dateLabel) ? s.dateLabel : '';
  const meta = [s.place, date].filter(Boolean);
  const paras = s.body ? s.body.split(/\n{2,}/).map((t) => t.trim()).filter(Boolean) : [];
  const titleId = `room-${s.id}-h`;
  let stills = s.photos;
  let media = null, vertical = false;
  if (s.embed) {
    const poster = s.poster ? { src: s.poster } : null;
    stills = s.photos.filter((p) => p.src !== s.poster);
    // The frame follows the server's videoAspect (e.g. 9/16 for a vertical short); without one, 16:9.
    const aspect = s.videoAspect || '16/9';
    vertical = ratio(aspect) < 1;
    const img = poster ? h('img', { src: poster.src, alt: '', decoding: 'async' }) : null;
    if (img) img.addEventListener('error', () => img.remove());
    const play = h('button', { type: 'button', class: 'jr-play', 'aria-label': `Play video: ${s.title || 'Journal video'}` },
      img, h('span', { class: 'jr-play-label', 'aria-hidden': 'true' }, h('span', { class: 'jr-play-icon' }, playIcon()), 'Play video'));
    media = h('figure', { class: 'jr-media is-video' + (vertical ? ' is-vertical' : ''), vars: { '--jr-ar': aspect } }, play);
    play.addEventListener('click', () => {
      const u = new URL(s.embed.href);
      u.searchParams.set('autoplay', '1');
      if (s.embed.provider === 'youtube') u.searchParams.set('playsinline', '1');
      const frame = h('iframe', {
        class: 'jr-frame', src: u.href, title: `${s.title || 'Journal'} (video)`,
        allow: 'autoplay; encrypted-media; picture-in-picture; fullscreen', allowfullscreen: true,
        referrerpolicy: 'strict-origin-when-cross-origin',
      });
      play.replaceWith(frame);
      media.classList.add('is-playing');
      frame.focus();
    });
  }
  let gallery = null;
  if (stills.length) {
    const set = stills.map((p, k) => ({ key: `${s.id}:${k}`, src: p.src, alt: p.alt, caption: p.caption || s.title }));
    gallery = h('div', { class: 'jr-gallery' + (stills.length === 1 ? ' is-one' : '') }, stills.map((p, k) => {
      const img = h('img', { src: p.src, alt: p.alt, loading: 'lazy', decoding: 'async', vars: { '--ar': p.aspect } });
      const b = h('button', { type: 'button', class: 'jr-still', 'aria-label': `Open image ${k + 1} of ${stills.length}${p.alt ? ': ' + p.alt : ''}`, data: { lbKey: set[k].key }, vars: { '--ar': p.aspect } }, img);
      img.addEventListener('error', () => { b.replaceChildren(h('span', { class: 'wd-label', text: 'image unavailable' })); });
      return h('figure', { class: 'jr-fig' }, b, p.caption && h('figcaption', { text: p.caption }));
    }));
    gallery.addEventListener('click', (e) => {
      const b = e.target.closest('button[data-lb-key]');
      if (b) Lightbox.open(set, set.findIndex((x) => x.key === b.dataset.lbKey), b);
    });
  }
  const side = media || gallery ? h('div', { class: 'jr-side' }, media, gallery) : null;
  return h('article', { class: 'jr-entry' + (side ? '' : ' is-text') + (vertical ? ' is-vertical' : ''), id: `room-${s.id}`, 'aria-labelledby': titleId },
    h('header', { class: 'jr-head' },
      meta.length && h('p', { class: 'jr-meta' }, s.place && h('span', { text: s.place }), s.place && date && ' · ', date && (iso ? h('time', { datetime: iso, text: date }) : h('span', { text: date }))),
      h('h2', { class: 'jr-title', id: titleId, text: s.title || 'Untitled' })),
    h('div', { class: 'jr-text' },
      paras.map((t) => h('p', { class: 'jr-p', text: t })),
      s.quote && h('p', { class: 'jr-quote', text: s.quote }),
      s.url && h('p', { class: 'jr-more' }, h('a', { class: 'wd-link', href: s.url, text: 'Read →' }))),
    side);
}
function renderJournal(S) {
  if (!S.stories.length) return null;
  return h('section', { class: 'jr', 'aria-label': 'Journal entries' }, S.stories.map(renderJournalEntry));
}

/* ---------- The World with nothing published ---------- */
// The wreath idles above the two places that do have something. It is an ornament, not a progress
// indicator: no status role, no "loading" words, still under reduced motion (world.css).
// The noscript block in world.html repeats this markup for an empty World without JavaScript.
function renderIdle() {
  return h('section', { class: 'wd-empty is-page is-idle', 'aria-label': 'The World' },
    h('img', { class: 'wd-idle-mark', src: '/static/rei-logo.webp', width: 549, height: 514, alt: '' }),
    h('div', { class: 'wd-idle-links' },
      h('a', { class: 'wd-idle-link', href: '/tv', text: 'rei TV' }),
      h('a', { class: 'wd-idle-link', href: '/atlas', text: 'Atlas' })));
}

/* ---------- page ---------- */
function main() {
  const root = doc.getElementById('world-root');
  if (!root) return;
  const S = readBoot();
  const journal = doc.querySelector('[data-journal]') !== null;
  const parts = [];
  if (S.isAdmin) parts.push(h('p', { class: 'wd-admin-row' }, h('a', { class: 'wd-link', href: '/admin/content/new?kind=world', text: 'add a story' })));
  const season = journal ? null : renderSeason(S);
  const films = journal ? null : renderFilms(S);
  const door = journal ? null : renderDoorway(S);
  if (!journal) parts.push(season, films, door);
  const arch = journal ? { sec: renderJournal(S), api: null } : renderArchive(S);
  parts.push(arch.sec);
  if (!season && !films && !door && !arch.sec) {
    // Nothing published: the Journal keeps one quiet line; The World shows its idle wreath and links.
    // No placeholder media, cards or off-air screen either way.
    parts.push(journal
      ? h('section', { class: 'wd-empty is-page', 'aria-label': 'Journal' }, h('p', { class: 'wd-quiet', text: 'nothing in the journal yet.' }))
      : renderIdle());
  }
  root.replaceChildren(...parts.filter(Boolean));
  root.removeAttribute('aria-live');
  root.dataset.ready = '1';
  if (arch.api) arch.api.measure();
  if (arch.sec && location.hash) {
    let target = location.hash.slice(1);
    try { target = decodeURIComponent(target); } catch (e) { /* Invalid external fragment: leave the page usable. */ }
    const t = doc.getElementById(target);
    if (t && (t.classList.contains('wd-room') || t.classList.contains('jr-entry'))) requestAnimationFrame(() => t.scrollIntoView({ block: 'start' }));
  }
  if (arch.api) arch.api.onScroll();
}
main();
