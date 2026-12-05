/* Private content admin: progressive enhancement.
   Forms save with a plain multipart POST (works with JS off). Nothing here saves or publishes by itself.
   The only network work done outside the form POST is the original-video upload (chunked, resumable) and its status polling. */
(function () {
  'use strict';
  var $ = function (id) { return document.getElementById(id); };
  var MB = 1024 * 1024, MAX_EACH = 8 * MB, MAX_TOTAL = 19 * MB, MAX_VIDEO = 1024 * MB;
  var TYPES = { 'image/jpeg': 1, 'image/png': 1, 'image/webp': 1 };
  var EXT = /\.(jpe?g|png|webp)$/i;

  function size(n) { return n >= MB ? (n / MB).toFixed(1) + ' MB' : Math.max(1, Math.round(n / 1024)) + ' KB'; }
  function okType(f) { return TYPES[f.type] === 1 || (!f.type && EXT.test(f.name)); }

  /* ---------------- list page ---------------- */
  var filters = $('filters');
  if (filters) {
    filters.hidden = false;
    var q = $('filter-q'), kind = $('filter-kind'), status = $('filter-status');
    var apply = function () {
      var term = q.value.trim().toLowerCase(), k = kind.value, shown = 0, total = 0;
      document.querySelectorAll('.ea-group').forEach(function (g) {
        var rows = g.querySelectorAll('.ea-row'), vis = 0;
        rows.forEach(function (r) {
          total++;
          var show = (!k || r.dataset.kind === k) && (!term || r.dataset.search.indexOf(term) !== -1);
          r.hidden = !show;
          if (show) vis++;
        });
        shown += vis;
        var none = g.querySelector('.ea-none');
        if (none) none.hidden = !(rows.length && !vis);
      });
      var all = $('none-all');
      if (all) all.hidden = shown !== 0 || !total;
      status.textContent = (term || k) ? shown + ' of ' + total + ' shown' : '';
    };
    q.addEventListener('input', apply);
    kind.addEventListener('change', apply);
  }

  document.querySelectorAll('.ea-swatch[data-color]').forEach(function (el) { el.style.setProperty('--sw', el.dataset.color); });

  /* ---------------- channel editor ---------------- */
  var cform = $('channel-form');
  if (cform) {
    var cdirty = false, csubmitting = false, HEX = /^#[0-9a-fA-F]{6}$/;
    var ctext = $('f-color'), cpick = $('f-color-pick'), cmsg = $('actions-msg');
    cpick.hidden = false; /* the picker needs JavaScript; the text box always works */
    ctext.addEventListener('input', function () { var v = ctext.value.trim(); if (HEX.test(v)) cpick.value = v.toLowerCase(); });
    cpick.addEventListener('input', function () { ctext.value = cpick.value; cdirty = true; mark(); });
    var mark = function () { cmsg.textContent = 'You have unsaved changes.'; cmsg.classList.add('is-dirty'); };
    cform.addEventListener('input', function () { cdirty = true; mark(); });
    window.addEventListener('beforeunload', function (e) { if (cdirty && !csubmitting) { e.preventDefault(); e.returnValue = ''; } });
    cform.addEventListener('submit', function (e) {
      if (csubmitting) { e.preventDefault(); return; }
      csubmitting = true;
      $('progress').hidden = false;
      document.body.classList.add('ea-busy');
      cform.setAttribute('aria-busy', 'true');
    });
    window.addEventListener('pageshow', function (e) {
      if (e.persisted) { csubmitting = false; document.body.classList.remove('ea-busy'); cform.removeAttribute('aria-busy'); $('progress').hidden = true; }
    });
    var cerr = $('form-error'); if (cerr) cerr.focus();
    return;
  }

  /* ---------------- editor ---------------- */
  var form = $('editor');
  if (!form) return;
  var saved = form.dataset.saved === 'yes';
  var dirty = false, submitting = false, confirmedBtn = null, confirmedSend = false;
  var uploadApi = { sending: function () { return false; }, blocked: function () { return ''; } };
  /* Question-tape mode (several answer videos). Stubs until initTape() runs; film mode never touches it. */
  var tapeOn = form.dataset.tape === 'yes';
  var tapeApi = { sending: function () { return false; }, busy: function () { return false; }, blocked: function () { return ''; }, holdSave: function () { return ''; }, chip: function () { return null; }, ready: function () { return false; }, onSubmit: function () {} };
  var csrfValue = form.elements.csrf ? form.elements.csrf.value : '';
  var UPLOADS = '/admin/content/uploads';
  function mb(n) { return n >= 1024 * MB ? (n / (1024 * MB)).toFixed(2) + ' GB' : size(n); }
  function clock(sec) { if (!(sec > 0)) return ''; sec = Math.round(sec); return Math.floor(sec / 60) + ':' + ('0' + (sec % 60)).slice(-2); }
  function api(method, path, body) {
    var opt = { method: method, credentials: 'same-origin', cache: 'no-store', headers: { 'X-CSRF-Token': csrfValue, 'Accept': 'application/json' } };
    if (body) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
    return fetch(path, opt).then(function (r) {
      return r.text().then(function (t) { var d = null; try { d = t ? JSON.parse(t) : null; } catch (e) { d = null; } return { status: r.status, ok: r.ok, data: d }; });
    }, function () { return { network: true }; });
  }
  /* SHA-256 of name, size plus the first and last 1 MiB (the whole file when small) */
  function fingerprint(f) {
    if (!window.crypto || !crypto.subtle) return Promise.reject(new Error('This page needs a secure (https) connection to prepare large uploads.'));
    var head = f.size <= 2 * MB ? f : f.slice(0, MB), tail = f.size <= 2 * MB ? null : f.slice(f.size - MB);
    var parts = [head];
    if (tail) parts.push(tail);
    /* no lastModified: a phone re-selecting the same photo-library file can report a new timestamp for identical bytes */
    var enc = new TextEncoder().encode([f.name, f.size].join('|') + '|');
    return Promise.all(parts.map(function (b) { return b.arrayBuffer(); })).then(function (bufs) {
      var all = new Uint8Array(enc.length + bufs.reduce(function (n, b) { return n + b.byteLength; }, 0)), at = enc.length;
      all.set(enc, 0); bufs.forEach(function (b) { all.set(new Uint8Array(b), at); at += b.byteLength; });
      return crypto.subtle.digest('SHA-256', all);
    }).then(function (d) { return Array.prototype.map.call(new Uint8Array(d), function (x) { return ('0' + x.toString(16)).slice(-2); }).join(''); });
  }

  /* The type picker and (for World entries) the story/season choice decide which fields apply.
     Hidden fields stay in the form so their saved values round-trip. */
  var kindEl = $('f-kind');
  var tvBox = document.querySelector('[data-only="tv"]');
  var roleBox = $('f-world_role');
  var MAX_STORY = 8, MAX_SEASON = 3;
  var uiRole = form.dataset.role || 'story';
  function currentRole() {
    var r = form.querySelector('input[name="world_role"]:checked');
    return r ? r.value : 'story';
  }
  function applyKind() {
    var k = kindEl ? kindEl.value : 'world', tv = k === 'tv';
    uiRole = tv ? 'tv' : currentRole();
    form.dataset.role = uiRole;
    if (tvBox && !saved) { tvBox.hidden = !tv; tvBox.disabled = !tv; }
    if (roleBox) { roleBox.hidden = tv; roleBox.disabled = tv; }
    document.querySelectorAll('[data-ui]').forEach(function (el) {
      if (el === roleBox || el.id === 'video-chip') return;
      el.hidden = (' ' + el.dataset.ui + ' ').indexOf(' ' + uiRole + ' ') === -1;
    });
    var pre = $('slug-prefix'); if (pre) pre.textContent = tv ? '/tv/' : '/world/';
    var dt = $('d-text');
    if (dt && !saved && !$('f-summary').value && !$('f-body').value) dt.open = !tv; /* a video's text is optional; a story's text is the point */
    if (!saved) { $('page-title').textContent = tv ? 'New video' : uiRole === 'season' ? 'New season' : 'New story'; }
    var pub = $('btn-publish');
    if (pub) pub.dataset.confirm = 'Publish this? It will be saved and appear on the public ' + (tv ? 'Rei TV' : 'World') + ' page right away.';
    if (typeof renderGallery === 'function') { renderGallery(); validate(); }
    if (typeof updateGate === 'function') updateGate();
  }
  function maxGallery() { return uiRole === 'season' ? MAX_SEASON : MAX_STORY; }
  if (kindEl && kindEl.tagName === 'SELECT') kindEl.addEventListener('change', applyKind);
  form.querySelectorAll('input[name="world_role"]').forEach(function (r) { r.addEventListener('change', applyKind); });

  /* video link sanity hint (the server still validates) */
  var vurl = $('f-video_url'), vwarn = $('video-warn');
  if (vurl && vwarn) {
    var check = function () {
      var v = vurl.value.trim(); vwarn.hidden = !v; vwarn.textContent = '';
      if (!v) return;
      var host = '';
      try { host = new URL(v).hostname.toLowerCase().replace(/^www\./, ''); } catch (e) { vwarn.textContent = 'That doesn’t look like a full web link yet.'; return; }
      if (/(^|\.)youtube\.com$|^youtu\.be$|^youtube-nocookie\.com$/.test(host)) vwarn.textContent = '✓ Looks like a YouTube link.';
      else if (/(^|\.)vimeo\.com$/.test(host)) vwarn.textContent = '✓ Looks like a Vimeo link.';
      else vwarn.textContent = 'That doesn’t look like YouTube or Vimeo. Only those two work.';
    };
    vurl.addEventListener('input', check); check();
  }

  /* ---- file previews ---- */
  var cover = $('f-cover'), gal = $('f-gallery');
  var coverUrl = null, galFiles = [], galUrls = [];
  var coverMsg = $('cover-msg'), galMsg = $('gallery-msg');

  function note(el, text) { el.textContent = text; el.hidden = !text; }

  function validate() {
    var cm = '', gm = [], total = 0;
    var cf = cover && cover.files && cover.files[0];
    if (cf) {
      total += cf.size;
      if (!okType(cf)) cm = cf.name + ' isn’t a JPEG, PNG or WebP photo.';
      else if (cf.size > MAX_EACH) cm = cf.name + ' is ' + size(cf.size) + '. Each photo can be up to 8 MB.';
    }
    galFiles.forEach(function (f) {
      total += f.size;
      if (!okType(f)) gm.push(f.name + ' isn’t a JPEG, PNG or WebP photo.');
      else if (f.size > MAX_EACH) gm.push(f.name + ' is ' + size(f.size) + ' (limit 8 MB).');
    });
    var kept = keepExisting() ? existing.length : 0, cap = maxGallery();
    if (kept + galFiles.length > cap) gm.push((uiRole === 'season' ? 'A season can have up to 3 campaign images' : 'A gallery can have up to 8 photos') + '. You have ' + kept + ' saved and ' + galFiles.length + ' new' + (kept ? ' (tick “Replace the current gallery” to start over)' : '') + '.');
    var tm = total > MAX_TOTAL ? 'These photos add up to ' + size(total) + '. The photo limit is 19 MB per save, so remove or shrink some.' : '';
    if (cover) { note(coverMsg, cm); cover.setCustomValidity(cm || tm); }
    if (gal) { note(galMsg, gm.join(' ') || tm); gal.setCustomValidity(gm.join(' ') || tm); }
    return !(cm || gm.length || tm);
  }

  if (cover) {
    cover.addEventListener('change', function () {
      var box = $('cover-new'), img = box.querySelector('img'), f = cover.files[0];
      if (coverUrl) { URL.revokeObjectURL(coverUrl); coverUrl = null; }
      if (!f) { box.hidden = true; validate(); return; }
      coverUrl = URL.createObjectURL(f);
      img.src = coverUrl;
      $('cover-new-name').textContent = f.name + ' · ' + size(f.size) + '.';
      box.hidden = false;
      validate(); touch();
    });
    $('cover-clear').addEventListener('click', function () {
      cover.value = ''; cover.dispatchEvent(new Event('change', { bubbles: true })); cover.focus();
    });
  }

  /* ---- gallery: one card per resulting photo (saved ones first, then new), serialised into gallery_meta ---- */
  var ASPECTS = [['4/5', 'Portrait 4:5'], ['3/4', 'Portrait 3:4'], ['1/1', 'Square 1:1'], ['3/2', 'Landscape 3:2'], ['16/9', 'Wide 16:9']];
  var metaField = $('gallery_meta'), cardsBox = $('gallery-cards'), cardsWrap = $('gallery-cards-wrap');
  var existing = [], newMeta = [], uid = 0;
  document.querySelectorAll('#gallery-current li[data-url]').forEach(function (li) {
    existing.push({ url: li.dataset.url, alt: li.dataset.alt || '', caption: li.dataset.caption || '', aspect: li.dataset.aspect || '4/5', showQuote: li.dataset.showQuote === 'yes', saved: true });
  });
  function keepExisting() { var r = $('f-replace_gallery'); return !(r && r.checked); }
  function key(f) { return [f.name, f.size, f.lastModified].join('|'); }
  function items() { return (keepExisting() ? existing : []).concat(newMeta); }
  function serializeMeta() {
    if (!metaField) return;
    metaField.value = JSON.stringify(items().map(function (g) {
      return { alt: g.alt.slice(0, 250), caption: g.caption.slice(0, 250), aspect: g.aspect, showQuote: !!g.showQuote };
    }));
  }
  function syncGalleryInput() {
    var dt = new DataTransfer();
    galFiles.forEach(function (f) { dt.items.add(f); });
    gal.files = dt.files;
  }
  function field(labelText, control, cls) {
    var wrap = document.createElement('div'); wrap.className = 'ea-gfield' + (cls ? ' ' + cls : '');
    var lab = document.createElement('label'); lab.textContent = labelText; lab.htmlFor = control.id;
    wrap.appendChild(lab); wrap.appendChild(control); return wrap;
  }
  function renderGallery() {
    if (!cardsBox) return;
    galUrls.forEach(function (u) { URL.revokeObjectURL(u); }); galUrls = [];
    cardsBox.textContent = '';
    var list = items(), nExisting = keepExisting() ? existing.length : 0;
    list.forEach(function (g, i) {
      var isNew = i >= nExisting, id = 'g' + (++uid);
      var li = document.createElement('li'); li.className = 'ea-gcard' + (isNew ? ' is-new' : '');
      var fig = document.createElement('div'); fig.className = 'ea-gthumb';
      var img = document.createElement('img'); img.alt = '';
      if (isNew) { var u = URL.createObjectURL(g.file); galUrls.push(u); img.src = u; } else { img.src = g.url; img.loading = 'lazy'; }
      fig.appendChild(img);
      var body = document.createElement('div'); body.className = 'ea-gbody';
      var head = document.createElement('p'); head.className = 'ea-gtitle';
      head.textContent = 'Photo ' + (i + 1) + ' · ' + (isNew ? g.file.name + ' (' + size(g.file.size) + ', new)' : 'saved');
      body.appendChild(head);
      var alt = document.createElement('input'); alt.type = 'text'; alt.id = id + '-alt'; alt.maxLength = 250; alt.value = g.alt; alt.autocomplete = 'off';
      alt.addEventListener('input', function () { g.alt = alt.value; serializeMeta(); });
      var cap = document.createElement('input'); cap.type = 'text'; cap.id = id + '-cap'; cap.maxLength = 250; cap.value = g.caption; cap.autocomplete = 'off';
      cap.addEventListener('input', function () { g.caption = cap.value; serializeMeta(); });
      var asp = document.createElement('select'); asp.id = id + '-asp';
      ASPECTS.forEach(function (a) { var o = document.createElement('option'); o.value = a[0]; o.textContent = a[1]; if (a[0] === g.aspect) o.selected = true; asp.appendChild(o); });
      asp.addEventListener('change', function () { g.aspect = asp.value; serializeMeta(); });
      body.appendChild(field('Describe the photo', alt));
      body.appendChild(field('Caption', cap));
      body.appendChild(field('Shape on the wall', asp, 'ea-gshape'));
      var q = document.createElement('label'); q.className = 'ea-check ea-gquote'; q.dataset.ui = 'story';
      q.hidden = uiRole !== 'story';
      var qc = document.createElement('input'); qc.type = 'checkbox'; qc.checked = !!g.showQuote; qc.id = id + '-q';
      var qs = document.createElement('span'); qs.textContent = 'Show the story’s quote with this photo';
      q.appendChild(qc); q.appendChild(qs);
      qc.addEventListener('change', function () {
        g.showQuote = qc.checked;
        if (qc.checked) { /* a room carries its quote on one photo only */
          items().forEach(function (o) { if (o !== g) o.showQuote = false; });
          cardsBox.querySelectorAll('.ea-gquote input').forEach(function (c) { if (c !== qc) c.checked = false; });
        }
        serializeMeta();
      });
      body.appendChild(q);
      if (isNew) {
        var x = document.createElement('button'); x.type = 'button'; x.className = 'ea-link ea-gremove';
        x.textContent = 'Remove this photo'; x.setAttribute('aria-label', 'Remove ' + g.file.name);
        x.addEventListener('click', function () {
          var at = newMeta.indexOf(g); newMeta.splice(at, 1); galFiles.splice(at, 1);
          syncGalleryInput(); renderGallery(); validate(); touch();
          (cardsBox.querySelector('.ea-gremove') || gal).focus();
        });
        body.appendChild(x);
      }
      li.appendChild(fig); li.appendChild(body); cardsBox.appendChild(li);
    });
    if (cardsWrap) cardsWrap.hidden = !list.length;
    var cur = $('gallery-current'); if (cur && cardsBox) cur.hidden = true;
    var c = $('gallery-count');
    if (c) { c.hidden = !galFiles.length; c.textContent = galFiles.length ? galFiles.length + ' new photo' + (galFiles.length === 1 ? '' : 's') + ' chosen · ' + size(galFiles.reduce(function (n, f) { return n + f.size; }, 0)) + ' · ' + list.length + ' of ' + maxGallery() + ' in the gallery' : ''; }
    serializeMeta();
  }
  if (gal) {
    gal.addEventListener('change', function () {
      var seen = {}; galFiles.forEach(function (f) { seen[key(f)] = 1; });
      Array.prototype.forEach.call(gal.files, function (f) {
        if (seen[key(f)]) return;
        seen[key(f)] = 1; galFiles.push(f);
        newMeta.push({ file: f, alt: '', caption: '', aspect: '4/5', showQuote: false });
      });
      syncGalleryInput(); renderGallery(); validate(); touch();
    });
    var rep = $('f-replace_gallery');
    if (rep) rep.addEventListener('change', function () { renderGallery(); validate(); });
  }

  /* ---- featured films: chips in order, serialised to the comma-separated field ---- */
  var featField = $('f-featured_films'), feat = $('feat');
  if (featField && feat) {
    var SLUG = /^[a-z0-9]+(-[a-z0-9]+)*$/, MAX_FEAT = 12, films = [];
    var fList = $('feat-list'), fIn = $('feat-input'), fMsg = $('feat-msg'), fEmpty = $('feat-empty');
    featField.value.split(',').forEach(function (v) { v = v.trim(); if (v && films.indexOf(v) === -1) films.push(v); });
    featField.hidden = true; feat.hidden = false;
    var drawFilms = function (focusIdx, focusWhat) {
      fList.textContent = '';
      films.forEach(function (slug, i) {
        var li = document.createElement('li'); li.className = 'ea-chip';
        var t = document.createElement('span'); t.textContent = (i + 1) + '. ' + slug;
        li.appendChild(t);
        [['↑', 'Move ' + slug + ' earlier', -1], ['↓', 'Move ' + slug + ' later', 1]].forEach(function (d) {
          var b = document.createElement('button'); b.type = 'button'; b.className = 'ea-chipbtn'; b.textContent = d[0]; b.setAttribute('aria-label', d[1]);
          b.disabled = (d[2] < 0 && i === 0) || (d[2] > 0 && i === films.length - 1);
          b.addEventListener('click', function () {
            var j = i + d[2]; var tmp = films[i]; films[i] = films[j]; films[j] = tmp; setFilms(j, d[2] < 0 ? 'up' : 'down');
          });
          li.appendChild(b);
        });
        var rm = document.createElement('button'); rm.type = 'button'; rm.className = 'ea-chipbtn'; rm.textContent = '×'; rm.setAttribute('aria-label', 'Remove ' + slug);
        rm.addEventListener('click', function () { films.splice(i, 1); setFilms(Math.min(i, films.length - 1), 'rm'); });
        li.appendChild(rm); fList.appendChild(li);
      });
      fEmpty.hidden = films.length > 0;
      if (focusIdx !== undefined && films[focusIdx] !== undefined) {
        var li2 = fList.children[focusIdx], bs = li2.querySelectorAll('button');
        var pick = focusWhat === 'up' && !bs[0].disabled ? bs[0] : focusWhat === 'down' && !bs[1].disabled ? bs[1] : bs[2];
        pick.focus();
      } else if (focusWhat === 'rm') { fIn.focus(); }
    };
    var setFilms = function (idx, what) { featField.value = films.join(','); drawFilms(idx, what); touch(); };
    var addFilms = function () {
      var parts = fIn.value.split(',').map(function (v) { return v.trim().toLowerCase(); }).filter(Boolean), msgs = [];
      if (!parts.length) { note(fMsg, 'Type the web address of a film first.'); return; }
      parts.forEach(function (p) {
        if (!SLUG.test(p)) msgs.push('“' + p + '” isn’t a web address. Use lowercase letters, numbers and dashes.');
        else if (films.indexOf(p) !== -1) msgs.push('“' + p + '” is already featured.');
        else if (films.length >= MAX_FEAT) msgs.push('You can feature up to 12 films.');
        else films.push(p);
      });
      note(fMsg, msgs.join(' '));
      if (!msgs.length) fIn.value = '';
      featField.value = films.join(','); drawFilms(); touch(); fIn.focus();
    };
    $('feat-add').addEventListener('click', addFilms);
    fIn.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); addFilms(); } });
    drawFilms();
  }

  renderGallery();

  /* ---- unsaved changes ---- */
  var msg = $('actions-msg'), msgText = msg ? msg.textContent : '';
  function touch() {
    dirty = true;
    if (msg) { msg.textContent = 'You have unsaved changes.'; msg.classList.add('is-dirty'); }
    var d = $('dirty-note'); if (d) d.hidden = false;
  }
  form.addEventListener('input', function (e) { if (e.target.type !== 'file') touch(); });
  form.addEventListener('change', function (e) { if (e.target.type !== 'file') touch(); });
  window.addEventListener('beforeunload', function (e) {
    if ((dirty && !submitting) || uploadApi.sending() || tapeApi.busy()) { e.preventDefault(); e.returnValue = ''; }
  });

  /* ---- publish / unpublish ask first; plain Save never does ---- */
  var dlg = $('confirm');
  function ask(text, done) {
    if (dlg && dlg.showModal) {
      $('confirm-text').textContent = text;
      var onClose = function () { dlg.removeEventListener('close', onClose); if (dlg.returnValue === 'ok') done(); };
      dlg.returnValue = '';
      dlg.addEventListener('close', onClose);
      dlg.showModal();
      $('confirm-cancel').focus();
    } else if (window.confirm(text)) { done(); }
  }
  form.querySelectorAll('button[data-confirm]').forEach(function (btn) {
    btn.addEventListener('click', function (e) {
      if (confirmedBtn === btn) return;
      if (!form.checkValidity()) return; // let the browser point at the problem field
      e.preventDefault();
      ask(btn.dataset.confirm, function () { confirmedBtn = btn; form.requestSubmit(btn); });
    });
  });

  /* ---- submit: show progress, guard double-clicks; the browser does the actual POST ---- */
  form.addEventListener('submit', function (e) {
    if (submitting) { e.preventDefault(); return; }
    if (!validate()) { e.preventDefault(); form.reportValidity(); return; }
    var act = e.submitter && e.submitter.value, wait = uiRole === 'tv' ? activeWait() : '', hold = uiRole === 'tv' && tapeOn ? tapeApi.holdSave() : '';
    /* the server also refuses this; the page just never sends it while the video is not ready */
    if (hold || (wait && (act === 'publish' || (act === 'save' && form.dataset.status === 'published')))) { e.preventDefault(); updateGate(); var gn = $('gate-note'); if (gn && !gn.hidden) gn.focus(); return; }
    if ((uploadApi.sending() || tapeApi.sending()) && !confirmedSend) {
      e.preventDefault();
      var sb = e.submitter;
      ask(tapeOn ? 'An answer is still uploading. Saving reloads this page and pauses it. After it reloads, choose that video file again and it continues where it stopped. Save now?' : 'The video is still uploading. Saving reloads this page and pauses the upload. After it reloads, choose the same video file again and it continues where it stopped. Save now?', function () { confirmedSend = true; form.requestSubmit(sb); });
      return;
    }
    serializeMeta();
    if (uploadApi.onSubmit && !tapeOn) uploadApi.onSubmit();
    tapeApi.onSubmit(tapeOn);
    submitting = true; confirmedBtn = null;
    var sub = e.submitter && e.submitter.value, files = (cover && cover.files && cover.files.length ? 1 : 0) + galFiles.length;
    var bytes = (cover && cover.files[0] ? cover.files[0].size : 0) + galFiles.reduce(function (n, f) { return n + f.size; }, 0);
    var verb = sub === 'publish' ? 'Publishing' : sub === 'unpublish' ? 'Unpublishing' : 'Saving';
    $('progress-text').textContent = verb + '…' + (files ? ' uploading ' + files + (files === 1 ? ' photo' : ' photos') + ' (' + size(bytes) + ')' : '');
    $('progress').hidden = false;
    document.body.classList.add('ea-busy');
    form.setAttribute('aria-busy', 'true');
  });
  window.addEventListener('pageshow', function (e) {
    if (e.persisted) { submitting = false; document.body.classList.remove('ea-busy'); form.removeAttribute('aria-busy'); $('progress').hidden = true; }
  });

  /* ---------------- original video upload ---------------- */
  var gateNote = $('gate-note');
  function activeWait() { return tapeOn ? tapeApi.blocked() : uploadApi.blocked(); }
  function updateGate() {
    var tv = uiRole === 'tv', wait = tv ? activeWait() : '', hold = tv && tapeOn ? tapeApi.holdSave() : '';
    var pub = $('btn-publish'), save = $('btn-save'), published = form.dataset.status === 'published';
    if (pub) { pub.disabled = !!(wait || hold); if (wait || hold) pub.setAttribute('aria-describedby', 'gate-note'); else pub.removeAttribute('aria-describedby'); }
    if (save) {
      var off = !!hold || (published && !!wait);
      save.disabled = off; if (off) save.setAttribute('aria-describedby', 'gate-note'); else save.removeAttribute('aria-describedby');
    }
    var unp = $('btn-unpublish'); if (unp) unp.disabled = !!hold;
    if (gateNote) {
      gateNote.hidden = !(wait || hold);
      gateNote.textContent = hold ? 'Saving is paused: ' + hold : wait ? (published ? 'Saving changes to the live page is paused: ' + wait : 'Publishing is paused: ' + wait + ' You can still save a draft.') : '';
    }
    var chip = $('video-chip'), c = tv ? (tapeOn ? tapeApi.chip() : (uploadApi.chip ? uploadApi.chip() : null)) : null;
    if (chip) { chip.hidden = !c; if (c) { chip.textContent = c.text; chip.className = 'ea-badge ea-vchip ' + c.cls; } }
    var ca = $('cover-auto');
    if (ca) ca.hidden = !(tapeOn ? tapeApi.ready() : (uploadApi.ready && uploadApi.ready())) || !!(cover && cover.files && cover.files[0]) || !!$('cover-current');
  }
  initUpload();
  initTape();
  applyKind();
  serializeMeta();

  function initUpload() {
    var up = $('up'); if (!up) return;
    var mediaInput = $('media_id');
    var STORE = 'ea-upload:' + (form.dataset.entryId || 'new');
    var BASE = UPLOADS;
    var EXTS = /\.(mp4|mov|m4v)$/i;
    var initialId = mediaInput.value || '';
    var cur = null;            // last object from the server
    var file = null, fp = '';  // the File being sent (never read whole) and its fingerprint
    var local = 'idle';        // idle | hashing | sending | paused
    var pausedWhy = '';
    var run = 0, xhr = null, pollTimer = 0, sentLive = 0, pollFails = 0;
    var els = {}; ['drop', 'file', 'card', 'name', 'badge', 'meta', 'bar', 'progress', 'working', 'status', 'resume', 'retry', 'cancel', 'replace', 'remove', 'preview', 'video', 'poster', 'msg', 'reopen', 'live', 'drop-title', 'drop-hint'].forEach(function (k) { els[k] = $('up-' + k); });
    $('up-nojs').hidden = true; up.hidden = false;

    function store(on) {
      try { if (on && cur) localStorage.setItem(STORE, JSON.stringify({ id: cur.id, fingerprint: fp, filename: cur.filename, size: cur.size })); else localStorage.removeItem(STORE); } catch (e) { /* private mode: resume by reselect still works via the server */ }
    }
    function stored() { try { return JSON.parse(localStorage.getItem(STORE) || 'null'); } catch (e) { return null; } }
    function say(text) { els.live.textContent = text; }
    var reopen403 = false;
    function fail(text) { els.msg.textContent = text; els.msg.hidden = !text; els.reopen.hidden = !(text && reopen403); if (!text) reopen403 = false; }
    function errText(res, what) {
      reopen403 = !!(res && res.status === 403);
      if (!res || res.network) return 'Can’t reach the server. Check your connection.';
      if (res.status === 401) return 'Your admin sign-in has expired. Sign in again in another tab (/you), then come back and press the button again. Your place in the upload is kept.';
      if (res.status === 403) return 'This editing page has expired (they last about an hour). Your text is still here and nothing has been published.';
      return (res.data && res.data.detail) || what + ' failed (' + res.status + ').';
    }
    function setMedia(id) {
      if (mediaInput.value !== id) { mediaInput.value = id; touch(); }
      updateGate();
    }

    /* the one place that decides what the user sees */
    function render() {
      var st = cur ? cur.status : '';
      var sending = local === 'sending', hashing = local === 'hashing';
      var needsFile = cur && st === 'uploading' && !sending && !hashing && local !== 'paused' && !file;
      var live = cur && (st === 'queued' || st === 'processing');
      els.card.hidden = !cur && !hashing;
      var showDrop = (!cur && !hashing) || st === 'cancelled' || needsFile || (local === 'paused' && !file);
      els.drop.hidden = !showDrop;
      els['drop-title'].textContent = needsFile ? 'Choose the same video file again to continue' : 'Drop the original video here';
      if (cur && !hashing) {
        els.name.textContent = cur.filename + ' · ' + mb(cur.size);
        els.meta.textContent = st === 'ready' && cur.duration ? 'Length ' + clock(cur.duration) : '';
      } else { els.name.textContent = file ? file.name + ' · ' + mb(file.size) : ''; els.meta.textContent = ''; }
      var badge = hashing ? 'Checking file' : local === 'paused' ? 'Paused' : sending ? 'Uploading' : needsFile ? 'Paused' : ({ uploading: 'Uploading', queued: 'Queued', processing: 'Processing', ready: 'Ready', failed: 'Failed', cancelled: 'Cancelled' }[st] || '');
      els.badge.textContent = badge;
      els.badge.className = 'ea-badge ' + (st === 'ready' && !sending ? 'is-published' : st === 'failed' ? 'is-failed' : 'is-draft');
      var pct = cur && cur.size ? Math.min(100, Math.floor(((cur.bytesReceived || 0) + (sending ? sentLive : 0)) / cur.size * 100)) : 0;
      var showBar = sending || local === 'paused' || needsFile;
      els.bar.hidden = !showBar;
      if (showBar) els.progress.value = pct;
      els.working.hidden = st !== 'processing' || sending;
      var text = '';
      if (hashing) text = 'Reading the start and end of the file so an interrupted upload can resume…';
      else if (sending) text = pct + '% · ' + mb(Math.min(cur.size, (cur.bytesReceived || 0) + sentLive)) + ' of ' + mb(cur.size) + ' sent. Keep this page open.';
      else if (local === 'paused') text = 'Paused at ' + pct + '% (' + mb(cur.bytesReceived || 0) + ' of ' + mb(cur.size) + ').';
      else if (needsFile) text = 'Upload stopped at ' + pct + '% (' + mb(cur.bytesReceived || 0) + ' of ' + mb(cur.size) + '). Choose the same file again to continue.';
      else if (st === 'queued') text = 'Uploaded. Waiting in line to be processed. Nothing is being converted yet.';
      else if (st === 'processing') text = 'Being converted for the web and a poster is being made. This can take a few minutes; there is no percentage.';
      else if (st === 'ready') text = 'Ready. This is the web version viewers will get.';
      else if (st === 'failed') text = 'Could not be processed' + (cur.error ? ': ' + cur.error : '.');
      else if (st === 'cancelled') text = 'Upload cancelled. Nothing was kept.';
      els.status.textContent = text;
      els.cancel.hidden = !(cur && (sending || hashing || local === 'paused' || needsFile || st === 'uploading' || st === 'queued' || st === 'processing'));
      els.resume.hidden = !(local === 'paused' && file);
      els.retry.hidden = !(st === 'failed' && cur && cur.bytesReceived >= cur.size);
      els.replace.hidden = !(cur && (st === 'ready' || st === 'failed'));
      els.remove.hidden = !(cur && (st === 'ready' || st === 'failed' || st === 'cancelled'));
      /* real preview from the processed file only */
      var showPrev = cur && st === 'ready' && cur.src;
      els.preview.hidden = !showPrev;
      if (showPrev) {
        if (els.video.getAttribute('data-src') !== cur.src) {
          els.video.setAttribute('data-src', cur.src); els.video.src = cur.src;
          if (cur.poster) { els.video.poster = cur.poster; els.poster.src = cur.poster; els.poster.alt = 'Poster made from ' + cur.filename; els.poster.parentNode.hidden = false; }
          else { els.video.removeAttribute('poster'); els.poster.parentNode.hidden = true; }
        }
      } else if (els.video.getAttribute('data-src')) { els.video.pause(); els.video.removeAttribute('src'); els.video.removeAttribute('data-src'); els.video.load(); }
      up.dataset.state = hashing ? 'hashing' : sending ? 'uploading' : local === 'paused' ? 'paused' : needsFile ? 'reselect' : st || 'empty';
      updateGate();
    }
    els.video.addEventListener('error', function () { if (els.video.getAttribute('data-src')) fail('This browser could not play the preview. The file may still be fine; check it on the public page after publishing, or replace it.'); });
    els.video.addEventListener('loadeddata', function () { if (els.msg.textContent.indexOf('could not play') !== -1) fail(''); });

    uploadApi.chip = function () {
      var st = cur ? cur.status : '';
      if (local === 'hashing') return { text: 'Video: checking file', cls: 'is-draft' };
      if (!cur) return null;
      if (local === 'sending') return { text: 'Video: uploading ' + (els.progress.value || 0) + '%', cls: 'is-draft' };
      if (local === 'paused' || (st === 'uploading' && !file)) return { text: 'Video: upload paused', cls: 'is-draft' };
      if (st === 'cancelled') return null;
      return { text: 'Video: ' + st, cls: st === 'ready' ? 'is-published' : st === 'failed' ? 'is-failed' : 'is-draft' };
    };
    uploadApi.sending = function () { return local === 'sending' || local === 'hashing'; };
    /* hand the single video (if any) over to a question tape as its first answer; refuses while bytes are moving */
    uploadApi.take = function () {
      if (local === 'sending' || local === 'hashing' || local === 'paused' || (cur && cur.status === 'uploading' && !file)) return false;
      var old = cur; run++; cur = null; file = null; local = 'idle'; clearTimeout(pollTimer); store(false); setMedia(''); fail(''); render();
      return old || null;
    };
    uploadApi.has = function () { return !!(cur || mediaInput.value || local !== 'idle'); };
    uploadApi.ready = function () { return !!(cur && cur.status === 'ready' && mediaInput.value === cur.id); };
    uploadApi.blocked = function () {
      if (!mediaInput.value) return '';
      if (local === 'hashing') return 'the video file is still being checked.';
      if (!cur) return 'the video’s status is not known yet.';
      if (cur.id !== mediaInput.value) return '';
      var st = cur.status;
      if (st === 'ready') return '';
      if (st === 'uploading') return 'the video is still uploading.';
      if (st === 'queued') return 'the video is queued for processing.';
      if (st === 'processing') return 'the video is still processing.';
      if (st === 'failed') return 'the video failed to process. Retry it or replace it.';
      return '';
    };

    /* ---- choose / drop ---- */
    function choose(f) {
      fail('');
      if (!f) return;
      if (!EXTS.test(f.name)) { fail(f.name + ' isn’t an MP4, MOV or M4V video.'); return; }
      if (f.size <= 0) { fail(f.name + ' is empty.'); return; }
      if (f.size > MAX_VIDEO) { fail(f.name + ' is ' + mb(f.size) + '. The limit is 1 GB.'); return; }
      var previous = cur;
      run++; var token = run; file = f; local = 'hashing'; cur = previous && previous.status === 'uploading' ? previous : null; render();
      fingerprint(f).then(function (h) {
        if (token !== run) return null;
        fp = h;
        return api('POST', BASE, { filename: f.name, size: f.size, fingerprint: h });
      }).then(function (res) {
        if (!res || token !== run) return;
        if (!res.ok || !res.data) { local = 'idle'; file = null; cur = null; fail(errText(res, 'Starting the upload') + (res.status === 413 ? '' : '')); render(); return; }
        if (previous && previous.id !== res.data.id && previous.status === 'uploading') { api('POST', BASE + '/' + previous.id + '/cancel'); }
        cur = res.data; local = 'idle'; sentLive = 0; store(true); setMedia(cur.id);
        say(res.status === 200 && cur.bytesReceived ? 'Resuming at ' + Math.floor(cur.bytesReceived / cur.size * 100) + ' percent.' : 'Upload started.');
        flow(token);
      }).catch(function (e) { if (token !== run) return; local = 'idle'; file = null; cur = null; fail(e && e.message ? e.message : 'Could not read that file.'); render(); });
    }
    els.file.addEventListener('change', function () { var f = els.file.files[0]; els.file.value = ''; choose(f); });
    ['dragenter', 'dragover'].forEach(function (n) { els.drop.addEventListener(n, function (e) { e.preventDefault(); els.drop.classList.add('is-over'); }); });
    ['dragleave', 'drop'].forEach(function (n) { els.drop.addEventListener(n, function (e) { e.preventDefault(); els.drop.classList.remove('is-over'); }); });
    els.drop.addEventListener('drop', function (e) {
      var fl = e.dataTransfer && e.dataTransfer.files;
      if (fl && fl.length > 1) { fail('Drop one video at a time.'); return; }
      choose(fl && fl[0]);
    });
    /* a stray drop elsewhere on the page must not navigate away from the form */
    ['dragover', 'drop'].forEach(function (n) { window.addEventListener(n, function (e) { if (!els.drop.contains(e.target) && e.dataTransfer && Array.prototype.indexOf.call(e.dataTransfer.types || [], 'Files') !== -1) e.preventDefault(); }); });

    /* An upload that is not yet saved with this entry stays remembered (id + fingerprint only) so a reopened editor can recover it. */
    function settle() {
      if (!cur) return;
      if (cur.status === 'cancelled' || (cur.status === 'ready' && cur.id === initialId)) store(false); else store(true);
    }
    uploadApi.onSubmit = function () { if (cur && cur.status !== 'uploading') store(false); };

    /* ---- the state machine after the upload exists ---- */
    function flow(token) {
      if (token !== run || !cur) return;
      var st = cur.status;
      if (st === 'uploading') {
        if (cur.bytesReceived >= cur.size) { finish(token); return; }
        if (!file) { local = 'idle'; render(); return; }
        send(token);
      } else { local = 'idle'; render(); if (st === 'queued' || st === 'processing') poll(); else if (st === 'ready' || st === 'failed' || st === 'cancelled') { settle(); if (st === 'cancelled') setMedia(''); } }
    }
    function postChunk(off, blob, token) {
      return new Promise(function (resolve) {
        var x = new XMLHttpRequest(); xhr = x;
        x.open('POST', BASE + '/' + cur.id + '/chunk');
        x.setRequestHeader('X-CSRF-Token', csrfValue); x.setRequestHeader('Upload-Offset', String(off)); x.setRequestHeader('Content-Type', 'application/octet-stream'); x.setRequestHeader('Accept', 'application/json');
        x.upload.onprogress = function (e) { if (token === run && e.lengthComputable) { sentLive = e.loaded; render(); } };
        x.onload = function () { var d = null; try { d = x.responseText ? JSON.parse(x.responseText) : null; } catch (e) { d = null; } resolve({ status: x.status, ok: x.status >= 200 && x.status < 300, data: d }); };
        x.onerror = x.ontimeout = function () { resolve({ network: true }); };
        x.onabort = function () { resolve({ aborted: true }); };
        x.send(blob);
      });
    }
    function pause(why) { local = 'paused'; sentLive = 0; fail(why); render(); say('Upload paused.'); }
    function send(token) {
      var chunk = cur.chunkSize || 8388608, fails = 0, drift = 0;
      local = 'sending'; sentLive = 0; render();
      /* the response is unknown or the offset is wrong: ask the server where it actually is before sending anything */
      function resync(attempt) {
        if (token !== run) return;
        api('GET', BASE + '/' + cur.id).then(function (g) {
          if (token !== run) return;
          if (g.ok && g.data) { cur = g.data; if (cur.status !== 'uploading') flow(token); else next(); }
          else if (g.status === 401 || g.status === 403) pause(errText(g, 'The upload'));
          else if (g.status === 404) { fail('The server no longer has this upload. Choose the file again to start over.'); local = 'idle'; file = null; cur = null; store(false); setMedia(''); render(); }
          else if (attempt >= 5) pause('Can’t reach the server. Your place is kept; press Resume when it is back.');
          else setTimeout(function () { resync(attempt + 1); }, Math.min(8000, 600 * Math.pow(2, attempt)));
        });
      }
      function next() {
        if (token !== run) return;
        var off = cur.bytesReceived || 0;
        if (off >= cur.size) { finish(token); return; }
        sentLive = 0;
        postChunk(off, file.slice(off, Math.min(off + chunk, cur.size)), token).then(function (res) {
          if (token !== run || res.aborted) return;
          sentLive = 0;
          if (res.ok && res.data) { cur = res.data; fails = 0; drift = 0; fail(''); if (cur.status !== 'uploading') { flow(token); return; } render(); next(); return; }
          if (res.status === 401 || res.status === 403) { pause(errText(res, 'The upload')); return; }
          if (res.status === 409 || res.network || res.status >= 500) {
            if (res.status === 409) drift++; else fails++;
            if (fails > 5 || drift > 4) { pause(drift > 4 ? 'The server and this page disagree about how much was received. Choose the same file again.' : 'The connection keeps dropping. Your place is kept; press Resume when it is back.'); return; }
            say('Reconnecting…');
            setTimeout(function () { resync(0); }, res.status === 409 ? 0 : Math.min(8000, 600 * Math.pow(2, fails - 1)));
            return;
          }
          /* other 4xx: the server explained; keep the page and text, stop the upload */
          local = 'idle'; fail(errText(res, 'The upload')); render();
        });
      }
      next();
    }
    function finish(token) {
      api('POST', BASE + '/' + cur.id + '/complete').then(function (res) {
        if (token !== run) return;
        if (res.ok && res.data) { cur = res.data; local = 'idle'; store(true); say('Upload finished. Now ' + cur.status + '.'); flow(token); return; }
        if (res.status === 409) { api('GET', BASE + '/' + cur.id).then(function (g) { if (token !== run) return; if (g.ok && g.data) { cur = g.data; flow(token); } else pause(errText(g, 'Finishing the upload')); }); return; }
        pause(errText(res, 'Finishing the upload'));
      });
    }

    /* ---- polling: only while queued/processing, visible and attached ---- */
    function poll() {
      clearTimeout(pollTimer);
      if (!cur || (cur.status !== 'queued' && cur.status !== 'processing') || !up.isConnected || document.hidden) return;
      var token = run, id = cur.id;
      pollTimer = setTimeout(function () {
        if (token !== run || !cur || cur.id !== id) return;
        api('GET', BASE + '/' + id).then(function (res) {
          if (token !== run || !cur || cur.id !== id) return;
          if (res.ok && res.data) {
            pollFails = 0; var was = cur.status; cur = res.data; fail('');
            if (cur.status !== was) say('Video is now ' + cur.status + '.');
            if (cur.status === 'ready' || cur.status === 'failed' || cur.status === 'cancelled') settle();
            if (cur.status === 'cancelled') setMedia('');
            render();
          } else if (res.status === 401 || res.status === 403) { fail(errText(res, 'Checking the video')); render(); return; }
          else { pollFails++; fail(pollFails > 2 ? 'Can’t check the video’s progress right now. Still trying.' : ''); }
          poll();
        });
      }, pollFails ? 5000 : 2000);
    }
    document.addEventListener('visibilitychange', function () { if (!document.hidden) poll(); else clearTimeout(pollTimer); });

    /* ---- buttons ---- */
    els.resume.addEventListener('click', function () { fail(''); run++; send(run); });
    els.retry.addEventListener('click', function () {
      fail(''); els.retry.disabled = true;
      api('POST', BASE + '/' + cur.id + '/retry').then(function (res) {
        els.retry.disabled = false;
        if (res.ok && res.data) { cur = res.data; say('Trying again.'); flow(++run); } else { fail(errText(res, 'Retrying')); render(); }
      });
    });
    els.cancel.addEventListener('click', function () {
      var id = cur && cur.id; if (!id) { run++; local = 'idle'; file = null; render(); return; }
      els.cancel.disabled = true;
      api('POST', BASE + '/' + id + '/cancel').then(function (res) {
        els.cancel.disabled = false;
        if (res.ok) {
          run++; if (xhr) { try { xhr.abort(); } catch (e) { /* already done */ } }
          cur = res.data || { id: id, status: 'cancelled', filename: cur.filename, size: cur.size, bytesReceived: 0 }; cur.status = 'cancelled';
          local = 'idle'; file = null; clearTimeout(pollTimer); store(false); setMedia(''); say('Upload cancelled.'); fail(''); render();
          els.file.focus();
        } else { fail(errText(res, 'Cancelling')); }
      });
    });
    els.replace.addEventListener('click', function () {
      /* detach now; the old file is only cancelled on the server if it was never saved with this entry */
      var old = cur; if (old && old.id !== initialId) api('POST', BASE + '/' + old.id + '/cancel');
      run++; cur = null; file = null; local = 'idle'; store(false); setMedia(''); fail(''); render(); els.file.focus();
    });
    els.remove.addEventListener('click', function () {
      var old = cur; if (old && old.id !== initialId && old.status !== 'cancelled') api('POST', BASE + '/' + old.id + '/cancel');
      run++; cur = null; file = null; local = 'idle'; store(false); setMedia(''); fail(''); say('Video removed from this form.'); render(); els.file.focus();
    });

    /* ---- start-up: server state, or a remembered upload to resume ---- */
    var initial = null; try { initial = JSON.parse($('media-data').textContent); } catch (e) { initial = null; }
    function adopt(obj, remembered) {
      cur = obj; fp = remembered && remembered.fingerprint || ''; file = null; local = 'idle'; run++;
      if (cur.status === 'cancelled') { cur = null; store(false); render(); return; }
      if (cur.id !== mediaInput.value) setMedia(cur.id); else updateGate();
      if (cur.status === 'uploading' && cur.bytesReceived >= cur.size) { render(); finish(run); return; }
      render(); flow(run);
    }
    var mem = stored();
    if (initial && initial.id) { cur = initial; }
    render();
    if (mem && mem.id && mem.id !== (initial && initial.id)) {
      api('GET', BASE + '/' + mem.id).then(function (res) {
        if (res.ok && res.data && res.data.status !== 'cancelled') adopt(res.data, mem);
        else if (res.status === 404 || (res.ok && res.data && res.data.status === 'cancelled')) { store(false); if (initial && initial.id) adopt(initial); }
        else if (initial && initial.id) adopt(initial);
      });
    } else if (initial && initial.id) adopt(initial, mem);
    else if (mediaInput.value) {
      api('GET', BASE + '/' + mediaInput.value).then(function (res) { if (res.ok && res.data) adopt(res.data); else { fail(errText(res, 'Checking the video')); render(); } });
    }
  }

  /* ---------------- question tape: several answer videos ----------------
     Each chosen file becomes an answer. Files upload one at a time through the same chunked endpoints as a single video;
     once an upload has a server id it can be saved as a draft while it is still being prepared. The page keeps the order,
     optional names and include choices in memory and writes them to the hidden "clips" field only when the form is sent. */
  function initTape() {
    var box = $('tape'); if (!box) return;
    var list = $('tape-list'), fileIn = $('tape-file'), again = $('tape-again'), drop = $('tape-drop'), sum = $('tape-sum'), msgEl = $('tape-msg');
    var emptyEl = $('tape-empty'), liveEl = $('tape-live'), clipsField = $('clips'), modeBox = $('tape-mode'), modeNote = $('mode-note');
    var rFilm = $('f-mode-film'), rTape = $('f-mode-tape'), mediaInput = $('media_id');
    var MAX_CLIPS = 100, MAX_LABEL = 80, EXTS = /\.(mp4|mov|m4v)$/i, BACKUP = 'ea-tape:' + (saved && form.dataset.entryId || 'new');
    var items = [], seq = 0, pumping = null, pollTimer = 0, pollFails = 0, savedIds = {}, again_for = null;
    var STATUS = { uploading: 'Uploading', queued: 'Queued', processing: 'Processing', ready: 'Ready', failed: 'Failed', cancelled: 'Cancelled' };

    function say(t) { liveEl.textContent = ''; setTimeout(function () { liveEl.textContent = t; }, 30); }
    function problem(t) { note(msgEl, t); }
    function nm(it) { return it.file ? it.file.name : it.media && it.media.filename || 'answer'; }
    function status(it) { return it.id && it.media ? it.media.status : ''; }
    function included() { return items.filter(function (i) { return i.included; }); }
    function errTxt(res, what) {
      if (!res || res.network) return 'Can’t reach the server. Check your connection.';
      if (res.status === 401) return 'Your admin sign-in has expired. Sign in again in another tab (/you), then press Resume. Your place is kept.';
      if (res.status === 403) return 'This editing page has expired (they last about an hour). Your list is still here and nothing has been published.';
      return (res.data && res.data.detail) || what + ' failed (' + res.status + ').';
    }
    function wasSaved(id) { return !!savedIds[id]; }

    /* ---- what the user sees for one answer ---- */
    function view(it) {
      var st = status(it), pct = 0, v = { badge: '', cls: 'is-draft', text: '', bar: false, working: false, btn: {} };
      var m = it.media;
      if (m && m.size) pct = Math.min(100, Math.floor(((m.bytesReceived || 0) + (it.st === 'sending' ? it.sent : 0)) / m.size * 100));
      if (!it.id) {
        v.badge = { waiting: 'Waiting', hashing: 'Checking file', starting: 'Starting', slot: 'Waiting for a slot', error: 'Problem' }[it.st] || 'Waiting';
        if (it.st === 'error') { v.cls = 'is-failed'; v.text = it.err; v.btn.retry = !!it.file; }
        else if (it.st === 'slot') v.text = 'Three videos are already being prepared. This one starts as soon as a place frees up.';
        else if (it.st === 'hashing') v.text = 'Reading the start and end of the file so an interrupted upload can resume…';
        else if (it.st === 'starting') v.text = 'Starting the upload…';
        else v.text = 'Waiting for the earlier answers to finish uploading. Not saved yet.';
        return v;
      }
      if (it.st === 'error') { v.badge = 'Problem'; v.cls = 'is-failed'; v.text = it.err; v.btn.retry = !!it.file; return v; }
      if (it.st === 'hashing' || it.st === 'starting') { v.badge = 'Checking file'; v.text = 'Checking the file…'; return v; }
      if (it.st === 'waiting' && it.file) { v.badge = 'Waiting'; v.text = 'Waiting for the earlier answers to finish uploading.'; return v; }
      if (it.st === 'sending') { v.badge = 'Uploading'; v.bar = true; v.pct = pct; v.text = pct + '% · ' + mb(Math.min(m.size, (m.bytesReceived || 0) + it.sent)) + ' of ' + mb(m.size) + ' sent. Keep this page open.'; return v; }
      if (it.st === 'paused') { v.badge = 'Paused'; v.bar = true; v.pct = pct; v.text = (it.err ? it.err + ' ' : '') + 'Paused at ' + pct + '%.'; v.btn.resume = true; return v; }
      if (!m) { v.badge = 'Checking'; v.text = 'Checking this answer’s status…'; return v; }
      v.badge = STATUS[st] || st;
      if (st === 'uploading') { v.badge = 'Paused'; v.bar = true; v.pct = pct; v.text = 'Upload stopped at ' + pct + '%. Choose the same file again to continue.'; v.btn.again = true; }
      else if (st === 'queued') v.text = 'Uploaded. Waiting in line to be processed.';
      else if (st === 'processing') { v.working = true; v.text = 'Being converted for the web. This can take a few minutes.'; }
      else if (st === 'ready') { v.cls = 'is-published'; v.text = 'Ready' + (m.duration ? ' · length ' + clock(m.duration) : '') + '.'; }
      else if (st === 'failed') { v.cls = 'is-failed'; v.text = 'Could not be processed' + (m.error ? ': ' + m.error : '.'); v.btn.retry = m.bytesReceived >= m.size; }
      else if (st === 'cancelled') { v.cls = 'is-failed'; v.text = 'This upload was cancelled. Remove it from the list.'; }
      return v;
    }

    /* ---- DOM: one stable <li> per answer so typing and focus survive progress updates ---- */
    function button(cls, text, label, fn) {
      var b = document.createElement('button'); b.type = 'button'; b.className = cls; b.textContent = text;
      if (label) b.setAttribute('aria-label', label);
      b.addEventListener('click', fn); return b;
    }
    function build(it) {
      var id = 'ans' + it.k, li = document.createElement('li'); li.className = 'ea-answer'; it.el = li;
      var head = document.createElement('div'); head.className = 'ea-answer-head';
      it.num = document.createElement('span'); it.num.className = 'ea-answer-num';
      it.title = document.createElement('p'); it.title.className = 'ea-answer-file';
      it.badge = document.createElement('span'); it.badge.className = 'ea-badge';
      head.appendChild(it.num); head.appendChild(it.title); head.appendChild(it.badge);
      var body = document.createElement('div'); body.className = 'ea-answer-body';
      it.poster = document.createElement('img'); it.poster.className = 'ea-answer-poster'; it.poster.alt = ''; it.poster.width = 96; it.poster.height = 54; it.poster.hidden = true;
      var fields = document.createElement('div'); fields.className = 'ea-answer-fields';
      var lab = document.createElement('label'); lab.htmlFor = id + '-name'; lab.innerHTML = 'Name <span class="ea-opt">optional</span>';
      it.input = document.createElement('input'); it.input.type = 'text'; it.input.id = id + '-name'; it.input.maxLength = MAX_LABEL; it.input.autocomplete = 'off'; it.input.value = it.label;
      it.input.setAttribute('aria-describedby', id + '-hint');
      it.input.addEventListener('input', function () { it.label = it.input.value; touch(); sync(); });
      var hint = document.createElement('p'); hint.className = 'ea-hint'; hint.id = id + '-hint'; hint.textContent = 'Shown with the question, for example who is answering. Leave empty to show “Answer 1 of 3”.';
      fields.appendChild(lab); fields.appendChild(it.input); fields.appendChild(hint);
      var inc = document.createElement('label'); inc.className = 'ea-check ea-answer-inc'; inc.htmlFor = id + '-inc';
      it.inc = document.createElement('input'); it.inc.type = 'checkbox'; it.inc.id = id + '-inc'; it.inc.checked = it.included;
      var incText = document.createElement('span'); incText.textContent = 'Include in the tape';
      inc.appendChild(it.inc); inc.appendChild(incText);
      it.inc.addEventListener('change', function () { it.included = it.inc.checked; li.classList.toggle('is-out', !it.included); touch(); layout(); say('Answer ' + (items.indexOf(it) + 1) + (it.included ? ' included.' : ' left out. The file is kept privately.')); });
      body.appendChild(it.poster); body.appendChild(fields);
      var stat = document.createElement('div'); stat.className = 'ea-answer-stat';
      it.bar = document.createElement('progress'); it.bar.max = 100; it.bar.value = 0; it.bar.hidden = true; it.bar.setAttribute('aria-labelledby', id + '-file');
      it.title.id = id + '-file';
      it.work = document.createElement('div'); it.work.className = 'ea-bar-wrap'; it.work.hidden = true; it.work.innerHTML = '<span class="ea-bar" aria-hidden="true"></span>';
      it.text = document.createElement('p'); it.text.className = 'ea-upstatus';
      stat.appendChild(it.bar); stat.appendChild(it.work); stat.appendChild(it.text);
      var btns = document.createElement('div'); btns.className = 'ea-answer-btns';
      it.up = button('ea-btn ea-answer-move', '↑', '', function () { move(it, -1); });
      it.down = button('ea-btn ea-answer-move', '↓', '', function () { move(it, 1); });
      it.bRetry = button('ea-btn', 'Try again', '', function () { retry(it); });
      it.bResume = button('ea-btn', 'Resume upload', '', function () { it.err = ''; it.st = 'waiting'; render(it); pump(); });
      it.bAgain = button('ea-btn', 'Choose the same file again', '', function () { again_for = it; again.value = ''; again.click(); });
      it.bRemove = button('ea-btn ea-btn-quiet', 'Remove', '', function () { remove(it); });
      [it.up, it.down, it.bRetry, it.bResume, it.bAgain, it.bRemove].forEach(function (b) { btns.appendChild(b); });
      li.appendChild(head); li.appendChild(body); li.appendChild(inc); li.appendChild(stat); li.appendChild(btns);
    }
    function render(it) {
      if (!it.el) build(it);
      var v = view(it), pos = items.indexOf(it) + 1, m = it.media;
      it.title.textContent = nm(it) + (m && m.size ? ' · ' + mb(m.size) : it.file ? ' · ' + mb(it.file.size) : '');
      it.badge.textContent = v.badge; it.badge.className = 'ea-badge ' + v.cls;
      it.bar.hidden = !v.bar; if (v.bar) it.bar.value = v.pct || 0;
      it.work.hidden = !v.working;
      it.text.textContent = v.text;
      it.bRetry.hidden = !v.btn.retry; it.bResume.hidden = !v.btn.resume; it.bAgain.hidden = !v.btn.again;
      it.el.dataset.state = !it.id ? it.st : (it.st !== 'idle' ? it.st : status(it) || 'checking');
      it.el.dataset.media = it.id || '';
      var poster = m && m.status === 'ready' && m.poster || '';
      if (poster) { if (it.poster.getAttribute('src') !== poster) it.poster.src = poster; it.poster.hidden = false; } else { it.poster.removeAttribute('src'); it.poster.hidden = true; }
      it.bRemove.setAttribute('aria-label', 'Remove answer ' + pos + ', ' + nm(it));
      it.bRetry.setAttribute('aria-label', 'Try answer ' + pos + ' again');
      it.bResume.setAttribute('aria-label', 'Resume uploading answer ' + pos);
      it.bAgain.setAttribute('aria-label', 'Choose the file for answer ' + pos + ' again');
      sync();
    }
    /* order, numbering, button states; moves nodes only when the order really changed */
    function layout() {
      var n = included().length, rank = 0;
      items.forEach(function (it, i) {
        if (!it.el) build(it);
        if (list.children[i] !== it.el) list.insertBefore(it.el, list.children[i] || null);
        it.num.textContent = String(i + 1);
        if (it.included) rank++;
        it.input.placeholder = it.included ? 'Answer ' + rank + ' of ' + n : 'Left out';
        it.up.textContent = '↑'; it.down.textContent = '↓';
        it.up.disabled = i === 0; it.down.disabled = i === items.length - 1;
        it.up.setAttribute('aria-label', 'Move answer ' + (i + 1) + ' earlier');
        it.down.setAttribute('aria-label', 'Move answer ' + (i + 1) + ' later');
        it.el.classList.toggle('is-out', !it.included);
        render(it);
      });
      while (list.children.length > items.length) list.removeChild(list.lastChild);
      emptyEl.hidden = items.length > 0;
      sync();
    }
    function sync() {
      var up = 0, prep = 0, bad = 0, out = 0;
      items.forEach(function (it) {
        var st = status(it), v = view(it);
        if (!it.included) out++;
        if (it.st === 'error' || st === 'failed' || st === 'cancelled') bad++;
        else if (!it.id || it.st === 'sending' || it.st === 'paused' || st === 'uploading') up++;
        else if (st === 'queued' || st === 'processing') prep++;
      });
      var parts = [items.length + (items.length === 1 ? ' answer' : ' answers'), included().length + ' included'];
      if (out) parts.push(out + ' left out');
      if (up) parts.push(up + ' uploading or waiting');
      if (prep) parts.push(prep + ' being prepared');
      if (bad) parts.push(bad + ' with a problem');
      sum.textContent = items.length ? parts.join(' · ') : '';
      box.dataset.count = items.length; var w = $('f-clips'); if (w) w.dataset.count = items.length;
      updateGate();
    }
    function move(it, d) {
      var i = items.indexOf(it), j = i + d; if (j < 0 || j >= items.length) return;
      items.splice(i, 1); items.splice(j, 0, it); touch(); layout();
      var pick = d < 0 ? (it.up.disabled ? it.down : it.up) : (it.down.disabled ? it.up : it.down);
      pick.focus(); say('Answer moved to position ' + (j + 1) + ' of ' + items.length + '.');
    }
    function remove(it) {
      var i = items.indexOf(it); if (i < 0) return;
      it.dead = true; it.run++;
      if (it.xhr) { try { it.xhr.abort(); } catch (e) { /* done */ } }
      var st = status(it);
      /* a file that was never saved with this entry is cancelled so its place and disk are freed; saved ones stay private */
      if (it.id && !wasSaved(it.id) && st !== 'cancelled') api('POST', UPLOADS + '/' + it.id + '/cancel');
      items.splice(i, 1);
      if (it.el && it.el.parentNode) it.el.parentNode.removeChild(it.el);
      if (pumping === it) pumping = null;
      problem(''); touch(); layout(); pump();
      var next = items[Math.min(i, items.length - 1)];
      (next ? next.bRemove : fileIn).focus();
      say('Removed ' + nm(it) + '.');
    }

    /* ---- choose / drop ---- */
    function addFiles(fl) {
      var msgs = [], added = 0;
      Array.prototype.forEach.call(fl || [], function (f) {
        var dup = items.some(function (o) { return o.file && o.file.name === f.name && o.file.size === f.size && o.file.lastModified === f.lastModified; });
        if (!EXTS.test(f.name)) msgs.push(f.name + ' isn’t an MP4, MOV or M4V video.');
        else if (f.size <= 0) msgs.push(f.name + ' is empty.');
        else if (f.size > MAX_VIDEO) msgs.push(f.name + ' is ' + mb(f.size) + '. The limit is 1 GB.');
        else if (dup) msgs.push(f.name + ' is already in the list.');
        else if (items.length >= MAX_CLIPS) msgs.push('A tape can have up to ' + MAX_CLIPS + ' answers. ' + f.name + ' was not added.');
        else { items.push({ k: ++seq, id: '', media: null, file: f, label: '', included: true, st: 'waiting', err: '', sent: 0, run: 0, fp: '' }); added++; }
      });
      problem(msgs.join(' '));
      if (added) { touch(); say(added + (added === 1 ? ' answer added.' : ' answers added.') + ' Uploading one at a time.'); }
      layout(); pump();
    }
    fileIn.addEventListener('change', function () { var fl = Array.prototype.slice.call(fileIn.files); fileIn.value = ''; addFiles(fl); });
    ['dragenter', 'dragover'].forEach(function (n) { drop.addEventListener(n, function (e) { e.preventDefault(); drop.classList.add('is-over'); }); });
    ['dragleave', 'drop'].forEach(function (n) { drop.addEventListener(n, function (e) { e.preventDefault(); drop.classList.remove('is-over'); }); });
    drop.addEventListener('drop', function (e) { addFiles(e.dataTransfer && e.dataTransfer.files); });
    again.addEventListener('change', function () {
      var f = again.files[0], it = again_for; again_for = null; again.value = '';
      if (!f || !it || items.indexOf(it) < 0) return;
      if (!EXTS.test(f.name)) { problem(f.name + ' isn’t an MP4, MOV or M4V video.'); return; }
      problem(''); it.file = f; it.err = ''; it.st = 'waiting'; it.fp = ''; render(it); pump();
    });

    /* ---- uploads: strictly one at a time ---- */
    function pump() {
      if (pumping) return;
      if (items.some(function (i) { return i.st === 'paused'; })) return; /* wait for Resume or Remove */
      var it = items.filter(function (i) { return i.st === 'waiting' && i.file; })[0];
      if (!it) { poll(); return; }
      pumping = it;
      begin(it).then(function () { if (pumping === it) pumping = null; pump(); });
    }
    function delay(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
    function fail(it, text) { it.st = 'error'; it.err = text; render(it); say('Problem with ' + nm(it) + '. ' + text); }
    function pause(it, text) { it.st = 'paused'; it.err = text; it.sent = 0; render(it); say('Upload paused. ' + text); }
    function begin(it, tries) {
      var token = ++it.run; tries = tries || 0;
      if (it.dead) return Promise.resolve();
      if (it.id && it.fp && it.media && it.media.status === 'uploading') { return transfer(it, token); }
      it.st = 'hashing'; render(it);
      return fingerprint(it.file).then(function (h) {
        if (it.dead || token !== it.run) return null;
        it.fp = h; it.st = 'starting'; render(it);
        return api('POST', UPLOADS, { filename: it.file.name, size: it.file.size, fingerprint: h });
      }).then(function (res) {
        if (!res || it.dead || token !== it.run) return;
        if (res.status === 409 && /another|existing upload/i.test(res.data && res.data.detail || '') && tries < 150) {
          it.st = 'slot'; render(it);
          return delay(4000).then(function () { return begin(it, tries + 1); });
        }
        if (!res.ok || !res.data) { fail(it, errTxt(res, 'Starting the upload')); return; }
        if (it.id && res.data.id !== it.id) { fail(it, 'That is not the file this answer was started with. Choose the same file again, or remove the answer.'); return; }
        if (items.some(function (o) { return o !== it && o.id === res.data.id; })) { fail(it, 'This video is already in the list as another answer. Remove one of them.'); return; }
        it.id = res.data.id; it.media = res.data; it.sent = 0; it.err = '';
        return transfer(it, token);
      }).catch(function (e) { if (!it.dead && token === it.run) fail(it, e && e.message ? e.message : 'Could not read that file.'); });
    }
    function transfer(it, token) {
      var m = it.media;
      if (m.status !== 'uploading') { it.st = 'idle'; render(it); poll(); return Promise.resolve(); }
      if (m.bytesReceived >= m.size) return complete(it, token);
      return sendChunks(it, token);
    }
    function chunkPost(it, off, blob, token) {
      return new Promise(function (resolve) {
        var x = new XMLHttpRequest(); it.xhr = x;
        x.open('POST', UPLOADS + '/' + it.id + '/chunk');
        x.setRequestHeader('X-CSRF-Token', csrfValue); x.setRequestHeader('Upload-Offset', String(off)); x.setRequestHeader('Content-Type', 'application/octet-stream'); x.setRequestHeader('Accept', 'application/json');
        x.upload.onprogress = function (e) { if (token === it.run && e.lengthComputable) { it.sent = e.loaded; render(it); } };
        x.onload = function () { var d = null; try { d = x.responseText ? JSON.parse(x.responseText) : null; } catch (e) { d = null; } resolve({ status: x.status, ok: x.status >= 200 && x.status < 300, data: d }); };
        x.onerror = x.ontimeout = function () { resolve({ network: true }); };
        x.onabort = function () { resolve({ aborted: true }); };
        x.send(blob);
      });
    }
    function sendChunks(it, token) {
      return new Promise(function (done) {
        var chunk = it.media.chunkSize || 8388608, fails = 0, drift = 0;
        function stale() { return it.dead || token !== it.run; }
        it.st = 'sending'; it.sent = 0; render(it);
        function resync(attempt) {
          if (stale()) { done(); return; }
          api('GET', UPLOADS + '/' + it.id).then(function (g) {
            if (stale()) { done(); return; }
            if (g.ok && g.data) { it.media = g.data; if (g.data.status !== 'uploading') { it.st = 'idle'; render(it); poll(); done(); } else next(); }
            else if (g.status === 401 || g.status === 403) { pause(it, errTxt(g, 'The upload')); done(); }
            else if (g.status === 404) { it.id = ''; it.media = null; fail(it, 'The server no longer has this upload. Press Try again to start it over.'); done(); }
            else if (attempt >= 5) { pause(it, 'Can’t reach the server. Your place is kept; press Resume when it is back.'); done(); }
            else setTimeout(function () { resync(attempt + 1); }, Math.min(8000, 600 * Math.pow(2, attempt)));
          });
        }
        function next() {
          if (stale()) { done(); return; }
          var off = it.media.bytesReceived || 0;
          if (off >= it.media.size) { complete(it, token).then(done); return; }
          it.sent = 0;
          chunkPost(it, off, it.file.slice(off, Math.min(off + chunk, it.media.size)), token).then(function (res) {
            if (stale() || res.aborted) { done(); return; }
            it.sent = 0;
            if (res.ok && res.data) {
              it.media = res.data; fails = 0; drift = 0;
              if (it.media.status !== 'uploading') { it.st = 'idle'; render(it); poll(); done(); return; }
              render(it); next(); return;
            }
            if (res.status === 401 || res.status === 403) { pause(it, errTxt(res, 'The upload')); done(); return; }
            if (res.status === 409 || res.network || res.status >= 500) {
              if (res.status === 409) drift++; else fails++;
              if (fails > 5 || drift > 4) { pause(it, drift > 4 ? 'The server and this page disagree about how much was received. Choose the same file again.' : 'The connection keeps dropping. Your place is kept; press Resume when it is back.'); done(); return; }
              say('Reconnecting…');
              setTimeout(function () { resync(0); }, res.status === 409 ? 0 : Math.min(8000, 600 * Math.pow(2, fails - 1)));
              return;
            }
            /* other 4xx: the server explained; keep this answer, its file and the rest of the list */
            fail(it, errTxt(res, 'The upload')); done();
          });
        }
        next();
      });
    }
    function complete(it, token) {
      return api('POST', UPLOADS + '/' + it.id + '/complete').then(function (res) {
        if (it.dead || token !== it.run) return;
        if (res.ok && res.data) { it.media = res.data; it.st = 'idle'; it.sent = 0; render(it); say(nm(it) + ' uploaded. Now ' + it.media.status + '.'); poll(); return; }
        if (res.status === 409) {
          return api('GET', UPLOADS + '/' + it.id).then(function (g) {
            if (it.dead || token !== it.run) return;
            if (g.ok && g.data) { it.media = g.data; it.st = 'idle'; render(it); poll(); } else pause(it, errTxt(g, 'Finishing the upload'));
          });
        }
        pause(it, errTxt(res, 'Finishing the upload'));
      });
    }
    function retry(it) {
      it.err = '';
      if (!it.id) { it.st = 'waiting'; render(it); pump(); return; }
      var st = status(it);
      if (it.st === 'error') { it.st = it.file && st === 'uploading' ? 'waiting' : 'idle'; render(it); pump(); return; }
      it.bRetry.disabled = true;
      api('POST', UPLOADS + '/' + it.id + '/retry').then(function (res) {
        it.bRetry.disabled = false;
        if (res.ok && res.data) { it.media = res.data; render(it); say('Trying again.'); poll(); }
        else { it.err = errTxt(res, 'Retrying'); problem(it.err); render(it); }
      });
    }

    /* ---- polling statuses of answers that are being prepared ---- */
    function pending() { return items.filter(function (i) { return i.id && i.st === 'idle' && (!i.media || i.media.status === 'queued' || i.media.status === 'processing'); }); }
    function poll() {
      clearTimeout(pollTimer);
      if (document.hidden || !pending().length) return;
      pollTimer = setTimeout(function () {
        var todo = pending();
        Promise.all(todo.map(function (it) {
          return api('GET', UPLOADS + '/' + it.id).then(function (res) {
            if (it.dead || items.indexOf(it) < 0) return;
            if (res.ok && res.data) {
              pollFails = 0; var was = it.media && it.media.status; it.media = res.data;
              if (was && was !== it.media.status) say(nm(it) + ' is now ' + it.media.status + '.');
              if (it.media.status === 'uploading' && it.file && it.st === 'idle') { it.st = 'waiting'; }
              render(it);
            } else if (res.status === 404) { it.media = { id: it.id, filename: 'Missing file', status: 'cancelled', size: 0 }; render(it); }
            else pollFails++;
          });
        })).then(function () { if (pollFails > 2) problem('Can’t check the videos’ progress right now. Still trying.'); else if (/progress right now/.test(msgEl.textContent)) problem(''); poll(); pump(); });
      }, pollFails ? 5000 : 2000);
    }
    document.addEventListener('visibilitychange', function () { if (!document.hidden) poll(); else clearTimeout(pollTimer); });

    /* ---- state offered to the rest of the page ---- */
    function label(it) { var i = items.indexOf(it) + 1; return 'answer ' + i + (it.label.trim() ? ' (' + it.label.trim() + ')' : ''); }
    tapeApi.sending = function () { return tapeOn && items.some(function (i) { return i.st === 'sending'; }); };
    tapeApi.busy = function () { return tapeOn && items.some(function (i) { return (i.file && !i.id) || i.st === 'sending' || i.st === 'hashing'; }); };
    tapeApi.holdSave = function () {
      if (!tapeOn) return '';
      for (var k = 0; k < items.length; k++) {
        var it = items[k];
        if (!it.id) return label(it) + ' has not started uploading yet' + (it.st === 'error' ? ' (' + it.err + ')' : '') + '. Wait for it, press Try again, or remove it.';
        if (status(it) === 'cancelled') return label(it) + ' was cancelled. Remove it.';
        if (it.st === 'error' && !it.file && it.err) return label(it) + ' has a problem. Remove it.';
      }
      return '';
    };
    tapeApi.blocked = function () {
      if (!tapeOn) return '';
      var inc = included();
      if (!items.length) return '';
      if (!inc.length) return 'include at least one answer.';
      for (var k = 0; k < items.length; k++) {
        var it = items[k]; if (!it.included) continue;
        var st = status(it);
        if (!it.id) return label(it) + ' has not finished uploading.';
        if (it.st === 'sending' || it.st === 'paused' || st === 'uploading') return label(it) + ' is still uploading.';
        if (st === 'queued') return label(it) + ' is queued for processing.';
        if (st === 'processing') return label(it) + ' is still processing.';
        if (st === 'failed') return label(it) + ' failed to process. Retry it or leave it out.';
        if (st !== 'ready') return label(it) + '’s status is not known yet.';
      }
      return '';
    };
    tapeApi.ready = function () { return tapeOn && items.length > 0 && !tapeApi.blocked() && included().length > 0; };
    tapeApi.chip = function () {
      if (!items.length) return null;
      var inc = included(), rdy = inc.filter(function (i) { return status(i) === 'ready' && i.st === 'idle'; }).length;
      var bad = items.some(function (i) { return status(i) === 'failed' || i.st === 'error'; });
      return { text: 'Tape: ' + rdy + ' of ' + inc.length + ' ready', cls: bad ? 'is-failed' : (rdy === inc.length && inc.length ? 'is-published' : 'is-draft') };
    };
    function payload() {
      return items.filter(function (i) { return i.id; }).map(function (i) { return { media_id: i.id, label: i.label.trim().slice(0, MAX_LABEL), included: !!i.included }; });
    }
    tapeApi.onSubmit = function (on) {
      if (!on) { clipsField.value = '[]'; return; }
      clipsField.value = JSON.stringify(payload());
      mediaInput.value = ''; /* a tape never also carries a single video */
      try { sessionStorage.setItem(BACKUP, JSON.stringify({ clips: payload(), series: ($('f-series') || {}).value || '' })); } catch (e) { /* private mode */ }
    };
    tapeApi.debugState = function () { return { items: items.map(function (i) { return { id: i.id, st: i.st, label: i.label, included: i.included, status: status(i) }; }), clips: payload() }; };
    window.__tape = tapeApi; /* read-only helper for evidence scripts; nothing in the page depends on it */

    /* ---- mode: one film or question tape ---- */
    var titleLab = $('lbl-title'), titleHint = $('hint-title-tape'), mediaBox = $('f-media_id'), clipsBox = $('f-clips'), seriesWrap = $('f-series-wrap'), seriesIn = $('f-series');
    function modeSay(t) { note(modeNote, t); }
    function applyMode() {
      mediaBox.hidden = tapeOn; clipsBox.hidden = !tapeOn;
      seriesWrap.hidden = !tapeOn && !(seriesIn && seriesIn.value);
      titleLab.textContent = tapeOn ? 'Question' : 'Title'; titleHint.hidden = !tapeOn;
      form.dataset.tape = tapeOn ? 'yes' : 'no';
      rFilm.checked = !tapeOn; rTape.checked = tapeOn;
      var nojs = $('tape-nojs'); if (nojs) nojs.hidden = true; box.hidden = false;
      layout(); updateGate();
    }
    function choose(on) {
      if (on === tapeOn) return;
      if (on) {
        if (uploadApi.sending()) { rFilm.checked = true; modeSay('The single video is still uploading. Wait for it to finish, or cancel it, before switching to a question tape.'); return; }
        var took = uploadApi.take && uploadApi.take();
        if (took === false) { rFilm.checked = true; modeSay('Finish or remove the single video first. A paused upload can’t move into a tape.'); return; }
        if (took) { items.push({ k: ++seq, id: took.id, media: took, file: null, label: '', included: true, st: 'idle', err: '', sent: 0, run: 0, fp: '' }); modeSay('The video you had became Answer 1.'); poll(); } else modeSay('');
        tapeOn = true;
      } else {
        if (items.length) { rTape.checked = true; modeSay('Remove all the answers first to go back to one film.'); return; }
        modeSay(''); tapeOn = false;
      }
      touch(); applyMode();
    }
    modeBox.hidden = false;
    rFilm.addEventListener('change', function () { if (rFilm.checked) choose(false); });
    rTape.addEventListener('change', function () { if (rTape.checked) choose(true); });
    if (seriesIn) seriesIn.addEventListener('input', function () { seriesWrap.hidden = false; });

    /* ---- start-up: answers from the server, or the copy kept when a save failed ---- */
    var initial = [], fromBackup = false;
    try { initial = JSON.parse($('clips-data').textContent) || []; } catch (e) { initial = []; }
    if (!initial.length && $('form-error')) {
      try { var bk = JSON.parse(sessionStorage.getItem(BACKUP) || 'null'); if (bk && bk.clips && bk.clips.length) { initial = bk.clips; fromBackup = true; if (seriesIn && !seriesIn.value) seriesIn.value = bk.series || ''; } } catch (e) { initial = []; }
    }
    if (!$('form-error')) { try { sessionStorage.removeItem(BACKUP); } catch (e) { /* private mode */ } }
    initial.forEach(function (c) {
      var id = c.media_id || (c.media && c.media.id) || '';
      if (!id) return;
      items.push({ k: ++seq, id: id, media: c.media || null, file: null, label: String(c.label || ''), included: c.included !== false, st: 'idle', err: '', sent: 0, run: 0, fp: '' });
      if (!fromBackup) savedIds[id] = 1;
    });
    if (fromBackup) { tapeOn = true; touch(); }
    items.forEach(function (it) {
      if (it.media) return;
      api('GET', UPLOADS + '/' + it.id).then(function (res) { if (res.ok && res.data) { it.media = res.data; render(it); poll(); } else { it.err = errTxt(res, 'Checking the answer'); it.st = 'error'; render(it); } });
    });
    applyMode(); poll();
  }

  /* ---- channel choices ----
     "Add or edit channels" opens in a new tab so this form, its photos and its upload stay put. When this tab gets
     attention again, the two channel menus are refreshed from the private list. Nothing else is touched, and the
     current choice is kept. This is not a user edit, so it never marks the form as changed. */
  var chSelects = ['f-channel', 'f-doorway_channel'].map($).filter(Boolean);
  if (chSelects.length && window.fetch) {
    var chBusy = false, chAt = 0;
    var chSig = function (sel) { return Array.prototype.filter.call(sel.options, function (o) { return o.value; }).map(function (o) { return o.value + '\n' + o.textContent; }).join('|'); };
    var chApply = function (sel, list) {
      var want = list.map(function (c) { return c.key + '\n' + c.label; }).join('|');
      if (want === chSig(sel)) return false;
      var cur = sel.value, old = Array.prototype.slice.call(sel.options), listed = {};
      list.forEach(function (c) { listed[c.key] = 1; });
      sel.textContent = '';
      old.forEach(function (o) { if (!o.value) sel.appendChild(o); }); /* the "Choose a channel" line */
      list.forEach(function (c) { var o = document.createElement('option'); o.value = c.key; o.textContent = c.label; sel.appendChild(o); });
      if (cur && !listed[cur]) old.forEach(function (o) { if (o.value === cur) sel.appendChild(o); }); /* never drop what is chosen */
      sel.value = cur;
      return true;
    };
    var chRefresh = function () {
      var now = Date.now();
      if (chBusy || now - chAt < 1000) return;
      chBusy = true; chAt = now;
      fetch('/admin/content/channels/options', { credentials: 'same-origin', cache: 'no-store', headers: { 'Accept': 'application/json' } })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) {
          if (!d || !Array.isArray(d.channels)) return;
          var list = d.channels.filter(function (c) { return c && c.key; }).sort(function (a, b) { return (a.number || 99) - (b.number || 99); });
          var changed = false;
          chSelects.forEach(function (sel) { if (chApply(sel, list)) changed = true; });
          var live = $('channels-live'); if (changed && live) live.textContent = 'Channel list updated.';
        })
        .catch(function () { /* offline or signed out: keep the menus as they are */ })
        .then(function () { chBusy = false; });
    };
    window.addEventListener('focus', chRefresh);
    document.addEventListener('visibilitychange', function () { if (!document.hidden) chRefresh(); });
  }

  var err = $('form-error'); if (err) err.focus();
})();
