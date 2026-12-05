/* Self-hosted public city suggestions. No third-party requests or location access. */
(() => {
  'use strict';
  const input = document.querySelector('[data-city-input]');
  if (!input) return;
  const list = document.getElementById(input.getAttribute('list'));
  const defaults = [...list.children].map(option => option.value);
  let timer, request, revision = 0;
  input.addEventListener('input', () => {
    clearTimeout(timer);
    request?.abort();
    const seq = ++revision, query = input.value.trim();
    // Don't leave another query's choices visible while waiting.
    list.replaceChildren();
    if (query.length < 2) {
      for (const value of defaults) list.append(Object.assign(document.createElement('option'), {value}));
      return;
    }
    timer = setTimeout(async () => {
      const controller = new AbortController(); request = controller;
      const timeout = setTimeout(() => controller.abort(), 4000);
      try {
        const response = await fetch('/cities?q=' + encodeURIComponent(query), {signal: controller.signal, credentials: 'omit'});
        if (!response.ok) return;
        const data = await response.json();
        if (seq !== revision || input.value.trim() !== query) return;
        list.replaceChildren();
        for (const city of data.cities || []) {
          list.append(Object.assign(document.createElement('option'), {value: city.label}));
        }
      } catch (_) { /* Free text and saving remain available offline or on failure. */ }
      finally { clearTimeout(timeout); }
    }, 200);
  });
  addEventListener('pagehide', () => {clearTimeout(timer); request?.abort();});
})();
