/* Owner sharing, saved pulls and the "also in the room" strip. No visible raw URL or placeholder features.
   The pull is optimistic: the button, count and photo answer on tap, the real form is POSTed, and the
   record is read back (no-store) so the page always ends on what the registry saved. */
'use strict';
document.querySelectorAll('[data-share-url]').forEach(button => {
  const status = document.querySelector('[data-share-status]');
  const url = button.dataset.shareUrl;
  button.hidden = false;
  button.addEventListener('click', async () => {
    button.disabled = true;
    status.textContent = '';
    try {
      if (navigator.share) {
        try {
          await navigator.share({url});
          return;
        } catch (error) {
          if (error.name === 'AbortError') return;
          // If the native share sheet is unavailable, try copying the same link.
        }
      }
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(url);
        status.textContent = 'Link copied.';
      } else {
        status.textContent = 'Use your browser’s Share menu to share this page.';
      }
    } catch (_) {
      status.textContent = 'Couldn’t copy. Use your browser’s Share menu.';
    } finally {
      button.disabled = false;
    }
  });
});

const motion = window.reiMotion || null;

document.querySelectorAll('form[data-pull]').forEach(form => {
  const status = form.querySelector('[data-pull-status]');
  const refresh = form.querySelector('[data-pull-refresh]');
  const button = form.querySelector('button');
  const countEl = document.querySelector('[data-record-pulls]');
  const box = motion && countEl ? motion.counter(countEl) : null;
  const say = (text, offerRefresh) => {
    status.textContent = text;
    if (refresh) refresh.hidden = !offerRefresh;
  };
  const shownCount = () => (box ? motion.countOf(box) : countEl ? parseInt(countEl.textContent, 10) || 0 : 0);
  const setCount = (n, quiet) => {
    if (!countEl) return;
    if (box) motion.rollCount(box, n, {quiet});
    else countEl.textContent = String(n);
  };
  // Pulled: black button, "pulled · remove". Not pulled: white button, "pull". Instant, no transition.
  const paint = (pulled) => {
    form.querySelector('[name="selected"]').value = pulled ? 'no' : 'yes';
    button.classList.toggle('secondary', !pulled);
    button.setAttribute('aria-pressed', String(pulled));
    const label = button.lastChild;
    if (label && label.nodeType === 3) label.data = pulled ? 'pulled · remove' : 'pull';
    const note = document.querySelector('[data-pulled-note]');
    if (note) note.style.visibility = pulled ? 'visible' : 'hidden';
  };
  const celebrate = () => {
    if (!motion) return;
    const star = button.querySelector('.pull-star');
    const wrap = document.querySelector('.rei-hero-wrap');
    const hero = wrap && wrap.querySelector('img');
    motion.pop(star, 1.6);
    motion.burst(star, {n: 10, dist: 26, color: '#fff'});
    if (wrap) motion.burst(wrap, {n: 12, dist: Math.min(140, wrap.clientWidth * 0.42), size: 5});
    motion.shake(hero, 1.2);
    if (!motion.reduced() && navigator.vibrate) { try { navigator.vibrate(10); } catch (_) { /* ignore */ } }
  };
  // Read the authoritative record without navigating or replacing the photo/layout.
  const readBack = async () => {
    const record = await fetch(window.location.href, {
      credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(15000),
    });
    if (!record.ok || record.redirected) throw new Error('Record unavailable');
    const page = new DOMParser().parseFromString(await record.text(), 'text/html');
    const saved = page.querySelector('form[data-pull]');
    const selected = saved && saved.querySelector('[name="selected"]');
    const csrf = saved && saved.querySelector('[name="csrf"]');
    if (!selected || !csrf || saved.getAttribute('action') !== form.getAttribute('action')) {
      throw new Error('Session or membership changed');
    }
    form.querySelector('[name="csrf"]').value = csrf.value;
    const savedCount = page.querySelector('[data-record-pulls]');
    return {pulled: selected.value === 'no', count: savedCount ? parseInt(savedCount.textContent, 10) || 0 : null};
  };
  const settle = (truth) => {
    paint(truth.pulled);
    if (truth.count !== null) setCount(truth.count, true);
  };

  // Unconfirmed: keep saying so until a later read succeeds, then show the saved truth quietly.
  const reconcileLater = () => setTimeout(async () => {
    if (form.dataset.inflight) return;
    try { settle(await readBack()); say('', false); } catch (_) { /* message and refresh link remain */ }
  }, 2500);
  // Back/forward cache: re-read the record so the button and count are never stale.
  window.addEventListener('pageshow', async event => {
    if (!event.persisted || form.dataset.inflight) return;
    try { settle(await readBack()); document.documentElement.dataset.bfcacheRefreshed = '1'; } catch (_) { /* keep */ }
  });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (form.dataset.inflight) return;
    form.dataset.inflight = '1';
    button.setAttribute('aria-busy', 'true');
    const body = new URLSearchParams(new FormData(form));
    const want = body.get('selected') === 'yes';
    const before = {pulled: !want, count: shownCount()};
    say('', false);
    // Optimistic: answer the tap now. Burst and shake only on pull; un-pull just changes state.
    paint(want);
    setCount(Math.max(0, before.count + (want ? 1 : -1)), false);
    if (want) celebrate();
    const rollback = () => { paint(before.pulled); setCount(before.count, true); };
    let response = null;
    try {
      response = await fetch(form.action, {
        method: 'POST', body, credentials: 'same-origin', redirect: 'manual', signal: AbortSignal.timeout(15000),
      });
    } catch (_) {
      response = null;
    }
    try {
      if (response && (response.type === 'opaqueredirect' || response.ok)) {
        try {
          const truth = await readBack();
          settle(truth);
          say(truth.pulled === want ? (truth.pulled ? 'saved' : 'removed') : 'your pull was not saved.', false);
        } catch (_) {
          say("couldn't confirm the save. refresh to check your pulls.", true);
          reconcileLater();
        }
        return;
      }
      if (response && response.status >= 400 && response.status < 500) {
        rollback();
        let detail = '';
        try { detail = (await response.json()).detail || ''; } catch (_) { /* html error page */ }
        if (response.status === 429) detail = 'A few too many changes. Come back in an hour.';
        const retry = response.status === 403 ? ' refresh the page and try again.' : '';
        say((detail ? detail.toLowerCase().replace(/\.?$/, '. ') : '') + 'your pull was not saved.' + retry, response.status === 403);
        return;
      }
      // No answer, or the registry failed: the request may still have landed. Ask the record.
      try {
        const truth = await readBack();
        settle(truth);
        say(truth.pulled === want ? (truth.pulled ? 'saved' : 'removed') : 'your pull was not saved.', truth.pulled !== want);
      } catch (_) {
        rollback();
        say("couldn't confirm the save. refresh to check your pulls.", true);
      }
    } finally {
      delete form.dataset.inflight;
      button.removeAttribute('aria-busy');
    }
  });
});

