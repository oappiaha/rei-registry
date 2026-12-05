/* Garden ✦ pulls without a page reload. The card changes on tap (burst + shake on pull only), the
   real form is then POSTed to the same authenticated route the native form uses, and the Garden is
   read back (no-store) so the card, count, rail and CSRF token always end on what the registry saved.
   A refused or unconfirmed save puts the card back quietly and says so. Without JavaScript, or if
   this file fails, the forms post natively exactly as before. */
(() => {
  'use strict';
  const M = window.reiMotion;
  if (!M || !window.fetch || !window.DOMParser) return;
  const main = document.querySelector('main.mode-garden');
  if (!main) return;
  const status = document.getElementById('garden-status');
  const TIMEOUT = 10000;
  const signal = () => (AbortSignal.timeout ? AbortSignal.timeout(TIMEOUT) : undefined);

  const pullForms = () => [...document.querySelectorAll('.collection .rei-card form[action*="/pulls/"]')];
  const nameOf = (button) => (button.getAttribute('aria-label') || '').replace(/^(save|remove) /, '').replace(/ pull$/, '');

  function countParts(card) {
    const p = card.querySelector('.count');
    const box = M.counter(p);
    return {p, box, n: box ? M.countOf(box) : (parseInt(p && p.textContent, 10) || 0)};
  }

  // Paint one card in a state. quiet: no count roll (rollback/readback corrections).
  function paint(card, pulled, n, {quiet = false} = {}) {
    const form = card.querySelector('form[action*="/pulls/"]');
    const button = form && form.querySelector('button.pull');
    if (!button) return;
    const name = button.dataset.rei || (button.dataset.rei = nameOf(button));
    card.classList.toggle('pulled', pulled);
    button.classList.toggle('on', pulled);
    button.setAttribute('aria-pressed', String(pulled));
    button.setAttribute('aria-label', (pulled ? 'remove ' : 'save ') + name + ' pull');
    const sr = button.querySelector('.sr');
    if (sr) sr.textContent = pulled ? 'pulled · remove' : 'save pull';
    form.querySelector('[name="selected"]').value = pulled ? 'no' : 'yes';
    const {p, box} = countParts(card);
    if (!p) return;
    if (box) M.rollCount(box, n, {quiet});
    // "N pull(s)" and the "· your pull" marker, without touching the counter box.
    for (const node of [...p.childNodes]) if (node !== box) node.remove();
    p.append(document.createTextNode(' ' + (n === 1 ? 'pull' : 'pulls')));
    if (pulled) {
      const yours = document.createElement('span');
      yours.className = 'yours';
      yours.textContent = ' · your pull';
      p.append(yours);
    }
  }

  function say(card, text) {
    let line = card.querySelector('.card-status');
    if (!line) {
      line = document.createElement('p');
      line.className = 'card-status';
      line.setAttribute('role', 'status');
      card.append(line);
    }
    line.textContent = text;
  }
  const announce = (text) => { if (status) { status.textContent = ''; setTimeout(() => { status.textContent = text; }, 50); } };

  // Authoritative state of the Garden, read without navigating.
  async function readBack() {
    const response = await fetch(location.pathname, {credentials: 'same-origin', cache: 'no-store', redirect: 'manual', signal: signal()});
    if (!response.ok || response.type === 'opaqueredirect' || response.redirected) throw new Error('garden unavailable');
    const page = new DOMParser().parseFromString(await response.text(), 'text/html');
    if (!page.querySelector('main.mode-garden')) throw new Error('not the garden');
    return page;
  }
  function apply(page, card, action) {
    const saved = page.querySelector(`.rei-card form[action="${CSS.escape(action)}"]`);
    if (!saved) throw new Error('card gone');
    const savedCard = saved.closest('.rei-card');
    const pulled = saved.querySelector('[name="selected"]').value === 'no';
    const n = parseInt(savedCard.querySelector('.count').textContent, 10) || 0;
    paint(card, pulled, n, {quiet: true});
    // Fresh CSRF for every form on the page (the token is per session, signed per render).
    const csrf = saved.querySelector('[name="csrf"]').value;
    document.querySelectorAll('main form [name="csrf"]').forEach((input) => { input.value = csrf; });
    // The desktop rail ("your pulls") is server-rendered presentation; take it as served.
    const rail = document.querySelector('.garden-rail');
    const savedRail = page.querySelector('.garden-rail');
    if (rail && savedRail) rail.replaceChildren(...[...savedRail.childNodes].map((n) => document.importNode(n, true)));
    return pulled;
  }

  // An unconfirmed save is never shown as saved: the message stays until a later read of the
  // registry succeeds, which then quietly sets the card to the saved truth.
  function reconcileLater(card, action, delay = 2500) {
    setTimeout(async () => {
      const form = card.querySelector('form[action*="/pulls/"]');
      if (!form || form.dataset.inflight) return;
      try {
        apply(await readBack(), card, action);
        say(card, '');
      } catch (e) { /* the explicit message and the refresh route remain */ }
    }, delay);
  }

  async function submit(form, card) {
    const button = form.querySelector('button.pull');
    const action = form.getAttribute('action');
    const body = new URLSearchParams(new FormData(form));
    const want = body.get('selected') === 'yes';
    const before = {pulled: card.classList.contains('pulled'), n: countParts(card).n};
    const name = button.dataset.rei || (button.dataset.rei = nameOf(button));
    form.dataset.inflight = '1';
    button.setAttribute('aria-busy', 'true');
    say(card, '');

    // Optimistic: the card changes now. Motion only on pull, never on un-pull.
    paint(card, want, Math.max(0, before.n + (want ? 1 : -1)), {quiet: !want});
    if (want) {
      M.pop(button.querySelector('span[aria-hidden]'));
      M.burst(button);
      M.shake(card.querySelector('.rei-link img'));
      M.shake(button, 0.6);
      if (!M.reduced() && navigator.vibrate) { try { navigator.vibrate(10); } catch (e) { /* ignore */ } }
    }

    let response = null;
    let failure = '';
    try {
      response = await fetch(action, {method: 'POST', body, credentials: 'same-origin', redirect: 'manual', signal: signal()});
    } catch (e) {
      failure = 'unconfirmed';
    }
    if (response && !(response.type === 'opaqueredirect' || response.ok)) {
      if (response.status >= 400 && response.status < 500) {
        let detail = '';
        try { detail = (await response.clone().json()).detail || ''; } catch (e) { detail = ''; }
        if (response.status === 429) detail = 'A few too many changes. Come back in an hour.';
        failure = (detail ? detail.toLowerCase().replace(/\.?$/, '. ') : '') + 'your pull was not saved.'
          + (response.status === 403 ? ' refresh the page and try again.' : '');
      } else {
        failure = 'unconfirmed';
      }
    }

    try {
      if (failure && failure !== 'unconfirmed') {
        // Refused: put the card back quietly, then still re-read the truth if we can.
        paint(card, before.pulled, before.n, {quiet: true});
        say(card, failure);
        announce('not saved · ' + name);
        try { apply(await readBack(), card, action); } catch (e) { /* keep the rollback */ }
        return;
      }
      let page;
      try {
        page = await readBack();
      } catch (e) {
        if (failure) {
          paint(card, before.pulled, before.n, {quiet: true});
          say(card, "couldn't confirm the save. refresh to check your pulls.");
          announce('not confirmed · ' + name);
        } else {
          say(card, "couldn't confirm the save. refresh to check your pulls.");
        }
        reconcileLater(card, action);
        return;
      }
      const pulled = apply(page, card, action);
      if (pulled !== want) {
        say(card, 'your pull was not saved.');
        announce('not saved · ' + name);
      } else {
        announce((pulled ? 'saved · ' : 'removed · ') + name);
      }
    } finally {
      delete form.dataset.inflight;
      button.removeAttribute('aria-busy');
    }
  }

  // Back/forward cache: the Garden comes back exactly as it was left, possibly before a pull made on
  // a rei page. Re-read the registry and correct every card quietly (no intro, no animation).
  addEventListener('pageshow', async (event) => {
    if (!event.persisted) return;
    try {
      const page = await readBack();
      for (const form of pullForms()) {
        if (form.dataset.inflight) continue;
        try { apply(page, form.closest('.rei-card'), form.getAttribute('action')); } catch (e) { /* card left the room */ }
      }
      document.documentElement.dataset.bfcacheRefreshed = '1';
    } catch (e) { /* keep what is on screen */ }
  });

  for (const form of pullForms()) {
    const card = form.closest('.rei-card');
    countParts(card);
    form.dataset.optimistic = '1';
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      event.stopPropagation();
      if (form.dataset.inflight) return;
      submit(form, card).catch(() => {
        delete form.dataset.inflight;
        say(card, "couldn't confirm the save. refresh to check your pulls.");
      });
    });
  }
})();
