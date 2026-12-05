/* Keep the complete note accessible; reveal a decorative copy without reflow. */
(() => {
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  document.querySelectorAll('.designer-notes').forEach(note => {
    if (note.dataset.typeReady) return;
    note.dataset.typeReady = 'true';
    const letters = [];
    for (const source of [...note.querySelectorAll(':scope > p')]) {
      const visual = source.cloneNode(true);
      visual.setAttribute('aria-hidden', 'true');
      const walker = document.createTreeWalker(visual, NodeFilter.SHOW_TEXT);
      const nodes = [];
      while (walker.nextNode()) nodes.push(walker.currentNode);
      for (const node of nodes) {
        const fragment = document.createDocumentFragment();
        const chars = typeof Intl.Segmenter === 'function'
          ? [...new Intl.Segmenter(undefined, {granularity: 'grapheme'}).segment(node.data)].map(x => x.segment)
          : Array.from(node.data);
        for (const char of chars) {
          const span = document.createElement('span');
          span.textContent = char;
          fragment.append(span);
          letters.push(span);
        }
        node.replaceWith(fragment);
      }
      source.classList.add('note-accessible');
      source.after(visual);
    }
    let frame = 0;
    function stop() { cancelAnimationFrame(frame); frame = 0; }
    function showAll() { letters.forEach(letter => { letter.style.visibility = 'visible'; }); }
    function reveal() {
      stop();
      if (!note.open) return;
      if (reduced.matches) { showAll(); return; }
      letters.forEach(letter => { letter.style.visibility = 'hidden'; });
      const start = performance.now();
      const interval = Math.min(28, 6000 / Math.max(letters.length, 1));
      let shown = 0;
      function tick(now) {
        if (!note.open) return;
        const count = Math.min(letters.length, Math.floor((now - start) / interval) + 1);
        while (shown < count) letters[shown++].style.visibility = 'visible';
        if (shown < letters.length) frame = requestAnimationFrame(tick);
      }
      frame = requestAnimationFrame(tick);
    }
    note.addEventListener('toggle', reveal);
    reduced.addEventListener('change', () => { stop(); if (reduced.matches) showAll(); });
    if (note.open) reveal();
  });
})();
