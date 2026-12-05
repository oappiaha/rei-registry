/* Entry + Garden progressive enhancement. Every form still posts natively without this file.
   - a submitted form shows that it is working and ignores a second submit;
   - the check page repeats the address this browser just typed (never sent by the server);
   - after a star or i'm in, the Garden returns to the same card, focuses it again and announces
     the state the server actually rendered;
   - an optional three-step Garden guide opens once per browser (dismissal kept in localStorage,
     no personal data), only after the Garden intro, and can be replayed from "how it works".
   ✦ pull forms are handled without a reload by garden-pulls.js; they still post natively without it. */
(() => {
  'use strict';
  const EMAIL = 'rei-entry-email';
  const RETURN = 'rei-garden-return';
  const store = {
    get: (k) => { try { return sessionStorage.getItem(k); } catch (e) { return null; } },
    set: (k, v) => { try { sessionStorage.setItem(k, v); } catch (e) { /* storage off: nothing to remember */ } },
    drop: (k) => { try { sessionStorage.removeItem(k); } catch (e) { /* ignore */ } },
  };
  const shell = document.querySelector('main');
  const garden = shell && shell.classList.contains('mode-garden');

  function busy(form, submitter) {
    form.dataset.sent = '1';
    const button = submitter || form.querySelector('button[type=submit]');
    if (!button) return;
    button.classList.add('is-busy');
    button.setAttribute('aria-disabled', 'true');
    if (button.dataset.busy) {
      button.dataset.idle = button.textContent;
      button.textContent = button.dataset.busy;
    }
  }

  function reset() {
    for (const form of document.querySelectorAll('form[data-sent]')) delete form.dataset.sent;
    for (const button of document.querySelectorAll('.is-busy')) {
      button.classList.remove('is-busy');
      button.removeAttribute('aria-disabled');
      if (button.dataset.idle) button.textContent = button.dataset.idle;
    }
  }

  document.addEventListener('submit', (event) => {
    const form = event.target;
    if (form.dataset.sent) { event.preventDefault(); return; }
    const email = form.matches('[data-entry-form]') && form.querySelector('input[type=email]');
    if (email && email.value) store.set(EMAIL, email.value.trim());
    if (garden) {
      const card = form.closest('.rei-card');
      const cards = [...document.querySelectorAll('.rei-card')];
      store.set(RETURN, JSON.stringify({
        path: location.pathname, card: card ? cards.indexOf(card) : -1, y: window.scrollY, at: Date.now(),
      }));
    }
    busy(form, event.submitter);
  });

  // Back/forward cache restores the page as it was left: make its buttons usable again.
  window.addEventListener('pageshow', (event) => { if (event.persisted) reset(); });

  const sent = document.getElementById('sent-to');
  const typed = store.get(EMAIL);
  store.drop(EMAIL);
  if (sent && typed) {
    sent.querySelector('.sent-email').textContent = typed;
    sent.hidden = false;
  }

  let returning = false;
  if (garden) {
    let back = null;
    try { back = JSON.parse(store.get(RETURN) || 'null'); } catch (e) { back = null; }
    store.drop(RETURN);
    if (back && back.path === location.pathname && Date.now() - back.at < 60000) {
      returning = true;
      const card = back.card >= 0 ? document.querySelectorAll('.rei-card')[back.card] : null;
      const target = (card && card.querySelector('.pull')) || document.querySelector('.garden-rail .evt')
        || document.getElementById('garden-title');
      window.scrollTo(0, back.y);
      if (target) {
        if (target.matches('.evt')) target.setAttribute('tabindex', '-1');
        target.focus({preventScroll: true});
      }
      const status = document.getElementById('garden-status');
      if (status) {
        const name = card && card.querySelector('h2');
        const pull = card && card.querySelector('.pull');
        const rail = document.querySelector('.garden-rail .e1');
        let text = '';
        if (pull && pull.getAttribute('aria-pressed') === 'true') text = 'saved · ' + name.textContent;
        else if (pull && pull.getAttribute('aria-pressed') === 'false') text = 'not saved · ' + name.textContent;
        else if (rail) text = rail.textContent;
        else if (document.querySelector('.garden-intro[data-member]')) text = 'joined this night';
        // A short delay lets screen readers finish announcing the new page first.
        setTimeout(() => { status.textContent = text; }, 400);
      }
    }
  }

  // Garden guide: a native modal dialog (focus containment, Escape and inert page come from the
  // browser). Skip, Done and Escape all remember the dismissal; nothing opens it again on its own.
  const guide = garden && document.getElementById('garden-guide');
  if (guide && typeof guide.showModal === 'function') {
    const KEY = 'rei-guide:' + guide.dataset.guide;
    const steps = [...guide.querySelectorAll('[data-guide-step]')];
    const dots = [...guide.querySelectorAll('.guide-dots span')];
    const next = guide.querySelector('[data-guide-next]');
    const done = guide.querySelector('[data-guide-done]');
    const replay = document.querySelector('[data-guide-open]');
    const panel = guide.querySelector('.guide-panel');
    const spotlight = guide.querySelector('.guide-spotlight');
    const pointer = guide.querySelector('.guide-pointer');
    let frame = 0;
    let at = 0;
    const target = () => document.querySelector(steps[at].dataset.guideTarget);
    // The real controls remain visible but inert during the native modal tour.
    // Never clone or activate a pull form to demonstrate it.
    const position = () => {
      frame = 0;
      if (!guide.open) return;
      const anchor = target();
      if (!anchor) { guide.close('unavailable'); return; }
      let r = anchor.getBoundingClientRect();
      const width = document.documentElement.clientWidth;
      const height = window.innerHeight;
      const nav = anchor.closest('.registry-nav');
      const fixed = nav && getComputedStyle(nav).position === 'fixed';
      if (!fixed && (r.top < 0 || r.bottom > height)) {
        anchor.scrollIntoView({block: 'center', inline: 'nearest', behavior: 'instant'});
        r = anchor.getBoundingClientRect();
      }
      const gap = 16;
      const margin = 12;
      // A fixed tab cannot be moved by document scrolling. Constrain the panel
      // above it on short screens; its contents can scroll, never the target.
      let maxHeight = fixed ? Math.max(80, r.top - gap - margin) : height - 2 * margin;
      const w = panel.offsetWidth;
      const h = Math.min(panel.scrollHeight + 2, maxHeight);
      const clamp = (n, low, high) => Math.max(low, Math.min(n, high));
      let x = clamp(r.left + r.width / 2 - w / 2, margin, width - w - margin);
      let y;
      let side = 'below';
      if (fixed) { y = Math.max(margin, r.top - h - gap); side = 'above'; }
      else if (height - r.bottom >= h + gap + margin) y = r.bottom + gap;
      else if (r.top >= h + gap + margin) { y = r.top - h - gap; side = 'above'; }
      else if (width - r.right >= w + gap + margin) {
        side = 'right';
        x = r.right + gap;
        y = clamp(r.top, margin, height - h - margin);
      } else if (r.left >= w + gap + margin) {
        side = 'left';
        x = r.left - w - gap;
        y = clamp(r.top, margin, height - h - margin);
      } else {
        // One synchronous adjustment, never a self-rescheduling scroll loop.
        window.scrollBy({top: r.top - margin, behavior: 'instant'});
        r = anchor.getBoundingClientRect();
        y = r.bottom + gap;
        maxHeight = Math.max(80, height - y - margin);
      }
      panel.style.maxHeight = maxHeight + 'px';
      const vertical = side === 'below' || side === 'above';
      pointer.style.left = (vertical ? clamp(r.left + r.width / 2, x + 12, x + w - 12) - 5
        : (side === 'right' ? x - 5 : x + w - 5)) + 'px';
      pointer.style.top = (vertical ? (side === 'below' ? y - 5 : y + h - 5)
        : clamp(r.top + r.height / 2, y + 12, y + h - 12) - 5) + 'px';
      guide.dataset.side = side;
      panel.style.left = x + 'px';
      panel.style.top = y + 'px';
      spotlight.style.left = (r.left - 5) + 'px';
      spotlight.style.top = (r.top - 5) + 'px';
      spotlight.style.width = (r.width + 10) + 'px';
      spotlight.style.height = (r.height + 10) + 'px';
    };
    const schedule = () => { if (guide.open && !frame) frame = requestAnimationFrame(position); };
    window.addEventListener('resize', schedule);
    window.addEventListener('scroll', (event) => {
      if (!(event.target instanceof Node) || !panel.contains(event.target)) schedule();
    }, true);
    if (window.visualViewport) window.visualViewport.addEventListener('resize', schedule);
    const observer = new ResizeObserver(schedule);
    observer.observe(panel);
    steps.forEach(step => {
      const anchor = document.querySelector(step.dataset.guideTarget);
      if (anchor) observer.observe(anchor);
    });
    let opener = null;
    const remember = () => { try { localStorage.setItem(KEY, 'dismissed'); } catch (e) { /* private mode */ } };
    const show = (index) => {
      at = index;
      steps.forEach((step, i) => { step.hidden = i !== index; });
      dots.forEach((dot, i) => dot.classList.toggle('on', i === index));
      const last = index === steps.length - 1;
      next.hidden = last;
      done.hidden = !last;
      guide.querySelector('.guide-progress').textContent = `Step ${index + 1} of ${steps.length}`;
      const anchor = target();
      if (anchor) anchor.scrollIntoView({block: 'center', inline: 'nearest', behavior: 'instant'});
      position();
      (last ? done : next).focus({preventScroll: true});
    };
    const open = (from) => {
      opener = from || null;
      if (guide.open) return;
      guide.showModal();
      show(0);
    };
    guide.addEventListener('close', () => {
      remember();
      const back = opener || document.getElementById('garden-title');
      if (back) back.focus({preventScroll: true});
    });
    next.addEventListener('click', () => show(Math.min(at + 1, steps.length - 1)));
    // Remember synchronously as well, so a navigation right after dismissing cannot lose it.
    done.addEventListener('click', () => { remember(); guide.close('done'); });
    guide.querySelector('[data-guide-skip]').addEventListener('click', () => { remember(); guide.close('skip'); });
    guide.addEventListener('cancel', remember);
    guide.addEventListener('keydown', (event) => {
      if (event.key !== 'Tab') return;
      const controls = [...guide.querySelectorAll('button:not([hidden])')];
      const index = controls.indexOf(document.activeElement);
      event.preventDefault();
      controls[(index + (event.shiftKey ? -1 : 1) + controls.length) % controls.length]
        .focus({preventScroll: true});
    });
    if (replay) {
      replay.hidden = false;
      replay.addEventListener('click', () => open(replay));
    }
    let seen = true;
    try { seen = localStorage.getItem(KEY) !== null; } catch (e) { seen = true; /* no storage: never nag */ }
    // Never stack the guide on the Garden intro: it opens only once the intro has finished.
    const introDone = (window.reiMotion && window.reiMotion.introDone) || Promise.resolve(false);
    if (!seen && !returning) introDone.then(() => { if (!guide.open) open(null); });
  }
})();