// "also in the room": the hero fades out, the page changes to the chosen rei (its true pull state
// and count come from the registry), and its hero fades in. Reduced motion: navigate at once.
document.querySelectorAll('.also-list a').forEach(link => {
  link.addEventListener('click', event => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if (link.getAttribute('aria-current') === 'page') { event.preventDefault(); window.scrollTo({top: 0, behavior: motion && !motion.reduced() ? 'smooth' : 'auto'}); return; }
    if (!motion || motion.reduced()) return;
    event.preventDefault();
    const href = link.href;
    motion.declare(new URL(href).pathname, link);
    window.scrollTo({top: 0, behavior: 'smooth'});
    const area = document.querySelector('.record');
    const fade = area ? area.animate([{opacity: 1}, {opacity: 0}], {duration: 200, easing: 'linear', fill: 'forwards'}) : null;
    let gone = false;
    const go = () => { if (!gone) { gone = true; window.location.assign(href); } };
    if (fade) fade.onfinish = go;
    setTimeout(go, 260);
    // Never leave the record hidden: if this page is still here (or comes back), show it again.
    const restore = () => { if (fade) fade.cancel(); };
    setTimeout(restore, 4000);
    window.addEventListener('pageshow', e => { if (e.persisted) restore(); }, {once: true});
  });
});
