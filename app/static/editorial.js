/* The World + Rei TV. Progressive enhancement only: every page reads and navigates without this file.
   1. Channel strip: bring the current channel into view.
   2. Watch page: the embed loads only after the play button is pressed (playback starts only on request).
   3. Gallery: native <dialog> viewer over plain image links; arrows, Escape and swipe.
   4. Copy link. */
(() => {
  'use strict';
  const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;

  /* 1 — channels */
  const strip = document.querySelector('[data-channels]');
  const current = strip && strip.querySelector('[aria-current=page]');
  if (strip && current && strip.scrollWidth > strip.clientWidth) {
    const x = current.offsetLeft - (strip.clientWidth - current.offsetWidth) / 2;
    strip.scrollTo({left: Math.max(0, x), behavior: reduced ? 'auto' : 'smooth'});
  }

  /* 2 — player */
  const player = document.querySelector('[data-player]');
  const play = player && player.querySelector('[data-play]');
  if (player && play && player.dataset.embed) {
    const status = document.querySelector('[data-player-status]');
    play.addEventListener('click', () => {
      if (player.querySelector('iframe')) return;
      play.disabled = true;
      const frame = document.createElement('iframe');
      frame.title = player.dataset.title || 'video';
      frame.allow = 'autoplay; accelerometer; encrypted-media; fullscreen; picture-in-picture; web-share';
      frame.referrerPolicy = 'strict-origin-when-cross-origin';
      const source = new URL(player.dataset.embed);
      source.searchParams.set('autoplay', '1');
      frame.src = source.href;
      frame.addEventListener('load', () => { if (status) status.textContent = 'video loaded'; });
      player.classList.add('is-live');
      player.appendChild(frame);
      play.hidden = true;
      frame.focus();
    });
  }

  /* 3 — gallery viewer */
  const box = document.querySelector('[data-lightbox]');
  const shots = Array.from(document.querySelectorAll('[data-shot]'));
  if (box && typeof box.showModal === 'function' && shots.length) {
    const img = box.querySelector('[data-lb-img]');
    const cap = box.querySelector('[data-lb-cap]');
    const count = box.querySelector('[data-lb-count]');
    const prev = box.querySelector('[data-lb-prev]');
    const next = box.querySelector('[data-lb-next]');
    let at = 0;
    const show = (i) => {
      at = (i + shots.length) % shots.length;
      const a = shots[at];
      img.src = a.getAttribute('href');
      img.alt = a.dataset.alt || '';
      cap.textContent = a.dataset.alt || '';
      count.textContent = `${at + 1} / ${shots.length}`;
    };
    const single = shots.length < 2;
    prev.hidden = next.hidden = single;
    const close = () => { if (box.open) box.close(); document.documentElement.classList.remove('ed-lb-open'); };
    shots.forEach((a, i) => a.addEventListener('click', (ev) => {
      if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.button) return;
      ev.preventDefault();
      show(i);
      box.showModal();
      document.documentElement.classList.add('ed-lb-open');
    }));
    box.addEventListener('close', () => document.documentElement.classList.remove('ed-lb-open'));
    box.querySelector('[data-lb-close]').addEventListener('click', close);
    prev.addEventListener('click', () => show(at - 1));
    next.addEventListener('click', () => show(at + 1));
    box.addEventListener('keydown', (ev) => {
      if (single) return;
      if (ev.key === 'ArrowLeft') { ev.preventDefault(); show(at - 1); }
      else if (ev.key === 'ArrowRight') { ev.preventDefault(); show(at + 1); }
    });
    // a click on the black field (not the picture or a control) closes
    box.addEventListener('click', (ev) => { if (ev.target === box || ev.target.tagName === 'FIGURE') close(); });
    let startX = null;
    box.addEventListener('touchstart', (ev) => { startX = ev.touches[0].clientX; }, {passive: true});
    box.addEventListener('touchend', (ev) => {
      if (startX === null || single) return;
      const dx = ev.changedTouches[0].clientX - startX;
      startX = null;
      if (Math.abs(dx) > 48) show(at + (dx < 0 ? 1 : -1));
    });
  }

  /* 4 — copy link */
  const copy = document.querySelector('[data-copy]');
  if (copy) {
    const say = document.querySelector('[data-copy-status]');
    const label = copy.textContent;
    copy.hidden = false;
    copy.addEventListener('click', async () => {
      const url = copy.dataset.copy;
      let ok = false;
      try { await navigator.clipboard.writeText(url); ok = true; } catch (e) {
        const t = document.createElement('textarea');
        t.value = url; t.setAttribute('readonly', ''); t.style.position = 'fixed'; t.style.opacity = '0';
        document.body.appendChild(t); t.select();
        try { ok = document.execCommand('copy'); } catch (e2) { ok = false; }
        t.remove();
      }
      copy.textContent = ok ? 'link copied' : 'copy failed';
      if (say) say.textContent = copy.textContent;
      setTimeout(() => { copy.textContent = label; }, 2200);
    });
  }
})();
