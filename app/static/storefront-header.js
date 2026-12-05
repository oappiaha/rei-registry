/* Phone menu for the shared World/TV/Journal/You header (_storefront_header.html, storefront-header.css).
   Loaded in <head> without defer: it marks <html> before the first paint, so phones get the shop's compact
   row at once, and it listens on document, so the menu works as soon as the header is parsed. Without this
   file (or <dialog>) the four ovals stay visible instead. The menu is a native modal <dialog>: the page
   behind it is inert and in no tab order while it is open. Every way of leaving the page (a menu link,
   pageswap, pagehide/back-forward cache, a desktop-width resize) leaves it closed with no scroll lock, so
   a view-transition snapshot or a restored page never shows it. Motion state is left to motion.js. */
(() => {
  'use strict';
  if (!window.HTMLDialogElement || typeof HTMLDialogElement.prototype.showModal !== 'function') return;
  const doc = document.documentElement;
  doc.classList.add('store-menu-js');
  const phone = matchMedia('(max-width: 767px)');
  const menu = () => document.getElementById('store-menu');
  const toggle = () => document.querySelector('.store-head .store-menu-toggle');
  const shown = (el) => !!el && el.getClientRects().length > 0;
  let leaving = false; // closed for a navigation: leave focus where it is
  let veilDown = false; // a tap that starts and ends on the veil (outside the panel) closes

  // State that must never outlive the open dialog. Safe to call any number of times.
  function settle() {
    doc.classList.remove('store-menu-open');
    const t = toggle();
    if (t) t.setAttribute('aria-expanded', 'false');
  }
  function returnFocus() {
    const t = toggle();
    const target = shown(t) ? t : document.querySelector('.store-head .store-brand');
    if (target) target.focus({preventScroll: true});
  }
  function open() {
    const dlg = menu();
    if (!dlg || dlg.open || !phone.matches) return;
    leaving = false;
    dlg.showModal();
    doc.classList.add('store-menu-open');
    const t = toggle();
    if (t) t.setAttribute('aria-expanded', 'true');
    const close = dlg.querySelector('.store-menu-close');
    if (close) close.focus();
  }
  function shut({restore = true} = {}) {
    const dlg = menu();
    if (dlg && dlg.open) dlg.close();
    settle();
    if (restore) returnFocus();
  }
  const leave = () => { leaving = true; shut({restore: false}); };

  document.addEventListener('pointerdown', (event) => { veilDown = event.target === menu(); }, true);
  document.addEventListener('click', (event) => {
    const t = event.target;
    if (!(t instanceof Element)) return;
    if (t.closest('.store-menu-toggle')) { open(); return; }
    const dlg = t.closest('#store-menu');
    if (!dlg || !dlg.open) return;
    if (t === dlg) { if (veilDown || event.detail === 0) shut(); veilDown = false; return; }
    if (t.closest('.store-menu-close')) { shut(); return; }
    const link = t.closest('a[href]');
    if (!link || event.defaultPrevented) return;
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const url = new URL(link.href, location.href);
    if (url.origin === location.origin && url.pathname === location.pathname && url.search === location.search && !url.hash) {
      event.preventDefault(); // already here: just close the menu
      shut();
      return;
    }
    leave(); // the browser navigates; the old page's snapshot shows it closed
  });
  // Capture on window: while the menu is open the page's own shortcuts (TV channel keys, viewer keys)
  // must not act behind it. Default actions (Enter on a link, Space on a button) still happen.
  addEventListener('keydown', (event) => {
    const dlg = menu();
    if (!dlg || !dlg.open) return;
    event.stopPropagation();
    if (event.key === 'Escape') { event.preventDefault(); shut(); return; }
    if (event.key !== 'Tab') return;
    // Move focus ourselves on every Tab: Safari's default skips links, and the ring must stay in here.
    const items = [...dlg.querySelectorAll('button, a[href]')].filter(shown);
    if (!items.length) return;
    event.preventDefault();
    const at = items.indexOf(document.activeElement);
    const next = event.shiftKey ? (at <= 0 ? items.length - 1 : at - 1) : (at < 0 || at === items.length - 1 ? 0 : at + 1);
    items[next].focus();
  }, true);
  // A close we did not start (the browser's own close request): same cleanup.
  document.addEventListener('close', (event) => {
    if (event.target !== menu()) return;
    settle();
    if (!leaving) returnFocus();
  }, true);
  const onPhoneChange = (event) => { if (!event.matches) { const dlg = menu(); if (dlg && dlg.open) shut(); } };
  if (phone.addEventListener) phone.addEventListener('change', onPhoneChange); else phone.addListener(onPhoneChange);
  addEventListener('pageswap', leave);
  addEventListener('pagehide', leave);
  addEventListener('pageshow', (event) => {
    leaving = false;
    if (!event.persisted) return;
    const dlg = menu();
    if (dlg && dlg.open) dlg.close();
    settle();
  });
})();
