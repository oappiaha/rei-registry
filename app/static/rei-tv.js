// Rei TV · The Set. One native <video>, driven by the fixed-epoch broadcast schedule.
// No dependencies, no inline handlers. Every string on screen comes from the JSON block in tv.html
// (written through textContent), never from this file's copy of any film, date or story.
import {
  EPOCH_MS, broadcastNow, toWallMs, airingAt, nextAiring, upcoming, behindLive, timecode,
} from './rei-tv-schedule.js';

const $ = (s, r = document) => r.querySelector(s);
const nn = (n) => String(n).padStart(2, '0');
const clamp = (x, a, b) => Math.min(b, Math.max(a, x));
const str = (v) => (typeof v === 'string' ? v : '');
const arr = (v) => (Array.isArray(v) ? v : []);
const rmq = matchMedia('(prefers-reduced-motion: reduce)');
const reduced = () => rmq.matches;
const SOFT_COLOR = /^#[0-9a-f]{3,8}$/i;

const root = $('[data-rtv]');
if (root) boot();

function boot() {
  /* ---------------------------------------------------------------- data */
  let payload = {};
  try { payload = JSON.parse($('#rtv-data').textContent) || {}; } catch (e) { payload = {}; }
  const content = payload.content && typeof payload.content === 'object' ? payload.content : {};
  const isPreview = payload.preview === true;
  const epochMs = Number.isFinite(payload.epochMs) ? payload.epochMs : EPOCH_MS;
  // The server's clock decides what is on air, so a viewer whose device clock is wrong still sees the same broadcast.
  const skew = Number.isFinite(payload.serverNow) ? payload.serverNow - Date.now() : 0;
  const nowMs = () => Date.now() + skew;
  const bnow = () => broadcastNow(nowMs() - (epochMs - EPOCH_MS));
  const wallOf = (t) => toWallMs(t) + (epochMs - EPOCH_MS); // true wall ms (server frame) for a broadcast second

  const filmById = new Map();
  for (const f of arr(content.films)) {
    if (!f || typeof f !== 'object' || !str(f.id)) continue;
    filmById.set(f.id, {
      id: f.id,
      title: str(f.title) || f.id,
      channel: str(f.channel),
      duration: Number(f.duration),
      src: str(f.src),
      poster: str(f.poster),
      tapeLabel: str(f.tapeLabel),
      tapeId: str(f.tapeId),
      label: str(f.participant).trim() || str(f.label) || str(f.clipLabel), // optional answer name (contract: participant); absent => "Answer N of M"
    });
  }
  // A film can air or be pulled as a tape only if it has a file and a positive duration.
  const airable = (f) => !!(f && f.src && Number.isFinite(f.duration) && f.duration > 0);

  let rawChannels = arr(content.channels).filter((c) => c && typeof c === 'object');
  rawChannels.sort((a, b) => (Number(a.number) || 99) - (Number(b.number) || 99));
  const channels = [];
  for (let i = 0; i < Math.max(6, rawChannels.length); i++) {
    const c = rawChannels[i] || {};
    const number = Number.isFinite(Number(c.number)) && Number(c.number) > 0 ? Number(c.number) : i + 1;
    channels.push({
      id: str(c.id) || `ch${nn(number)}`,
      number,
      name: str(c.name) || `Channel ${nn(number)}`,
      tagline: str(c.tagline),
      color: SOFT_COLOR.test(str(c.color)) ? c.color : '#999999',
      films: arr(c.films).map((id) => filmById.get(id)).filter(airable),
    });
  }
  const chIndexByNumber = new Map(channels.map((c, i) => [c.number, i]));

  // Tapes. content.tapes is authoritative: one tile per tape, its filmIds are the answers in playback order. Unknown,
  // duplicate or unplayable clips are dropped and a tape left with no clip is never shown. Without content.tapes (an older
  // server) every airable film is its own single-clip tape, channel order first.
  const tapes = [];
  const tapeById = new Map();
  const tapeOfFilm = new Map(); // film id -> {tape, i}
  const addTape = (t) => { // t: {id, title, series, channel, clips:[film], tapeLabel, label?:[]}
    if (!t.id || tapeById.has(t.id) || !t.clips.length) return;
    t.duration = t.clips.reduce((n, f) => n + f.duration, 0);
    tapes.push(t); tapeById.set(t.id, t);
    t.clips.forEach((f, i) => { if (!tapeOfFilm.has(f.id)) tapeOfFilm.set(f.id, { tape: t, i }); });
  };
  if (Array.isArray(content.tapes)) {
    for (const r of content.tapes) {
      if (!r || typeof r !== 'object') continue;
      const clips = []; const used = new Set();
      for (const id of arr(r.filmIds)) {
        const f = typeof id === 'string' ? filmById.get(id) : null;
        if (airable(f) && !used.has(f.id)) { used.add(f.id); clips.push(f); }
      }
      const rl = arr(r.clips); // optional [{id,label}] alongside filmIds
      const lab = (f) => { const m = rl.find((x) => x && x.id === f.id); return m ? str(m.label) : ''; };
      const cl = clips.map((f) => (f.label || !lab(f) ? f : { ...f, label: lab(f) }));
      addTape({ id: str(r.id), title: str(r.title) || (clips[0] && clips[0].title) || '', series: str(r.series).trim(), channel: str(r.channel) || (clips[0] && clips[0].channel) || '',
        clips: cl, tapeLabel: str(r.tapeLabel) });
    }
  } else {
    const seen = new Set(); const flat = [];
    for (const c of channels) for (const f of c.films) if (!seen.has(f.id)) { seen.add(f.id); flat.push(f); }
    for (const f of filmById.values()) if (airable(f) && !seen.has(f.id)) { seen.add(f.id); flat.push(f); }
    for (const f of flat) addTape({ id: f.id, title: f.title, series: '', channel: f.channel, clips: [f], tapeLabel: f.tapeLabel });
  }
  const chOfTape = (t) => channels.find((c) => c.id === t.channel) || channels.find((c) => c.films.includes(t.clips[0])) || null;

  const tt = content.teletext && typeof content.teletext === 'object' ? content.teletext : {};
  const ttPages = tt.pages && typeof tt.pages === 'object' ? tt.pages : {};
  const bumps = arr(tt.bumps).map(str).filter((b) => b.trim());

  /* ---------------------------------------------------------------- elements */
  const video = $('#rtv-video');
  const screen = $('#rtv-screen');
  const snow = $('#rtv-snow');
  const snowCx = snow.getContext('2d');
  const osd = { tl: $('#osd-tl'), tr: $('#osd-tr'), bl: $('#osd-bl'), br: $('#osd-br') };
  const soundBtn = $('#rtv-sound');
  const ttx = $('#rtv-ttx');
  const stage = $('#rtv-stage');
  const setEl = $('#rtv-set');
  const deckwrap = $('#rtv-deckwrap');
  const cass = $('#rtv-cass');
  const slot = $('#rtv-slot');
  const vfd = $('#rtv-vfd');
  const tbar = $('#rtv-tbar');
  const remote = $('#rtv-remote');
  // Feature flag (tv.html sets data-index): the channel index, Screen modes (teletext), keypad and colour
  // shortcuts. While off they stay hidden, their keys do nothing and teletext never opens; the internals
  // below still build so turning the flag on needs no code change.
  const INDEX_ON = remote.dataset.index === 'on';
  const rl = $('#rtv-rl');
  const chnum = $('#rtv-chnum');
  const announceEl = $('#rtv-announce');
  const bigBtn = $('#rtv-big');
  const closeBtn = $('#rtv-close');

  /* ---------------------------------------------------------------- state */
  const q = new URLSearchParams(location.search);
  const S = {
    ch: 0,
    mode: 'live',       // live | tape | off
    tape: null,         // the tape in the deck (a question)
    film: null,         // the clip (answer) playing from it
    seq: null,          // {items:[{tape,film,n,of}], pos}: Back/Skip order within one series on one channel
    cur: null,          // airing on the glass: {film, start, end, offset}
    isLive: true,       // watching the live edge
    cmd: 'play',        // play | pause | stop | rew | ff
    ended: false,
    flashUntil: 0,
    notice: '',
    noticeUntil: 0,
    needTap: false,
    lost: false,        // file missing / decode error, or a dropped connection after its retries
    weak: false,        // slow or flaky connection: still loading or retrying, not lost
    attempt: 0,         // automatic retries used by the current load
    playing: false,
    loading: false,
    snowMin: 0, snowCap: 0, snowing: false, snowHold: false,
    lastDrift: 0,
    pendingOffset: 0,
    loadedSrc: '',
    lostReason: '',
    lostAt: 0,
    pendingPlay: true,
    ttMode: 'tv',
    page: 100,
    typed: '',
    bumpI: 0,
    lastAnnounce: '',
    loadSeq: 0,         // bumps on every load; one `ended` per load may act
    endedSeq: -1,
  };

  /* default channel is 02; ?channel=<number|id> is accepted so a link can open another one */
  function defaultChannel(params = q) {
    const want = params.get('channel') || params.get('ch');
    if (want) {
      const byNum = chIndexByNumber.get(Number(want));
      if (byNum !== undefined) return byNum;
      const byId = channels.findIndex((c) => c.id === want);
      if (byId >= 0) return byId;
    }
    return chIndexByNumber.has(2) ? chIndexByNumber.get(2) : 0;
  }

  /* ---------------------------------------------------------------- announce (screen readers) */
  function announce(text) {
    if (!text || text === S.lastAnnounce) return;
    S.lastAnnounce = text;
    announceEl.textContent = text;
  }

  /* ---------------------------------------------------------------- static / grain */
  let snowTimer = 0;
  function drawNoise() {
    const d = snowCx.createImageData(96, 72);
    const px = d.data;
    for (let i = 0; i < px.length; i += 4) { const v = Math.random() * 255; px[i] = px[i + 1] = px[i + 2] = v; px[i + 3] = 255; }
    snowCx.putImageData(d, 0, 0);
  }
  function snowOn(minMs, hold = false) {
    const now = performance.now();
    S.snowing = true; S.snowHold = hold;
    S.snowMin = now + minMs; S.snowCap = now + 1500;
    screen.classList.add('is-snow'); screen.classList.remove('is-grain');
    drawNoise();
    if (!reduced() && !snowTimer) snowTimer = setInterval(snowStep, 70);
  }
  function snowOff() {
    S.snowing = false;
    screen.classList.remove('is-snow'); screen.classList.add('is-grain'); // a frozen frame stays as faint grain
    clearInterval(snowTimer); snowTimer = 0;
  }
  function snowStep() {
    if (document.hidden) return;
    if (!reduced()) drawNoise();
    snowRelease();
  }
  // hold the static until the picture is playing (cap ~1.5s, then the poster shows), but never under 400ms
  function snowRelease() {
    if (!S.snowing || S.snowHold) return;
    const now = performance.now();
    if (now >= S.snowCap || (S.playing && now >= S.snowMin)) snowOff();
  }
  rmq.addEventListener('change', () => {
    if (reduced()) { clearInterval(snowTimer); snowTimer = 0; }
    else if (S.snowing && !snowTimer) snowTimer = setInterval(snowStep, 70);
  });

  /* ---------------------------------------------------------------- video loading */
  function mediaPlay() {
    const seq = S.loadSeq;
    const p = video.play();
    if (p && p.catch) {
      p.catch((err) => {
        if (seq !== S.loadSeq || !S.pendingPlay) return;
        if (err && err.name === 'NotAllowedError') {
          clearTimeout(loadWatch); S.loading = false;
          S.needTap = true; S.playing = false; render();
        }
        // AbortError: a newer load interrupted this play(), which is fine
      });
    }
  }

  // Load `film` at `offset` seconds. play=false leaves it parked (rewind keeps stepping from there).
  // attempt > 0 only for the automatic retries below; every other load starts a fresh retry budget.
  function loadFilm(film, offset, play = true, attempt = 0) {
    const retry = S.lost;
    S.loadSeq++;
    S.attempt = attempt; if (!attempt) S.weak = false;
    S.lost = false; S.lostReason = ''; S.ended = false; S.needTap = false; S.playing = false;
    S.pendingOffset = Math.max(0, offset); S.pendingPlay = play;
    S.loading = play;
    clearTimeout(loadWatch);
    if (play) watchLoad();
    if (S.mode !== 'off') S.snowHold = false;
    video.poster = film.poster || '';
    if (!retry && !video.error && S.loadedSrc === film.src && video.readyState >= 1) { // same healthy file: just seek
      S.playing = !video.paused && !video.ended;
      S.loading = play && !S.playing;
      seekTo(S.pendingOffset, film);
      if (play) mediaPlay(); else video.pause();
      return;
    }
    S.loadedSrc = film.src;
    video.src = film.src;
    video.load();
  }
  function seekTo(t, film) {
    const d = Number.isFinite(video.duration) && video.duration > 0 ? video.duration : (film ? film.duration : Infinity);
    try { video.currentTime = clamp(t, 0, Math.max(0, d - 0.05)); } catch (e) { /* not seekable yet */ }
  }
  function unload() {
    S.loadSeq++; S.pendingPlay = false; S.loading = false; S.needTap = false;
    video.pause();
    clearTimeout(loadWatch);
    video.removeAttribute('src');
    video.removeAttribute('poster');
    video.load();
    S.playing = false; S.loadedSrc = '';
  }

  video.addEventListener('loadedmetadata', () => {
    // The broadcast moves while a phone downloads metadata. Seek to now once,
    // but never override a pause/stop requested while the file was loading.
    if (S.mode === 'live' && S.isLive && S.pendingPlay && S.cur) {
      S.pendingOffset = Math.max(0, bnow() - S.cur.start);
    }
    seekTo(S.pendingOffset, S.mode === 'tape' ? S.film : S.cur && S.cur.film);
    video.playbackRate = S.cmd === 'ff' ? 8 : 1; // loading a file resets the rate
    if (S.pendingPlay) mediaPlay();
  });
  video.addEventListener('playing', () => {
    if (!S.pendingPlay) { video.pause(); return; }
    clearTimeout(loadWatch); S.loading = false; S.lost = false; S.lostReason = '';
    S.playing = true; S.needTap = false; S.weak = false;
    if (S.mode !== 'off') S.snowHold = false;
    snowRelease(); render();
  });
  const buffering = () => {
    if (!S.pendingPlay || S.lost || S.needTap || S.mode === 'off') return;
    S.playing = false;
    if (!S.loading) { S.loading = true; watchLoad(); }
    render();
  };
  video.addEventListener('waiting', buffering);
  // Seeking cached frames isn't buffering. WebKit can dispatch `playing`
  // before `seeking`, then only `seeked`; waiting is the actual stall signal.
  video.addEventListener('pause', () => { S.playing = false; render(); });
  video.addEventListener('ended', onEnded);
  // MediaError codes: 1 aborted (we replaced the source ourselves: ignore), 2 network, 3 decode, 4 source missing / unsupported.
  // A dropped phone connection reports 2, or 4 when the very first request fails, so those two get RETRY_MS.length
  // quiet reloads before the screen says NO SIGNAL with the honest reason. A decode error is never retried.
  const ERR_TEXT = { 2: 'network error', 3: 'decode error', 4: 'file missing or unsupported' };
  const RETRY_MS = [1500, 4000];
  video.addEventListener('error', () => {
    if (!video.getAttribute('src')) return;
    const code = video.error ? video.error.code : 0;
    if (code === 1) return;
    if ((code === 2 || code === 4) && S.pendingPlay && S.attempt < RETRY_MS.length) { retryLater(); return; }
    fail(ERR_TEXT[code] || 'unknown error');
  });
  // The picture counts as up only on the `playing` event (frames are really rolling), never on metadata alone.
  // A slow phone can take longer than 20s to deliver the first bytes; that is still loading, not a lost signal,
  // so the watch only says so on the glass and lets the request finish.
  // loadWatch holds the one pending automatic timer of the current load (slow notice or retry): anything that
  // clears it, a newer load (loadSeq) or pause/stop/rewind (pendingPlay) cancels that automatic work.
  let loadWatch = 0;
  function watchLoad() {
    clearTimeout(loadWatch);
    const seq = S.loadSeq;
    loadWatch = setTimeout(() => {
      if (seq !== S.loadSeq || S.mode === 'off' || S.playing || S.needTap || S.lost || !S.pendingPlay) return;
      S.weak = true; render();
    }, 20000);
  }
  function retryLater() {
    const seq = S.loadSeq; const attempt = S.attempt + 1;
    const film = S.mode === 'tape' ? S.film : S.cur && S.cur.film;
    const at = video.currentTime || S.pendingOffset;
    clearTimeout(loadWatch);
    S.loading = true; S.playing = false; S.weak = true;
    loadWatch = setTimeout(() => {
      if (seq !== S.loadSeq || !S.pendingPlay || S.mode === 'off' || !film) return;
      const a = S.mode === 'live' && S.isLive ? airingAt(channels[S.ch], bnow()) : null;
      if (a) { S.cur = a; loadFilm(a.film, a.offset, true, attempt); } else loadFilm(film, at, true, attempt);
      render();
    }, RETRY_MS[S.attempt]);
    render();
  }
  function fail(reason) {
    clearTimeout(loadWatch);
    S.lost = true; S.loading = false; S.playing = false; S.lostReason = reason; S.lostAt = performance.now();
    snowOn(0); // no signal: a burst of static, then the poster is left on the glass
    render();
  }
  video.addEventListener('volumechange', renderSound);
  video.addEventListener('seeked', () => { if (S.cmd === 'rew') stepRewind.busy = false; });

  // Everything time-based that belongs to the previous channel / tape must not fire into the next one.
  function cancelStale() {
    stopRewind();
    clearTimeout(loadWatch);
    clearTimeout(typedNo.timer); typedNo.active = false; S.typed = '';
    clearTimeout(typedCh.timer); typedCh.s = '';
    S.notice = ''; S.noticeUntil = 0;
    for (const c of ttx.querySelectorAll('.bump')) c.remove();
  }

  /* ---------------------------------------------------------------- live broadcast */
  function tuneLive(i, { withStatic = true, flash = true, historyMode = 'push' } = {}) {
    S.ch = ((i % channels.length) + channels.length) % channels.length;
    if (historyMode) setFilmParam('', historyMode);
    cancelStale();
    S.mode = 'live'; S.tape = null; S.film = null; S.seq = null;
    S.cmd = 'play'; S.isLive = true; S.ended = false; S.lost = false;
    stopRewind();
    video.playbackRate = 1;
    if (flash) S.flashUntil = performance.now() + 3200;
    const a = airingAt(channels[S.ch], bnow());
    if (!a) { // nothing to air: static and a quiet line
      S.mode = 'off'; S.cur = null;
      unload();
      snowOn(0, true);
      render(); syncAll();
      return;
    }
    S.cur = a;
    S.mode = 'live';
    if (withStatic) snowOn(400);
    loadFilm(a.film, a.offset, true);
    S.lastDrift = performance.now();
    render(); syncAll();
  }

  // LIVE: snap back to the broadcast. Reuses the loaded file when it is still the right film (fast).
  function goLive() {
    if (S.mode === 'tape') { eject(); return; }
    if (S.mode === 'off') { tuneLive(returnChannel()); return; }
    const a = airingAt(channels[S.ch], bnow());
    // Already at the live edge: another tap must not seek/rebuffer the picture.
    if (a && S.isLive && S.cmd === 'play' && S.playing && !S.lost &&
        S.loadedSrc === a.film.src && !video.paused && !video.seeking &&
        Math.abs(video.currentTime - a.offset) < 2) return;
    S.cmd = 'play'; S.isLive = true; S.ended = false;
    S.pendingPlay = true; S.needTap = false;
    stopRewind();
    video.playbackRate = 1;
    if (!a) { tuneLive(S.ch); return; }
    if (S.cur && S.loadedSrc === a.film.src && video.readyState >= 1 && !S.lost && !video.error) {
      S.cur = a; S.flashUntil = performance.now() + 2500;
      S.playing = !video.paused && !video.ended;
      S.loading = !S.playing; watchLoad();
      seekTo(a.offset, a.film); mediaPlay();
    } else {
      S.cur = a; S.flashUntil = performance.now() + 2500;
      snowOn(250);
      loadFilm(a.film, a.offset, true);
    }
    S.lastDrift = performance.now();
    render();
  }

  function watchT() { return S.cur ? S.cur.start + (video.currentTime || 0) : bnow(); }
  function behind() { return S.mode === 'live' && !S.isLive ? behindLive(watchT(), bnow()) : 0; }

  // a film ended on the glass
  function onEnded() {
    if (S.mode === 'tape') {
      // a stale or repeated `ended` (a newer load already replaced this one, or this load already acted) must not advance twice
      if (!video.ended || S.ended || S.endedSeq === S.loadSeq) return;
      S.endedSeq = S.loadSeq;
      if (S.seq && S.seq.pos < S.seq.items.length - 1) { seqGo(S.seq.pos + 1); return; } // natural end of an answer = Skip
      endTape();
      return;
    }
    if (S.mode !== 'live' || !S.cur) return;
    const n = nextAiring(channels[S.ch], S.cur);
    if (!n) return;
    const b = bnow();
    if (S.isLive) {
      // The file finished a hair before the schedule says it should: hold the last frame; upkeep() rolls over at the boundary.
      if (b < S.cur.end - 0.05) return;
      const a = airingAt(channels[S.ch], b);
      if (a) { S.cur = a; snowOn(250); loadFilm(a.film, a.offset, true); }
    } else if (n.start >= b - 0.5) {
      goLive(); // a time-shifted viewer has caught up with the broadcast
    } else {
      S.cur = n; snowOn(250); loadFilm(n.film, 0, S.cmd !== 'pause' && S.cmd !== 'stop'); // carry on into the next airing from its start
    }
    render();
  }

  /* ---------------------------------------------------------------- tapes */
  // The Back/Skip order for a tape: a standalone film (no series) is just its own answers; a question in a series
  // continues into the next question of the SAME series on the SAME channel, and stops after the last one (no wrap).
  function buildSeq(tape, clip) {
    const group = tape.series ? tapes.filter((t) => t.series === tape.series && t.channel === tape.channel) : [tape];
    const items = [];
    for (const t of group) t.clips.forEach((film, i) => items.push({ tape: t, film, n: i + 1, of: t.clips.length }));
    const pos = Math.max(0, items.findIndex((it) => it.tape === tape && it.film === tape.clips[clip]));
    return { items, pos };
  }
  const hasAnswers = (tape, sq) => sq.items.length > 1 || tape.series || tape.clips.some((f) => f.label);
  const liveSequences = new Map();
  function currentSeq() {
    if (S.mode === 'tape') return S.seq;
    if (S.mode !== 'live' || !S.cur) return null;
    const id = S.cur.film.id;
    if (!liveSequences.has(id)) {
      const match = tapeOfFilm.get(id);
      const sq = match && buildSeq(match.tape, match.i);
      liveSequences.set(id, sq && hasAnswers(match.tape, sq) ? sq : null);
    }
    return liveSequences.get(id);
  }
  function endTape() {
    S.pendingPlay = false; S.loading = false; clearTimeout(loadWatch);
    video.pause();
    S.ended = true; S.cmd = 'stop'; video.playbackRate = 1; stopRewind(); S.flashUntil = performance.now() + 4000;
    syncSeq(); render();
  }
  function enterItem(it, pos, historyMode = 'replace') { // answers update the current history entry; deliberate tape/channel choices add one
    S.mode = 'tape'; S.tape = it.tape; S.film = it.film; S.cur = null; S.isLive = false;
    if (S.seq) S.seq.pos = pos;
    S.cmd = 'play'; S.ended = false; S.lost = false;
    video.playbackRate = 1;
    S.flashUntil = performance.now() + 3200;
    if (historyMode) setFilmParam(it.n === 1 ? it.tape.id : it.film.id, historyMode); // a clip permalink once past the first answer
  }
  function loadTape(tape, { clip = 0, scroll = false, push = true } = {}) {
    if (!tape || !tape.clips[clip]) return;
    cancelStale();
    stopRewind();
    const sq = buildSeq(tape, clip);
    S.seq = hasAnswers(tape, sq) ? sq : null;
    enterItem(sq.items[sq.pos], sq.pos, push ? 'push' : false);
    snowOn(600);
    loadFilm(S.film, 0, true);
    syncTapeUi(); syncAll(); render();
    announce(`Tape in: ${tape.title}`);
    if (scroll) stage.scrollIntoView({ behavior: reduced() ? 'auto' : 'smooth', block: 'start' });
  }
  // Skip / Back / natural end: move to another answer (or the first answer of the neighbouring question), and play it.
  function seqGo(pos) {
    const sq = currentSeq();
    if (!sq || pos < 0 || pos >= sq.items.length) return;
    const wasLive = S.mode === 'live';
    cancelStale();
    stopRewind();
    const it = sq.items[pos];
    const crossed = it.tape !== sq.items[sq.pos].tape;
    // Skipping a broadcast answer starts the on-demand tape. Never mutate the
    // cached live sequence: LIVE must still describe the answer actually airing.
    S.seq = { items: sq.items, pos };
    enterItem(it, pos, wasLive ? 'push' : 'replace');
    snowOn(250);
    loadFilm(it.film, 0, true);
    syncTapeUi(); syncAll(); render();
    announce(`${crossed ? `Next question: ${it.tape.title}. ` : ''}${answerText(it)}`);
  }
  function seqSkip() {
    const sq = currentSeq();
    if (!sq || S.ended) return;
    if (sq.pos < sq.items.length - 1) seqGo(sq.pos + 1);
    else {
      if (S.mode === 'live') {
        cancelStale(); S.seq = { items: sq.items, pos: sq.pos };
        enterItem(sq.items[sq.pos], sq.pos, 'push'); syncTapeUi(); syncAll();
      }
      endTape(); // the last answer of the last question: the tape ends here
    }
  }
  function seqBack() {
    const sq = currentSeq();
    if (!sq || sq.pos <= 0) return;
    seqGo(sq.pos - 1);
  }
  const answerText = (it) => (it.film.label ? `${it.film.label} · ${it.n}/${it.of}` : `Answer ${it.n} of ${it.of}`);
  const answerShort = (it) => (it.film.label ? `${it.film.label} · ${it.n} / ${it.of}` : `${it.n} / ${it.of}`);
  function returnChannel() {
    // Keep the viewer's last channel if it is on air. Otherwise return to the
    // tape's channel (or the first active one), never an empty slot by accident.
    if (channels[S.ch].films.length) return S.ch;
    const tapeChannel = S.tape && chOfTape(S.tape);
    if (tapeChannel && tapeChannel.films.length) return channels.indexOf(tapeChannel);
    const active = channels.findIndex((c) => c.films.length);
    return active < 0 ? S.ch : active;
  }
  function eject() {
    if (S.mode !== 'tape') { goLive(); return; }
    const was = S.tape;
    tuneLive(returnChannel());
    // On a phone the transport can be below the picture. Bring a cropped
    // picture back into view, without a scroll
    // animation fighting the cassette's exit. Leave an already visible set alone.
    if (!stage.classList.contains('is-big') && screen.getBoundingClientRect().top < 0) {
      stage.scrollIntoView({ behavior: 'instant', block: 'start' });
    }
    announce(`Tape ejected${was ? `: ${was.title}` : ''}. Back to the broadcast.`);
  }
  function setFilmParam(id, historyMode = 'replace') {
    try {
      const u = new URL(location.href);
      if (id) u.searchParams.set('film', id); else u.searchParams.delete('film');
      u.searchParams.set('channel', channels[S.ch].number);
      u.searchParams.delete('ch');
      if (u.href !== location.href) history[historyMode === 'push' ? 'pushState' : 'replaceState'](history.state, '', u.pathname + u.search + u.hash);
    } catch (e) { /* ignore */ }
  }

  /* ---------------------------------------------------------------- transport */
  let rewTimer = 0;
  function stopRewind() { clearInterval(rewTimer); rewTimer = 0; stepRewind.busy = false; }
  function stepRewind() {
    if (S.cmd !== 'rew') { stopRewind(); return; }
    if (stepRewind.busy || video.seeking || video.readyState < 1) return;
    const t = video.currentTime - 3;
    if (t >= 0) { stepRewind.busy = true; video.currentTime = t; setTimeout(() => { stepRewind.busy = false; }, 250); return; }
    if (S.mode === 'tape' || !S.cur) { video.currentTime = 0; S.cmd = 'stop'; stopRewind(); render(); return; }
    // time-shifted: cross into the previous airing at its end
    const prev = S.cur.start > 0 ? airingAt(channels[S.ch], S.cur.start - 1e-3) : null;
    if (!prev || prev.start < 0) { video.currentTime = 0; S.cmd = 'stop'; stopRewind(); render(); return; }
    S.cur = prev;
    stepRewind.busy = true;
    loadFilm(prev.film, Math.max(0, prev.film.duration - 3), false);
  }
  function startRewind() {
    video.pause(); video.playbackRate = 1;
    if (!rewTimer) rewTimer = setInterval(stepRewind, 100);
  }

  function command(c) {
    if (S.mode === 'off') { if (c === 'live') goLive(); return; }
    if (c === 'live') { goLive(); return; }
    S.flashUntil = performance.now() + 2500;
    S.needTap = false;
    if (c === 'play') {
      S.pendingPlay = true;
      if (S.lost || video.error) { // lost, or paused while a retry was pending: Play reloads now with a fresh budget
        if (S.mode === 'live' && S.isLive) { goLive(); return; }
        S.cmd = 'play'; video.playbackRate = 1; stopRewind();
        loadFilm(S.mode === 'tape' ? S.film : S.cur.film, video.currentTime || S.pendingOffset, true);
        render(); syncAll(); return;
      }
      if (video.readyState < 3 || !S.playing) { S.loading = true; watchLoad(); }
      if (S.ended) { S.ended = false; S.cmd = 'play'; seekTo(0, S.film); mediaPlay(); }
      else { stopRewind(); video.playbackRate = 1; S.cmd = 'play'; mediaPlay(); }
    } else if (c === 'pause') {
      S.pendingPlay = false; S.loading = false; clearTimeout(loadWatch); snowOff();
      stopRewind(); video.playbackRate = 1;
      S.cmd = 'pause'; if (S.mode === 'live') S.isLive = false; video.pause();
    } else if (c === 'stop') {
      S.pendingPlay = false; S.loading = false; clearTimeout(loadWatch); snowOff();
      stopRewind(); video.playbackRate = 1; video.pause(); S.cmd = 'stop';
      if (S.mode === 'tape') { S.pendingOffset = 0; seekTo(0, S.film); S.ended = false; } else S.isLive = false;
    } else if (c === 'rew') {
      S.pendingPlay = false; S.loading = false; clearTimeout(loadWatch); snowOff();
      if (S.mode === 'live') S.isLive = false;
      S.ended = false; S.cmd = 'rew'; startRewind();
    } else if (c === 'ff') {
      if (S.mode === 'live' && S.isLive) { return; } // can't run ahead of the broadcast
      if (S.ended) return;
      S.pendingPlay = true;
      stopRewind(); S.cmd = 'ff'; video.playbackRate = 8; mediaPlay();
    }
    render(); syncAll();
  }

  // background upkeep: live roll-over, drift correction, catching up with the live edge
  function upkeep() {
    snowRelease();
    if (S.mode === 'off') return;
    const now = performance.now();
    if (S.mode === 'live' && S.cur && !S.lost) {
      const b = bnow();
      if (S.isLive && S.cmd === 'play') {
        if (b >= S.cur.end - 0.02) { // the schedule rolled over to the next airing
          const a = airingAt(channels[S.ch], b);
          if (a) { S.cur = a; S.flashUntil = now + 3200; snowOn(250); loadFilm(a.film, a.offset, true); }
        } else if (now - S.lastDrift >= 10000 && video.readyState >= 2 && !video.seeking) {
          S.lastDrift = now;
          const expected = b - S.cur.start;
          if (Math.abs(video.currentTime - expected) > 2) seekTo(expected, S.cur.film);
        }
      } else if (!S.isLive) {
        if ((S.cmd === 'play' || S.cmd === 'ff') && behindLive(watchT(), b) === 0) {
          // caught up while time-shifted: snap to LIVE
          S.cmd = 'play'; video.playbackRate = 1; S.isLive = true;
          const a = airingAt(channels[S.ch], b);
          if (a && a.start === S.cur.start) seekTo(a.offset, a.film);
          else if (a) { S.cur = a; loadFilm(a.film, a.offset, true); }
          S.lastDrift = now;
        }
      }
    }
    // Lost on LIVE (retries used up): the next programme gets a fresh try. The same file is not reloaded on a timer
    // forever; Play or LIVE retries it at once.
    if (S.lost && S.mode === 'live' && S.isLive && S.cmd === 'play' && S.cur) {
      const a = airingAt(channels[S.ch], bnow());
      if (a && a.start !== S.cur.start) { S.lastDrift = now; S.cur = a; loadFilm(a.film, a.offset, true); }
    }
  }

  /* ---------------------------------------------------------------- on-screen display and counters */
  const TB = [
    ['rew', '◄◄', 'Rewind'], ['play', '►', 'Play'], ['pause', '❙❙', 'Pause'],
    ['ff', '►►', 'Fast forward'], ['stop', '■', 'Stop'], ['live', 'LIVE', 'Back to the live broadcast'],
  ];
  tbar.replaceChildren(...TB.map(([c, glyph, label]) => {
    const b = document.createElement('button');
    b.type = 'button'; b.dataset.c = c; b.setAttribute('aria-label', label); b.setAttribute('aria-pressed', 'false');
    b.textContent = glyph; if (c === 'live') b.className = 'live';
    return b;
  }));
  tbar.addEventListener('click', (e) => { const b = e.target.closest('button'); if (b) command(b.dataset.c); });

  // Answer controls belong to the programme, whether on air or on demand.
  // A standalone film / empty channel still keeps the plain deck.
  const seqEl = $('#rtv-seq');
  const sqQ = $('#rtv-sqq'); const sqA = $('#rtv-sqa');
  const sqBack = $('#rtv-sqback'); const sqSkip = $('#rtv-sqskip');
  sqBack.addEventListener('click', seqBack);
  sqSkip.addEventListener('click', seqSkip);
  function syncSeq() {
    const sq = currentSeq();
    seqEl.hidden = !sq;
    if (!sq) return;
    const it = sq.items[sq.pos];
    // One question line and a compact position ("1 / 12"); the series and question count are not repeated here.
    setText(sqQ, 'sqq', it.tape.title);
    const full = answerText(it);
    if (lastDom.sqa !== full) {
      lastDom.sqa = full;
      const shown = document.createElement('span'); shown.setAttribute('aria-hidden', 'true'); shown.textContent = answerShort(it);
      const said = document.createElement('span'); said.className = 'rtv-sr'; said.textContent = full;
      sqA.replaceChildren(shown, said);
    }
    sqBack.disabled = sq.pos <= 0;
    sqSkip.disabled = S.ended;
  }

  function status() {
    if (S.mode === 'off') return '';
    if (S.lost) return 'NO SIGNAL';
    if (S.mode === 'tape' && S.ended) return 'END OF TAPE';
    if (S.cmd === 'pause') return 'PAUSE ❙❙';
    if (S.cmd === 'stop') return 'STOP ■';
    if (S.loading) return 'LOADING…';
    if (S.cmd === 'rew') return '◄◄ REW';
    if (S.cmd === 'ff') return 'FF ►►';
    if (S.mode === 'live' && S.isLive) return '● LIVE';
    return S.mode === 'tape' ? 'TAPE ►' : 'PLAY ►';
  }
  const ch = () => channels[S.ch];

  let lastDom = {};
  function setText(el, key, text) { if (lastDom[key] !== text) { lastDom[key] = text; el.textContent = text; } }

  function render() {
    const now = performance.now();
    const flash = now < S.flashUntil;
    const st = status();
    const b = behind();
    const title = S.mode === 'tape' ? (S.tape && S.tape.title) : (S.cur && S.cur.film.title) || '';
    setText(osd.tl, 'tl', S.needTap ? 'TAP TO PLAY ►' : (flash || st !== '● LIVE') ? st : '');
    setText(osd.tr, 'tr', S.mode === 'tape' ? 'VCR' : `CH ${nn(ch().number)}`);
    let bl = '';
    if (S.mode === 'off') bl = 'nothing on. try another channel.';
    else if (S.lost) bl = 'no signal. press play to retry.';
    else if (S.mode === 'tape' && S.ended) bl = 'be kind. please rewind.';
    else if (now < S.noticeUntil) bl = S.notice;
    else if (S.weak && S.loading) bl = 'weak signal. still tuning in.';
    else if (flash && S.mode === 'tape' && S.seq) bl = `${S.seq.items[S.seq.pos].n} / ${S.seq.items[S.seq.pos].of}`; // the question is in the deck panel, not on the glass
    else if (flash) bl = `${S.mode === 'tape' ? 'TAPE' : ch().name.toUpperCase()} · ${title}`;
    setText(osd.bl, 'bl', bl);
    const pos = video.currentTime || 0;
    let br = '';
    if (S.mode === 'live' && b >= 2) br = `-${timecode(b)}`;
    else if (S.mode !== 'off' && (flash || S.cmd !== 'play' || S.mode === 'tape')) br = timecode(pos);
    setText(osd.br, 'br', br);
    setText(vfd, 'vfd', S.mode === 'live' && b >= 2 ? `-${timecode(b)}` : timecode(S.mode === 'off' ? 0 : pos));
    screen.classList.toggle('is-track', S.cmd === 'rew' || S.cmd === 'ff');
    screen.classList.toggle('is-paused', S.cmd === 'pause' || S.cmd === 'stop');
    cass.classList.toggle('is-spin', S.mode === 'tape' && S.cmd !== 'pause' && S.cmd !== 'stop' && !S.ended);
    syncTbar();
    syncSeq();
    renderSound();
    if (S.lost) announce(`No signal: ${S.lostReason}.`);
    else if (S.mode === 'off') announce(`Channel ${nn(ch().number)}, ${ch().name}. Nothing on.`);
    else announce(S.mode === 'tape' ? `Tape: ${title}.${S.seq ? ` ${answerText(S.seq.items[S.seq.pos])}.` : ''} ${st}` : `Channel ${nn(ch().number)}, ${ch().name}. ${title}. ${st}`);
  }

  function syncTbar() {
    const live = S.mode === 'live' && S.isLive && S.cmd === 'play' && S.playing && !S.lost;
    for (const b of tbar.children) {
      const c = b.dataset.c;
      let on = false;
      if (c === 'play') on = S.cmd === 'play' && !live && S.mode !== 'off' && !S.ended;
      else if (c === 'pause') on = S.cmd === 'pause';
      else if (c === 'rew') on = S.cmd === 'rew';
      else if (c === 'ff') on = S.cmd === 'ff';
      else if (c === 'stop') on = S.cmd === 'stop';
      else if (c === 'live') on = live;
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    }
  }

  function renderSound() {
    const muted = video.muted;
    soundBtn.setAttribute('aria-pressed', muted ? 'false' : 'true');
    soundBtn.setAttribute('aria-label', muted ? 'Turn sound on' : 'Sound on. Turn sound off');
    setText(soundBtn, 'snd', muted ? '► tap for sound' : '♪ sound on');
    soundBtn.hidden = S.mode === 'off';
  }
  video.defaultMuted = true; video.muted = true; // autoplay must start muted; once unmuted it stays unmuted all session
  soundBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    video.muted = !video.muted;
    if (!video.muted) { video.volume = 1; if (video.paused && S.cmd === 'play') mediaPlay(); }
    renderSound();
  });

  /* ---------------------------------------------------------------- side panel, index, keypad */
  function syncAll() {
    syncTapeUi();
    chnum.textContent = nn(ch().number);
    if (S.ttMode === 'tv' && !typedNo.active) rl.textContent = S.mode === 'tape' ? 'VCR' : `CH ${nn(ch().number)}`;
    slot.textContent = S.mode === 'tape' ? '▸ TAPE IN' : 'BROADCAST · NO TAPE';
    renderIndex(true);
  }
  const typedNo = { active: false, timer: 0 };

  function changeChannel(delta) { tuneLive(S.ch + delta); }
  for (const b of root.querySelectorAll('.rtv-chb')) b.addEventListener('click', () => changeChannel(Number(b.dataset.d)));

  // ?remote=mono|active|grey: three quiet restyles of the channel index (open item O1). Default mono.
  const skin = ['mono', 'active', 'grey'].includes(q.get('remote')) ? q.get('remote') : 'mono';
  remote.dataset.skin = skin;
  const idxEl = $('#rtv-idx');
  const rows = channels.map((c, i) => {
    // Only list channels with playable films. Retain original indices/numbers for tuning.
    if (!c.films.length) return null;
    const li = document.createElement('li');
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'rtv-ix'; b.dataset.i = String(i);
    b.innerHTML = '<span class="n"></span><span class="nm"></span><span class="ep"></span>';
    li.append(b); idxEl.append(li);
    return { b, n: b.children[0], nm: b.children[1], ep: b.children[2], key: '' };
  });
  idxEl.addEventListener('click', (e) => {
    const b = e.target.closest('.rtv-ix');
    if (b) tuneLive(Number(b.dataset.i));
  });
  function renderIndex() {
    const b = bnow();
    channels.forEach((c, i) => {
      const r = rows[i];
      if (!r) return;
      const a = airingAt(c, b);
      const on = i === S.ch && S.mode !== 'tape';
      const key = `${a ? a.film.id : '-'}|${on}`;
      if (r.key === key) return;
      r.key = key;
      const now = a ? a.film.title : 'off air';
      r.n.textContent = nn(c.number); r.nm.textContent = c.name; r.ep.textContent = `▸ ${now}`;
      if (on) r.b.setAttribute('aria-current', 'true'); else r.b.removeAttribute('aria-current');
      r.b.setAttribute('aria-label', `Channel ${c.number}: ${c.name}, now ${now}`);
    });
    $('#rtv-idxclock').textContent = clockLabel(nowMs());
  }
  const clockLabel = (ms) => new Date(ms).toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit' }).replace(' ', '').toLowerCase();

  const keys = $('#rtv-keys');
  keys.replaceChildren(...[1, 2, 3, 4, 5, 6, 7, 8, 9, 0].map((d) => {
    const b = document.createElement('button');
    b.type = 'button'; b.dataset.d = String(d); b.setAttribute('aria-label', String(d)); b.textContent = String(d);
    return b;
  }));
  keys.addEventListener('click', (e) => { const b = e.target.closest('button'); if (b) pressDigit(b.dataset.d); });

  function flashRl(text) {
    rl.textContent = text; typedNo.active = true;
    clearTimeout(typedNo.timer);
    typedNo.timer = setTimeout(() => { typedNo.active = false; restoreRl(); }, 1500);
  }
  function restoreRl() {
    if (S.ttMode === 'tv') rl.textContent = S.mode === 'tape' ? 'VCR' : `CH ${nn(ch().number)}`;
    else rl.textContent = `P${S.page}`;
  }
  // Channels 10 and up: a first digit that could start a longer number waits a moment for a second one
  // (1 then 0 = 10; 0 then 7 = 07; 1 alone is 01 after the pause). With only 1 to 9 on air a digit tunes at once.
  const typedCh = { s: '', timer: 0 };
  const twoDigit = () => channels.some((c) => c.number >= 10);
  function tuneNumber(s) {
    typedCh.s = ''; clearTimeout(typedCh.timer);
    if (S.ttMode !== 'tv') return;
    const n = Number(s); const i = chIndexByNumber.get(n);
    if (n > 0 && i !== undefined) { typedNo.active = false; tuneLive(i); }
    else flashRl(`NO CH ${s}`);
  }
  function pressChannelDigit(d) {
    const s = typedCh.s + d;
    clearTimeout(typedCh.timer);
    const more = s.length === 1 && twoDigit() && (s === '0' || channels.some((c) => c.number >= Number(s) * 10 && c.number <= Number(s) * 10 + 9));
    if (!more) { tuneNumber(s); return; }
    typedCh.s = s;
    flashRl(`CH ${s}-`);
    typedCh.timer = setTimeout(() => tuneNumber(s), 1200);
  }
  function pressDigit(d) {
    if (S.ttMode === 'tv') { pressChannelDigit(d); return; }
    S.typed += d;
    rl.textContent = `P${S.typed.padEnd(3, '-')}`;
    if (S.typed.length === 3) { const p = Number(S.typed); S.typed = ''; goPage(p); }
  }

  /* ---------------------------------------------------------------- teletext */
  const COLS = 36; const ROWS = 17;
  const FX = { 100: [200, 300, 400, 600], 200: [100, 300, 400, 600], 300: [100, 200, 400, 600], 400: [100, 200, 300, 600],
    500: [100, 200, 300, 600], 600: ['world', 200, 300, 100], 777: ['bump', 'bump', 'bump', 100], 888: [100, 200, 300, 600] };
  const FXL = { 100: 'Index', 200: 'Now', 300: 'Tonite', 400: 'Inside', 500: 'Vignettes', 600: 'World', world: 'World', bump: 'Bump', 777: 'Bumps', 888: 'Subs' };
  const clockOf = (ms) => clockLabel(ms);
  const cut = (s, n) => (s.length > n ? s.slice(0, n - 1) + '…' : s);
  const chByNumber = (n) => channels[chIndexByNumber.get(n)] || null;
  const FT = (a, b, c, d) => `{R}${a.padEnd(8)}{G}${b.padEnd(8)}{Y}${c.padEnd(8)}{B}${d.padEnd(8)}`;
  const dots = (a, p) => `${a} ${'.'.repeat(Math.max(2, 28 - a.length - String(p).length))} `;
  const rule = '{w}' + '─'.repeat(COLS - 2);

  const pageText = (n) => str(ttPages[String(n)] ?? ttPages[n]);
  function contentPage(n, title) {
    const text = pageText(n);
    if (text.trim()) return text.split('\n');
    return [`{dh}{y}${title}`, '', '{w}nothing on this page yet.', '{w}check back soon.'];
  }

  // Now (200) and Tonite (300) list every channel. Up to 13 fit one page; a bigger line-up is split into pages of 12
  // (200, 201, 202 ... and 300, 301 ...) so no channel is ever cut off. Yellow turns to the next page.
  const PER = channels.length > 13 ? 12 : Math.max(1, channels.length);
  const SUBS = Math.max(1, Math.ceil(channels.length / PER));
  for (let i = 1; i < SUBS; i++) { FXL[200 + i] = 'More'; FXL[300 + i] = 'More'; }
  const subOf = (p) => { // {base, sub} for 200..2xx and 300..3xx that exist, else null
    const base = p >= 200 && p < 300 ? 200 : p >= 300 && p < 400 ? 300 : 0;
    return base && p - base < SUBS ? { base, sub: p - base } : null;
  };
  function listPage(base, sub) {
    const b = bnow(); const now = base === 200;
    const mark = SUBS > 1 ? ` {c}${sub + 1}/${SUBS}` : '';
    const out = [now ? `{y}NOW ON AIR${mark}` : `{y}TONIGHT ON REI TV${mark}`, rule];
    const tight = now && channels.length > 6; // six channels fit two lines each in Now; every other list is one line each
    channels.slice(sub * PER, sub * PER + PER).forEach((c) => {
      const a = airingAt(c, b);
      if (!now) {
        const n = a ? nextAiring(c, a) : null;
        out.push(n ? `{c}${clockOf(wallOf(n.start)).padEnd(8)}{w}${cut(c.name, 8).padEnd(9)}{g}${cut(n.film.title, 18)}` : `{c}${''.padEnd(8)}{w}${cut(c.name, 8).padEnd(9)}{g}off air`);
      } else if (tight) {
        out.push(a ? `{c}${nn(c.number)} {w}${cut(c.name, 8).padEnd(9)}{g}${cut(a.film.title, 11).padEnd(12)}{y}til ${clockOf(wallOf(a.end))}` : `{c}${nn(c.number)} {w}${cut(c.name, 8).padEnd(9)}{g}off air`);
      } else {
        out.push(`{c}${nn(c.number)} {w}${cut(c.name.toUpperCase(), 28)}`);
        out.push(a ? `   {g}${cut(a.film.title, 20)} {y}til ${clockOf(wallOf(a.end))}` : '   {g}off air');
      }
    });
    if (SUBS > 1) out.push(`{w}${sub + 1 < SUBS ? `more on page ${base + sub + 1}` : `back to page ${base}`}`);
    return out.slice(0, ROWS - 2);
  }
  // the four coloured buttons for a page; on a split list, yellow goes to the next page of the same list
  function fxFor(p) {
    const s2 = subOf(p);
    const fx = (FX[s2 ? s2.base : p] || FX[100]).slice();
    if (s2 && SUBS > 1) fx[2] = s2.base + ((s2.sub + 1) % SUBS);
    return fx;
  }

  const PAGES = {
    100() {
      const text = pageText(100);
      if (text.trim()) return text.split('\n');
      const li = [['NOW ON AIR', 200], ['TONIGHT', 300]];
      const c3 = chByNumber(3); const c2 = chByNumber(2);
      li.push([(c3 ? c3.name : 'CHANNEL 03').toUpperCase(), 400], [(c2 ? c2.name : 'CHANNEL 02').toUpperCase(), 500], ['THE WORLD', 600]);
      if (bumps.length) li.push(['BUMPS', 777]);
      return ['{dh}{w}rei{c} tv {y}text', '', ...li.map(([a, p]) => '{c}' + dots(cut(a, 24), p) + '{y}' + p), '', FT('Now', 'Tonite', 'Inside', 'World')];
    },
    200: () => listPage(200, 0),
    300: () => listPage(300, 0),
    400: () => contentPage(400, (chByNumber(3) ? chByNumber(3).name : 'channel 03').toLowerCase()),
    500: () => contentPage(500, (chByNumber(2) ? chByNumber(2).name : 'channel 02').toLowerCase()),
    600() {
      const text = pageText(600);
      const lines = text.trim() ? text.split('\n') : ['{dh}{w}the world', '', '{w}nothing on this page yet.'];
      return [...lines, '', '{y}press RED to leave the broadcast.'];
    },
    777() {
      return bumps.length ? ['{y}BUMPS', '', '{w}plain cards between programmes.', '', '{c}press any colour button', '{c}to see one.'] : ['{y}BUMPS', '', '{w}no bumps yet.'];
    },
    888() {
      const text = pageText(888);
      return text.trim() ? text.split('\n') : ['{w}no subtitles on this page.'];
    },
  };

  // {w}{y}{c}{g}{r}{m} text colour, {R}{G}{Y}{B} block background, {dh} double height. Each applies until the next token.
  function parseLine(raw) {
    let dh = false;
    const line = raw.replace('{dh}', () => { dh = true; return ''; });
    const segs = []; let cls = 'c-w'; let last = 0;
    const re = /\{([wycgrmRGYB])\}/g; let m;
    while ((m = re.exec(line))) {
      if (m.index > last) segs.push({ cls, text: line.slice(last, m.index) });
      cls = /[RGYB]/.test(m[1]) ? `bg-${m[1].toLowerCase()}` : `c-${m[1]}`;
      last = re.lastIndex;
    }
    if (last < line.length) segs.push({ cls, text: line.slice(last) });
    return { dh, segs };
  }
  function wrapLine(raw, cols) {
    const { dh, segs } = parseLine(raw);
    const width = dh ? Math.floor(cols / 2) : cols;
    const total = segs.reduce((n, s) => n + s.text.length, 0);
    if (total <= width) return [{ dh, segs }];
    const out = []; let cur = []; let len = 0;
    const flush = () => { out.push({ dh, segs: cur }); cur = []; len = 0; };
    for (const s of segs) {
      for (const w of s.text.split(/(\s+)/)) {
        if (!w) continue;
        if (len + w.length > width && len > 0 && w.trim()) { flush(); }
        if (len === 0 && !w.trim()) continue;
        const piece = w.length > width ? w.slice(0, width) : w;
        cur.push({ cls: s.cls, text: piece }); len += piece.length;
      }
    }
    if (cur.length) flush();
    return out;
  }
  function lineEl({ dh, segs }) {
    const d = document.createElement('span');
    d.className = 'ln' + (dh ? ' dh' : '') + (segs.length === 0 ? ' blank' : '');
    for (const s of segs) { const sp = document.createElement('span'); sp.className = s.cls; sp.textContent = s.text; d.append(sp); }
    return d;
  }
  function headerEl(label) {
    const d = new Date(nowMs());
    const day = d.toLocaleDateString('en-GB', { day: '2-digit', month: 'short' });
    const tm = d.toLocaleTimeString('en-GB');
    const l = document.createElement('span');
    l.className = 'ln';
    for (const [cls, text] of [['c-w', `P${label} `], ['c-y', 'REI TV '], ['c-c', `${day} `], ['c-w', tm]]) {
      const sp = document.createElement('span'); sp.className = cls; sp.textContent = text; l.append(sp);
    }
    return l;
  }
  function renderTT() {
    const sp = subOf(S.page);
    const gen = PAGES[S.page] || (sp ? () => listPage(sp.base, sp.sub) : null);
    const raw = gen ? gen() : ['', '{r}page ' + S.page + ' not found.', '', '{w}rei is somewhere else.'];
    // the coloured fastext row is drawn by the page, never part of the copy
    const fxTargets = fxFor(S.page);
    const kept = raw.filter((l) => !/^\{R\}/.test(l));
    let lines = kept.flatMap((l) => wrapLine(l, COLS));
    let used = 0; const fit = [];
    for (const l of lines) { const h = l.dh ? 2 : 1; if (used + h > ROWS - 2) break; used += h; fit.push(l); }
    const frag = document.createDocumentFragment();
    frag.append(headerEl(S.page));
    if (S.page === 888 && pageText(888).trim()) { const sp = document.createElement('span'); sp.style.flex = '1'; frag.append(sp); }
    for (const l of fit) frag.append(lineEl(l));
    const fx = document.createElement('span'); fx.className = 'fxl';
    fxTargets.forEach((t, i) => { const c = document.createElement('span'); c.className = `bg-${'rgyb'[i]}`; c.textContent = FXL[t] || String(t); fx.append(c); });
    frag.append(fx);
    ttx.replaceChildren(frag);
    ttx.setAttribute('aria-label', `Teletext page ${S.page}. Tap to change the view.`);
    renderFx();
    fitTT();
    if (!typedNo.active && !S.typed) rl.textContent = `P${S.page}`;
  }
  // choose a font size so 36 columns and 17 rows fit the glass whatever broadcast face is installed
  function fitTT() {
    if (ttx.hidden) return;
    const W = screen.clientWidth; const H = screen.clientHeight;
    if (!W) return;
    const probe = document.createElement('span');
    probe.textContent = 'M'.repeat(20);
    // individual CSSOM properties only: style.cssText / style attributes are blocked by the page's style-src 'self'
    Object.assign(probe.style, { position: 'absolute', visibility: 'hidden', whiteSpace: 'pre', fontSize: '100px', fontFamily: 'inherit' });
    ttx.append(probe);
    const em = probe.getBoundingClientRect().width / 20 / 100;
    probe.remove();
    const byW = (W * 0.91) / (COLS * (em || 0.6));
    const byH = (H * 0.93) / (ROWS * 1.06);
    ttx.style.fontSize = `${clamp(Math.min(byW, byH), 11, 40)}px`;
  }
  new ResizeObserver(fitTT).observe(screen);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(fitTT);

  function renderFx() {
    const fx = fxFor(S.page);
    fxRow.replaceChildren(...fx.map((t, i) => {
      const b = document.createElement('button');
      b.type = 'button'; b.dataset.f = String(i); b.className = `bg-${'rgyb'[i]}`;
      b.textContent = FXL[t] || String(t);
      if (t === 'bump' && !bumps.length) b.disabled = true;
      b.setAttribute('aria-label', t === 'world' ? 'Red: leave the broadcast, go to The World' : `${'Red Green Yellow Blue'.split(' ')[i]}: ${FXL[t] || t}`);
      return b;
    }));
  }
  const fxRow = $('#rtv-fx');
  fxRow.addEventListener('click', (e) => {
    const b = e.target.closest('button'); if (!b || b.disabled) return;
    const t = fxFor(S.page)[Number(b.dataset.f)];
    if (t === 'world') { location.href = '/world'; return; }
    if (t === 'bump') { showBump(); return; }
    goPage(t);
  });
  function showBump() {
    if (!INDEX_ON || !bumps.length) return;
    if (S.ttMode === 'tv') setMode('mix');
    const card = document.createElement('span');
    card.className = 'bump'; card.textContent = bumps[S.bumpI++ % bumps.length];
    ttx.append(card);
    announce(card.textContent);
    setTimeout(() => card.remove(), 2600);
  }
  let pageTimer = 0;
  function goPage(p) {
    if (!INDEX_ON) return;
    if (S.ttMode === 'tv') setMode('mix');
    clearInterval(pageTimer);
    if (reduced()) { S.page = p; renderTT(); return; }
    let n = 0;
    pageTimer = setInterval(() => { // like real teletext, the counter hunts before it lands
      const h = ttx.firstChild && ttx.firstChild.firstChild;
      if (h) h.textContent = `P${100 + Math.floor(Math.random() * 800)} `;
      if (++n > 6) { clearInterval(pageTimer); S.page = p; renderTT(); }
    }, 70);
  }
  function setMode(m) {
    if (!INDEX_ON && m !== 'tv') return; // teletext stays closed while the index is off
    S.ttMode = m;
    ttx.hidden = m === 'tv';
    ttx.classList.toggle('is-mix', m === 'mix');
    for (const b of root.querySelectorAll('.rtv-modes button')) b.setAttribute('aria-pressed', String(b.dataset.m === m));
    if (m !== 'tv') renderTT(); else { S.typed = ''; restoreRl(); renderFx(); }
  }
  for (const b of root.querySelectorAll('.rtv-modes button')) b.addEventListener('click', () => setMode(b.dataset.m));
  ttx.addEventListener('click', () => setMode(S.ttMode === 'mix' ? 'text' : 'tv')); // Both -> Text -> TV
  renderFx();

  /* ---------------------------------------------------------------- tapes stack */
  const stack = $('#rtv-stack');
  const TX = [0, 14, 4, 18, 8, 2, 16, 6, 12, 0, 10, 20];
  const TR = [-0.6, 0.4, 0, -0.3, 0.7, 0.2, -0.5, 0.3, 0, -0.4, 0.5, -0.2];
  const runtime = (s) => (s < 120 ? `${Math.floor(s / 60)}:${nn(Math.floor(s % 60))}` : `${Math.round(s / 60)} min`);
  const tapeBtns = tapes.map((t, i) => {
    const c = chOfTape(t);
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'rtv-tape'; b.dataset.id = t.id;
    if (t.clips.length > 1 || t.series) b.classList.add('is-q'); // a question: room for two lines of it
    b.style.setProperty('--c', c ? c.color : '#999999');
    b.style.setProperty('--x', `${TX[i % 12]}px`);
    b.style.setProperty('--r', `${TR[i % 12]}deg`);
    const lbl = document.createElement('span'); lbl.className = 'lbl';
    const name = document.createElement('b'); name.textContent = t.tapeLabel || t.title.replace(/^Ep\. \d+ · /, '');
    const small = document.createElement('small');
    if (c) { const cn = document.createElement('span'); cn.className = 'cn'; cn.textContent = `${c.name} · `; small.append(cn); }
    if (t.clips.length > 1) small.append(`${t.clips.length} answers · `);
    small.append(runtime(t.duration));
    lbl.append(name, small);
    const sp = document.createElement('span'); sp.className = 'sp'; sp.textContent = 'SP';
    b.append(lbl, sp);
    return b;
  });
  stack.replaceChildren(...tapeBtns);
  $('#rtv-notapes').hidden = tapes.length > 0;
  // A partly visible cassette should be fully readable when reached by Tab.
  // Scroll only this native row; never move the page or take over swipe input.
  stack.addEventListener('focusin', (e) => {
    const tape = e.target.closest('.rtv-tape');
    if (!tape || !tape.matches(':focus-visible') || stack.scrollWidth <= stack.clientWidth) return;
    const box = stack.getBoundingClientRect(), item = tape.getBoundingClientRect();
    const dx = item.left < box.left + 6 ? item.left - box.left - 6
      : item.right > box.right - 6 ? item.right - box.right + 6 : 0;
    if (dx) stack.scrollBy({left: dx, behavior: 'instant'});
  });
  stack.addEventListener('click', (e) => {
    const b = e.target.closest('.rtv-tape'); if (!b) return;
    if (S.tape && S.tape.id === b.dataset.id) {
      // Selecting the current question brings its player back into view. Only
      // the loaded cassette or LIVE ejects it; keep the answer and pause state.
      stage.scrollIntoView({ behavior: reduced() ? 'auto' : 'smooth', block: 'start' });
      return;
    }
    loadTape(tapeById.get(b.dataset.id), { scroll: true });
  });
  cass.addEventListener('click', () => eject());
  function syncTapeUi() {
    const id = S.tape ? S.tape.id : '';
    tapeBtns.forEach((b) => {
      const gone = b.dataset.id === id;
      b.classList.toggle('is-gone', gone);
      b.setAttribute('aria-pressed', String(gone));
      const t = tapeById.get(b.dataset.id);
      const ans = t.clips.length > 1 ? `, ${t.clips.length} answers` : '';
      b.setAttribute('aria-label', gone ? `Return to tape: ${t.title}${ans}` : `Play tape: ${t.title}${ans}`);
    });
    const loaded = !!S.tape;
    deckwrap.classList.toggle('no-tape', !loaded);
    cass.classList.toggle('is-out', !loaded);
    cass.setAttribute('aria-hidden', String(!loaded));
    cass.tabIndex = loaded ? 0 : -1;
    if (loaded) {
      const c = chOfTape(S.tape);
      cass.style.setProperty('--c', c ? c.color : '#999999');
      $('#rtv-cassl').textContent = S.tape.tapeLabel || S.tape.title;
    }
    slot.textContent = loaded ? '▸ TAPE IN' : 'BROADCAST · NO TAPE';
    restoreRl();
  }

  /* ---------------------------------------------------------------- watch big */
  let bigOpen = false; let bigNative = false;
  function focusables() {
    return [...stage.querySelectorAll('button:not([disabled]):not([hidden]):not([tabindex="-1"]), [href]')].filter((el) => el.offsetParent !== null || el === document.activeElement);
  }
  const outside = () => [remote, $('.rtv-tapes'), $('.rtv-back'), $('.rtv-head'), $('.site-head')].filter(Boolean);
  async function openBig() {
    if (bigOpen) return;
    bigOpen = true;
    outside().forEach((el) => { el.inert = true; });
    stage.classList.add('is-big'); document.documentElement.classList.add('rtv-lock');
    closeBtn.hidden = false; bigBtn.setAttribute('aria-expanded', 'true');
    stage.setAttribute('role', 'dialog'); stage.setAttribute('aria-modal', 'true'); stage.setAttribute('aria-label', 'The Set, full screen');
    bigNative = false;
    if (document.fullscreenEnabled && stage.requestFullscreen) {
      try { await stage.requestFullscreen(); bigNative = true; } catch (e) { bigNative = false; }
    }
    closeBtn.focus();
    fitTT();
  }
  function closeBig() {
    if (!bigOpen) return;
    bigOpen = false;
    outside().forEach((el) => { el.inert = false; });
    stage.classList.remove('is-big'); document.documentElement.classList.remove('rtv-lock');
    closeBtn.hidden = true; bigBtn.setAttribute('aria-expanded', 'false');
    stage.setAttribute('role', 'region'); stage.removeAttribute('aria-modal'); stage.setAttribute('aria-label', 'The Set');
    const back = () => requestAnimationFrame(() => { bigBtn.focus({ preventScroll: true }); fitTT(); });
    if (document.fullscreenElement === stage) document.exitFullscreen().catch(() => {}).then(back); // leaving fullscreen resets focus: restore it after
    else back();
  }
  bigBtn.addEventListener('click', () => (bigOpen ? closeBig() : openBig()));
  closeBtn.addEventListener('click', closeBig);
  document.addEventListener('fullscreenchange', () => { if (bigOpen && bigNative && document.fullscreenElement !== stage) closeBig(); fitTT(); });

  /* ---------------------------------------------------------------- keys, swipe, taps */
  const typing = (t) => t && (/^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName) || t.isContentEditable);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && bigOpen) { e.preventDefault(); closeBig(); return; }
    if (bigOpen && e.key === 'Tab') { // keep focus inside the overlay
      const f = focusables(); if (!f.length) return;
      const first = f[0]; const last = f[f.length - 1];
      if (e.shiftKey && (document.activeElement === first || !stage.contains(document.activeElement))) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && (document.activeElement === last || !stage.contains(document.activeElement))) { e.preventDefault(); first.focus(); }
      return;
    }
    if (typing(e.target) || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key === 'ArrowUp') { e.preventDefault(); changeChannel(1); }
    else if (e.key === 'ArrowDown') { e.preventDefault(); changeChannel(-1); }
    else if (INDEX_ON && /^[0-9]$/.test(e.key)) pressDigit(e.key);
  });

  let x0 = null; let y0 = 0;
  screen.addEventListener('pointerdown', (e) => { if (e.target.closest('button')) { x0 = null; return; } x0 = e.clientX; y0 = e.clientY; });
  screen.addEventListener('pointerup', (e) => {
    if (x0 === null) return;
    const dx = e.clientX - x0; const dy = e.clientY - y0; x0 = null;
    if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy) * 1.4) { changeChannel(dx < 0 ? 1 : -1); return; }
    if (S.needTap && Math.abs(dx) < 10) command('play');
  });
  screen.addEventListener('pointercancel', () => { x0 = null; });

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) return;
    if (S.mode === 'live' && S.isLive && S.cmd === 'play') { S.lastDrift = 0; mediaPlay(); }
  });

  /* ---------------------------------------------------------------- tick */
  let lastIdx = 0;
  function tick() {
    upkeep();
    render();
    const now = performance.now();
    if (now - lastIdx > 2000) { lastIdx = now; renderIndex(); }
    if (S.ttMode !== 'tv' && ttx.firstChild && !S.typed && !typedNo.active && !ttx.querySelector('.bump')) {
      const h = ttx.firstChild;
      if (h.classList && h.classList.contains('ln') && now - (tick.hdr || 0) > 1000) {
        tick.hdr = now; h.replaceWith(headerEl(S.page));
        if (S.page === 200 || S.page === 300) { if (now - (tick.page || 0) > 15000) { tick.page = now; renderTT(); } }
      }
    }
  }

  /* ---------------------------------------------------------------- start */
  // Safari (default settings) skips plain buttons when tabbing; an explicit tabindex puts every control in the tab order.
  const tabbable = () => { for (const el of root.querySelectorAll('button')) if (!el.hasAttribute('tabindex')) el.tabIndex = 0; };
  new MutationObserver(tabbable).observe(root, { childList: true, subtree: true });
  tabbable();
  syncTapeUi();
  const start = defaultChannel();
  // content.initialFilm is only ever sent by the private preview route: when present it wins over ?film=.
  // ...and a tape id starts that question's first answer; a film id starts that answer.
  const initial = content.initialFilm && typeof content.initialFilm === 'object' ? str(content.initialFilm.id) : str(content.initialFilm);
  const wantFilm = initial || q.get('film');
  function restoreSelection(want, channel) {
    const byTape = want ? tapeById.get(want) : null;
    const byFilm = want && !byTape ? tapeOfFilm.get(want) : null;
    S.ch = channel;
    if (byTape || byFilm) loadTape(byTape || byFilm.tape, { clip: byTape ? 0 : byFilm.i, push: false });
    else {
      tuneLive(channel, { historyMode: false });
      if (want) { S.notice = 'no such tape.'; S.noticeUntil = performance.now() + 4000; }
    }
    syncAll(); syncTapeUi(); render();
  }
  addEventListener('popstate', () => {
    const params = new URLSearchParams(location.search);
    restoreSelection(params.get('film'), defaultChannel(params));
  });
  restoreSelection(wantFilm, start);
  syncAll(); syncTapeUi(); render();
  setInterval(tick, 250);
  // release the cabinet's palette: white to cream, once, on this element only
  requestAnimationFrame(() => requestAnimationFrame(() => setEl.classList.remove('is-arriving')));
  // keep the stage honest if the layout changes under a tuned-in viewer
  root.dataset.ready = '1';
  root.__rtv = { S, tapes, channels, bnow, command, tuneLive, loadTape, eject, setMode, goPage, openBig, closeBig, seqSkip, seqBack }; // handle for the review harness
}
