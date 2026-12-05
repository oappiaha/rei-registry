/* The atlas: an interactive globe of the continents. Drag to turn, pinch/scroll or +/− to
   zoom, reset to return. Markers represent explicitly shared claimed units at city centres.
   Land: /static/geo/land-110m.json — Natural Earth 1:110m land (public domain) via world-atlas 2.0.2,
   pre-decoded to [lon, lat] rings (see static/geo/ATTRIBUTION.txt).
   Orthographic projection on a 2D canvas, no library. Rings are spherical (they may cross the
   antimeridian or circle a pole), so edges are densified along great circles, clipped at the
   horizon with arcs of the limb, and filled even-odd with a correction when the point behind the
   globe lies on land. */
(() => {
  'use strict';
  const stage = document.querySelector('[data-atlas-stage]');
  if (!stage) return;
  const canvas = stage.querySelector('canvas');
  const ctx = canvas.getContext && canvas.getContext('2d');
  if (!ctx) return;
  const motion = window.reiMotion;
  const reduced = () => (motion ? motion.reduced() : matchMedia('(prefers-reduced-motion: reduce)').matches);
  const RAD = Math.PI / 180;
  const HOME = {lam: -74, phi: 30, zoom: 1};
  const ZMIN = 0.85, ZMAX = 2048;
  const view = {...HOME};
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  const status = document.querySelector('[data-atlas-status]');

  /* ---------- geometry, prepared once ---------- */
  const unit = (lon, lat) => [Math.cos(lat * RAD) * Math.cos(lon * RAD), Math.cos(lat * RAD) * Math.sin(lon * RAD), Math.sin(lat * RAD)];
  const markers = [...stage.querySelectorAll('[data-atlas-marker]')];
  // Group exact locations first; display clusters never change public coordinates.
  const groups = new Map();
  markers.forEach(button => {
    const key = `${button.dataset.lon},${button.dataset.lat}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(button);
  });
  const markerLabels = new Map(markers.map(button => [button, button.getAttribute('aria-label')]));
  const displayFor = new Map(), displayMembers = new Map();
  const anchorFor = button => displayFor.get(button) || button;
  const pageGroup = button => {
    const members = displayMembers.get(anchorFor(button));
    return members && members.length > 1 ? members : groups.get(`${button.dataset.lon},${button.dataset.lat}`);
  };
  const sample = stage.querySelector('#atlas-sample');
  const cityPager = sample.querySelector('[data-sample-pager]');
  const picker = sample.querySelector('[data-sample-picker]');
  const zoomGroup = sample.querySelector('[data-sample-zoom]');
  let pickerMembers = [];
  let selected = null;
  let hoverTimer = 0, hoverOpen = false;
  const cancelHoverClose = () => clearTimeout(hoverTimer);
  const scheduleHoverClose = () => {
    cancelHoverClose();
    if (hoverOpen) hoverTimer = setTimeout(() => closeSample(), 150);
  };
  function closeSample(restoreFocus = false) {
    cancelHoverClose();
    hoverOpen = false;
    if (!sample.hidden) redraw();
    sample.hidden = true;
    if (selected) {
      const anchor = anchorFor(selected);
      anchor.setAttribute('aria-expanded', 'false');
      if (restoreFocus) (anchor.hidden ? canvas : anchor).focus();
    }
    selected = null;
  }
  function showSample(button, hovering = false) {
    cancelHoverClose();
    if (selected === button) return;
    // Keep the open panel mounted while paging so its buttons/select retain
    // keyboard focus and a native mobile picker is not dismissed mid-change.
    if (selected) anchorFor(selected).setAttribute('aria-expanded', 'false');
    selected = button; hoverOpen = hovering;
    anchorFor(button).setAttribute('aria-expanded', 'true');
    const photo = sample.querySelector('[data-sample-photo]');
    photo.src = button.dataset.photo;
    photo.alt = `${button.dataset.name} ${button.dataset.style}`;
    sample.querySelector('[data-sample-city]').textContent = `lives in ${button.dataset.city}`;
    sample.querySelector('[data-sample-name]').textContent = `Rei's “${button.dataset.name}” ${button.dataset.style}`;
    updatePager();
    sample.hidden = false;
    redraw();
    status.textContent = `${photo.alt}, lives in ${button.dataset.city}.`;
  }
  function updatePager() {
    if (!selected) return;
    const group = pageGroup(selected);
    const city = group.every(button => button.dataset.city === selected.dataset.city) ? selected.dataset.city : 'this area';
    cityPager.hidden = group.length < 2;
    cityPager.setAttribute('aria-label', `Rei's in ${city}`);
    if (group.length !== pickerMembers.length || group.some((member, i) => member !== pickerMembers[i])) {
      picker.replaceChildren(...group.map((member, i) => {
        const option = document.createElement('option');
        option.value = String(i);
        option.textContent = `${i + 1}. ${member.dataset.name} · ${member.dataset.style} · ${member.dataset.city}`;
        return option;
      }));
      pickerMembers = [...group];
    }
    picker.value = String(group.indexOf(selected));
    picker.setAttribute('aria-label', `Choose a Rei, ${group.indexOf(selected) + 1} of ${group.length}`);
    sample.querySelector('[data-sample-count]').textContent = `${group.indexOf(selected) + 1} / ${group.length} ⌄`;
    zoomGroup.hidden = new Set(group.map(member => `${member.dataset.lon},${member.dataset.lat}`)).size < 2 || view.zoom >= ZMAX;
    sample.querySelector('[data-sample-prev]').setAttribute('aria-label', `previous Rei in ${city}`);
    sample.querySelector('[data-sample-next]').setAttribute('aria-label', `next Rei in ${city}`);
  }
  markers.forEach(button => {
    button.addEventListener('pointerenter', ev => {
      if (ev.pointerType !== 'mouse') return;
      showSample(selected && anchorFor(selected) === button ? selected : button, true);
    });
    button.addEventListener('pointerleave', scheduleHoverClose);
    button.addEventListener('click', () => {
      // Clicking a hovered bag pins the card so its pager is easy to reach.
      if (selected && anchorFor(selected) === button) {
        if (hoverOpen) { hoverOpen = false; cancelHoverClose(); return; }
        closeSample(); return;
      }
      showSample(button);
    });
  });
  function stepCity(direction) {
    if (!selected) return;
    const group = pageGroup(selected);
    const index = (group.indexOf(selected) + direction + group.length) % group.length;
    showSample(group[index]);
  }
  picker.addEventListener('change', () => {
    const member = pickerMembers[Number(picker.value)];
    if (member) showSample(member);
  });
  zoomGroup.addEventListener('click', () => {
    if (!selected) return;
    const group = pageGroup(selected);
    const points = [...new Map(group.map(member => [`${member.dataset.lon},${member.dataset.lat}`,
      unit(Number(member.dataset.lon), Number(member.dataset.lat))])).values()];
    const centre = points.reduce((v, p) => v.map((n, i) => n + p[i]), [0, 0, 0]);
    const length = Math.hypot(...centre);
    if (!length) return;
    const normal = centre.map(n => n / length);
    const angle = Math.max(...points.map(p => Math.acos(clamp(p.reduce((sum, n, i) => sum + n * normal[i], 0), -1, 1))), 0.0001);
    const zoom = clamp(Math.max(view.zoom * 2, Math.min(W, H) * 0.25 / (R * angle)), ZMIN, ZMAX);
    closeSample();
    goTo({lam: Math.atan2(normal[1], normal[0]) / RAD, phi: Math.asin(normal[2]) / RAD, zoom}, 'Zoomed into these cities.');
    canvas.focus({preventScroll: true});
  });
  sample.querySelector('[data-sample-prev]').addEventListener('click', () => stepCity(-1));
  sample.querySelector('[data-sample-next]').addEventListener('click', () => stepCity(1));
  sample.addEventListener('pointerenter', cancelHoverClose);
  sample.addEventListener('pointerleave', scheduleHoverClose);
  sample.addEventListener('focusin', cancelHoverClose);
  sample.addEventListener('focusout', scheduleHoverClose);
  sample.querySelector('[data-sample-close]').addEventListener('click', () => closeSample(true));
  document.addEventListener('keydown', ev => {
    if (ev.key === 'Escape' && selected) { ev.preventDefault(); closeSample(true); }
  });
  // Reference point known to be open ocean (Point Nemo): "inside" means separated from it.
  const NEMO = unit(-123.39, -48.88);
  const basis = (() => {
    const p = NEMO;
    const a = Math.abs(p[2]) < 0.9 ? [0, 0, 1] : [1, 0, 0];
    let e1 = [a[1] * p[2] - a[2] * p[1], a[2] * p[0] - a[0] * p[2], a[0] * p[1] - a[1] * p[0]];
    const l = Math.hypot(...e1); e1 = e1.map((v) => v / l);
    const e2 = [p[1] * e1[2] - p[2] * e1[1], p[2] * e1[0] - p[0] * e1[2], p[0] * e1[1] - p[1] * e1[0]];
    return {e1, e2, p};
  })();
  // Stereographic projection from Point Nemo: a plane in which ring containment is ordinary 2D.
  const stereo = (v) => {
    const z = v[0] * basis.p[0] + v[1] * basis.p[1] + v[2] * basis.p[2];
    const k = 1 / Math.max(1e-9, 1 - z);
    return [(v[0] * basis.e1[0] + v[1] * basis.e1[1] + v[2] * basis.e1[2]) * k, (v[0] * basis.e2[0] + v[1] * basis.e2[1] + v[2] * basis.e2[2]) * k];
  };
  let land = []; // [{rings: [{xyz: Float64Array, st: Float64Array, n}]}]
  let region = null, regionLoading = false, regionFailedAt = 0;
  let worldCities = null, worldLoading = false, worldRetryAt = 0, worldFailures = 0;
  canvas.dataset.world = 'idle';
  const cityKey = name => name.normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{N}]/gu, '').replace(/^newyorkcity$/, 'newyork').replace(/^thebronx$/, 'bronx');
  function loadWorld() {
    if (worldCities || worldLoading || view.zoom < 2 || performance.now() < worldRetryAt) return;
    worldLoading = true;
    canvas.dataset.world = 'loading';
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8000);
    fetch('/static/geo/world-cities.json', {signal: controller.signal})
      .then(r => { if (!r.ok) throw new Error('cities'); return r.json(); })
      .then(json => {
        if (controller.signal.aborted || json.version !== 1 || !Array.isArray(json.cities)) throw new Error('cities');
        // Cache unit vectors and text widths; never do per-city trigonometry while dragging.
        const rows = json.cities.filter(row => Array.isArray(row) && typeof row[0] === 'string' && row[0].trim() && row[0].length <= 100 &&
          Number.isFinite(row[1]) && Math.abs(row[1]) <= 180 && Number.isFinite(row[2]) && Math.abs(row[2]) <= 90 && Number.isFinite(row[3]) && row[3] >= 0)
          .sort((a, b) => b[3] - a[3]);
        worldCities = new Map();
        for (const [name, lon, lat, population] of rows) {
          const cell = Math.min(35, Math.floor((lat + 90) / 5)) * 72 + Math.floor((lon + 180) / 5) % 72;
          if (!worldCities.has(cell)) worldCities.set(cell, []);
          worldCities.get(cell).push({name: name.trim(), key: cityKey(name), xyz: unit(lon, lat), population, width: null});
        }
        canvas.dataset.world = 'ready';
        redraw(); // A late response must never change the camera or undo reset.
      })
      .catch(() => {
        canvas.dataset.world = 'unavailable';
        const delay = Math.min(60000, 5000 * 2 ** Math.min(worldFailures++, 4));
        worldRetryAt = performance.now() + delay;
        setTimeout(redraw, delay); // Retry only if the current view still needs labels.
      })
      .finally(() => { clearTimeout(timeout); worldLoading = false; });
  }
  const nearNYC = () => Math.abs(view.lam + 74) < 10 && Math.abs(view.phi - 40.7) < 8;
  const prepareLocal = polys => polys.map(rings => {
    const points = rings.flat();
    return {
      bounds: [Math.min(...points.map(p => p[0])), Math.min(...points.map(p => p[1])), Math.max(...points.map(p => p[0])), Math.max(...points.map(p => p[1]))],
      rings: rings.map(ring => new Float64Array(ring.flatMap(p => unit(...p)))),
    };
  });
  function loadRegion() {
    if (region || regionLoading || (regionFailedAt && Date.now() - regionFailedAt < 30000) || view.zoom < 8 || !nearNYC()) return;
    regionLoading = true;
    canvas.dataset.detail = 'loading';
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8000);
    fetch('/static/geo/nyc-region.json', {signal: controller.signal})
      .then(r => { if (!r.ok) throw new Error('region'); return r.json(); })
      .then(json => {
        region = {...json, land: prepareLocal(json.land), coast: prepareLocal(json.coast), boroughs: prepareLocal(json.boroughs)};
        region.overview = Object.fromEntries(Object.entries(json.overview).map(([key, shapes]) => [key, prepareLocal(shapes)]));
        canvas.dataset.detail = 'ready';
        redraw(); // Preserve the current camera, including a reset during loading.
      })
      .catch(() => { regionFailedAt = Date.now(); canvas.dataset.detail = 'unavailable'; })
      .finally(() => { clearTimeout(timeout); regionLoading = false; });
  }
  function prepare(json) {
    const step = 2 * RAD;
    land = json.map((poly) => ({
      rings: poly.map((ring) => {
        const pts = [];
        for (let i = 0; i < ring.length; i++) {
          const a = unit(ring[i][0], ring[i][1]);
          const b = unit(ring[(i + 1) % ring.length][0], ring[(i + 1) % ring.length][1]);
          if (i === ring.length - 1 && ring[i][0] === ring[0][0] && ring[i][1] === ring[0][1]) break;
          pts.push(a);
          const ang = Math.acos(clamp(a[0] * b[0] + a[1] * b[1] + a[2] * b[2], -1, 1));
          const k = Math.ceil(ang / step);
          if (k > 1 && ang > 1e-9) {
            const s = Math.sin(ang);
            for (let j = 1; j < k; j++) {
              const t = j / k, wa = Math.sin((1 - t) * ang) / s, wb = Math.sin(t * ang) / s;
              pts.push([a[0] * wa + b[0] * wb, a[1] * wa + b[1] * wb, a[2] * wa + b[2] * wb]);
            }
          }
        }
        const xyz = new Float64Array(pts.length * 3), st = new Float64Array(pts.length * 2);
        pts.forEach((v, i) => { xyz.set(v, i * 3); st.set(stereo(v), i * 2); });
        return {xyz, st, n: pts.length};
      }),
    }));
  }
  function ringHolds(ring, q) {
    let inside = false;
    const st = ring.st, n = ring.n;
    for (let i = 0, j = n - 1; i < n; j = i++) {
      const xi = st[i * 2], yi = st[i * 2 + 1], xj = st[j * 2], yj = st[j * 2 + 1];
      if ((yi > q[1]) !== (yj > q[1]) && q[0] < ((xj - xi) * (q[1] - yi)) / (yj - yi) + xi) inside = !inside;
    }
    return inside;
  }

  /* ---------- drawing ---------- */
  let W = 0, H = 0, R = 0, dpr = 1;
  const markerBox = (x, y, half = 22) => [x - half, y - half, x + half, y + half];
  // Screen-space clustering: one compact count at a real city centre. Nearby
  // cities split naturally as the camera zooms. No displaced dots or tethers.
  // Group cities before projecting, then use spatial bins to avoid an all-pairs
  // scan for hundreds of units. Stable size order keeps the busiest anchor first.
  function placeMarkers(project) {
    const entries = [];
    groups.forEach(members => {
      const button = members[0], [x, y, front] = project(button);
      if (front && x >= 0 && x <= W && y >= 0 && y <= H) entries.push({button, members, x, y});
    });
    entries.sort((a, b) => b.members.length - a.members.length);
    const placed = [], bins = new Map(), distance = 48;
    const cell = (x, y) => `${x},${y}`;
    for (const entry of entries) {
      const bx = Math.floor(entry.x / distance), by = Math.floor(entry.y / distance);
      let nearest = null, best = Infinity;
      for (let dx = -1; dx <= 1; dx++) for (let dy = -1; dy <= 1; dy++) {
        for (const candidate of bins.get(cell(bx + dx, by + dy)) || []) {
          const x = Math.abs(entry.x - candidate.x), y = Math.abs(entry.y - candidate.y);
          if (x < distance && y < distance && x * x + y * y < best) {
            nearest = candidate; best = x * x + y * y;
          }
        }
      }
      if (nearest) nearest.members.push(...entry.members);
      else {
        const cluster = {...entry, members: [...entry.members]};
        placed.push(cluster);
        const key = cell(bx, by);
        if (!bins.has(key)) bins.set(key, []);
        bins.get(key).push(cluster);
      }
    }
    const focused = markers.includes(document.activeElement) ? document.activeElement : null;
    displayFor.clear(); displayMembers.clear();
    const visible = new Set(placed.map(entry => entry.button));
    markers.forEach(button => {
      // Do not temporarily hide a visible button: a redraw must preserve focus.
      button.hidden = !visible.has(button);
      if (button.hidden) button.setAttribute('aria-expanded', 'false');
    });
    for (const entry of placed) {
      const {button, members, x, y} = entry;
      members.forEach(member => displayFor.set(member, button));
      displayMembers.set(button, members);
      button.style.left = `${x}px`; button.style.top = `${y}px`;
      button.classList.toggle('is-cluster', members.length > 1);
      button.querySelector('span').textContent = members.length > 1 ? String(members.length) : '';
      const cities = [...new Set(members.map(m => m.dataset.city))];
      const place = cities.length === 1 ? cities[0] : `${button.dataset.city} area, ${cities.length} cities`;
      button.setAttribute('aria-label', members.length > 1 ? `${place}: ${members.length} Rei's. Browse bags` : markerLabels.get(button));
      button.setAttribute('aria-expanded', String(members.includes(selected)));
    }
    if (focused && focused.hidden) (displayFor.get(focused) || canvas).focus({preventScroll: true});
    updatePager();
    return placed;
  }
  function resize() {
    const w = Math.round(canvas.clientWidth || 320);
    dpr = Math.min(3, window.devicePixelRatio || 1);
    W = w;
    H = Math.round(canvas.clientHeight || w);
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(H * dpr);
    R = Math.min(W, H) * 0.40;
    draw();
  }
  function draw() {
    if (!W) return;
    loadRegion();
    loadWorld();
    const lam = view.lam * RAD, phi = view.phi * RAD;
    const c = [Math.cos(phi) * Math.cos(lam), Math.cos(phi) * Math.sin(lam), Math.sin(phi)];
    const e = [-Math.sin(lam), Math.cos(lam), 0];
    const nn = [-Math.sin(phi) * Math.cos(lam), -Math.sin(phi) * Math.sin(lam), Math.cos(phi)];
    const r = R * view.zoom, cx = W / 2, cy = H / 2;
    const rot = (P, i, out) => {
      const x = P[i * 3], y = P[i * 3 + 1], z = P[i * 3 + 2];
      out[0] = x * e[0] + y * e[1] + z * e[2];
      out[1] = x * nn[0] + y * nn[1] + z * nn[2];
      out[2] = x * c[0] + y * c[1] + z * c[2];
      return out;
    };
    const ang = (v) => Math.atan2(-v[1], v[0]);
    const sx = (v) => cx + r * v[0], sy = (v) => cy - r * v[1];
    const arcTo = (a1, a2) => {
      let d = a2 - a1;
      while (d > Math.PI) d -= 2 * Math.PI;
      while (d < -Math.PI) d += 2 * Math.PI;
      ctx.arc(cx, cy, r, a1, a1 + d, d < 0);
    };
    const cross = (a, b) => {
      const t = a[2] / (a[2] - b[2]);
      const x = a[0] + t * (b[0] - a[0]), y = a[1] + t * (b[1] - a[1]);
      const l = Math.hypot(x, y) || 1;
      return [x / l, y / l, 0];
    };
    const back = stereo(c.map((v) => -v)); // the point straight behind the globe

    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    ctx.save();
    ctx.fillStyle = '#fff';
    const fullScreen = r >= Math.hypot(W, H) / 2;
    if (fullScreen) ctx.fillRect(0, 0, W, H);
    else {
      ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI * 2);
      ctx.fill(); ctx.clip();
    }
    const rect = canvas.getBoundingClientRect();
    const localOnly = region && view.zoom >= 24 && nearNYC() &&
      [[rect.left, rect.top], [rect.right, rect.top], [rect.right, rect.bottom], [rect.left, rect.bottom]].every(point => {
        const p = unproject(point), b = region.bounds;
        return p && p[0] > b[0] + 0.02 && p[0] < b[2] - 0.02 && p[1] > b[1] + 0.02 && p[1] < b[3] - 0.02;
      });

    if (!localOnly) {
    // graticule, every 30°
    ctx.beginPath();
    const A = [0, 0, 0], B = [0, 0, 0];
    const line = (fn) => {
      let prev = null;
      for (let t = 0; t <= 120; t++) {
        const [lon, lat] = fn(t / 120);
        const u = unit(lon, lat);
        const v = rot(u, 0, prev === A ? B : A);
        if (prev && prev[2] > 0 && v[2] > 0) { ctx.moveTo(sx(prev), sy(prev)); ctx.lineTo(sx(v), sy(v)); }
        prev = v;
      }
    };
    for (let lat = -60; lat <= 60; lat += 30) line((t) => [-180 + t * 360, lat]);
    for (let lon = -180; lon < 180; lon += 30) line((t) => [lon, -90 + t * 180]);
    ctx.strokeStyle = '#ececec';
    ctx.lineWidth = 0.5;
    ctx.stroke();

    // land
    ctx.fillStyle = '#f1f1f1';
    const a = [0, 0, 0], b = [0, 0, 0];
    for (const poly of land) {
      ctx.beginPath();
      let behind = false, drew = false;
      for (const ring of poly.rings) {
        let visible = false;
        for (let i = 0; i < ring.n && !visible; i++) if (rot(ring.xyz, i, a)[2] > 0) visible = true;
        if (!visible) continue;
        drew = true;
        if (ringHolds(ring, back)) behind = !behind;
        rot(ring.xyz, 0, a);
        if (a[2] >= 0) ctx.moveTo(sx(a), sy(a));
        else { const t = ang(a); ctx.moveTo(cx + r * Math.cos(t), cy + r * Math.sin(t)); }
        for (let k = 1; k <= ring.n; k++) {
          rot(ring.xyz, k % ring.n, b);
          if (a[2] >= 0 && b[2] >= 0) ctx.lineTo(sx(b), sy(b));
          else if (a[2] >= 0) { const m = cross(a, b); ctx.lineTo(sx(m), sy(m)); arcTo(ang(m), ang(b)); }
          else if (b[2] >= 0) { const m = cross(a, b); arcTo(ang(a), ang(m)); ctx.lineTo(sx(b), sy(b)); }
          else arcTo(ang(a), ang(b));
          a[0] = b[0]; a[1] = b[1]; a[2] = b[2];
        }
        ctx.closePath();
      }
      if (!drew) continue;
      if (behind) { ctx.moveTo(cx + r, cy); ctx.arc(cx, cy, r, 0, Math.PI * 2); ctx.closePath(); }
      ctx.fill('evenodd');
    }
    }
    // Reserve visible UI and the full 44px marker targets before placing world labels.
    const worldOccupied = [], worldNames = [], usedNames = new Set();
    for (const el of stage.querySelectorAll('.atlas-controls, .atlas-label, .atlas-attribution, #atlas-sample:not([hidden])')) {
      const b = el.getBoundingClientRect();
      worldOccupied.push([b.left - rect.left - 8, b.top - rect.top - 8, b.right - rect.left + 8, b.bottom - rect.top + 8]);
    }
    const placedMarkers = placeMarkers(button => {
      const p = rot(unit(Number(button.dataset.lon), Number(button.dataset.lat)), 0, []);
      return [sx(p), sy(p), p[2] > 0];
    });
    for (const {button, x, y} of placedMarkers) {
      worldOccupied.push([x - 26, y - 26, x + 26, y + 26]);
      usedNames.add(cityKey(button.dataset.city));
    }
    // Detailed, self-hosted NYC coast. No tile service, tracking or location permission.
    const labelNames = [];
    if (region && view.zoom >= 24 && nearNYC()) {
      const project = (lon, lat) => { const p = rot(unit(lon, lat), 0, []); return [sx(p), sy(p)]; };
      const corners = box => [[box[0], box[1]], [box[2], box[1]], [box[2], box[3]], [box[0], box[3]]].map(p => project(...p));
      const path = points => { ctx.beginPath(); points.forEach((p, i) => i ? ctx.lineTo(...p) : ctx.moveTo(...p)); ctx.closePath(); };
      ctx.save();
      path(corners(region.bounds)); ctx.clip();
      ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, W, H);
      const visibleCorners = [[rect.left, rect.top], [rect.right, rect.top], [rect.right, rect.bottom], [rect.left, rect.bottom]].map(unproject);
      const windowBounds = visibleCorners.every(Boolean) ? [
        Math.min(...visibleCorners.map(p => p[0])) - 0.02, Math.min(...visibleCorners.map(p => p[1])) - 0.02,
        Math.max(...visibleCorners.map(p => p[0])) + 0.02, Math.max(...visibleCorners.map(p => p[1])) + 0.02,
      ] : region.bounds;
      const localPolygons = (polys, strokeOnly = false) => {
        ctx.beginPath();
        for (const poly of polys) {
          const bounds = poly.bounds;
          if (bounds[2] < windowBounds[0] || bounds[0] > windowBounds[2] || bounds[3] < windowBounds[1] || bounds[1] > windowBounds[3]) continue;
          const box = corners(poly.bounds);
          if (box.every(p => p[0] < 0) || box.every(p => p[0] > W) || box.every(p => p[1] < 0) || box.every(p => p[1] > H)) continue;
          for (const ring of poly.rings) {
            for (let i = 0; i < ring.length / 3; i++) {
              const p = rot(ring, i, []);
              if (i) ctx.lineTo(sx(p), sy(p)); else ctx.moveTo(sx(p), sy(p));
            }
            if (!strokeOnly) ctx.closePath();
          }
        }
        if (strokeOnly) ctx.stroke(); else ctx.fill('evenodd');
      };
      ctx.fillStyle = '#f1f1f1'; ctx.strokeStyle = '#dedede'; ctx.lineWidth = 0.65;
      const detail = view.zoom < 500 ? region.overview : region;
      localPolygons(detail.land);
      localPolygons(detail.coast, true);
      if (view.zoom >= 100) { ctx.strokeStyle = '#d2d2d2'; localPolygons(detail.boroughs, true); }
      ctx.restore();

      if (view.zoom >= 70) {
        // Collision-tested labels keep close zoom useful without crowding the globe.
        const controls = stage.querySelector('.atlas-controls').getBoundingClientRect(), canvasRect = canvas.getBoundingClientRect();
        const occupied = [[controls.left - canvasRect.left - 8, 0, W, controls.bottom - canvasRect.top + 8]];
        placedMarkers.forEach(({x, y}) => occupied.push(markerBox(x, y, 26)));
        for (const label of region.labels) {
          if (label.level === 2 && view.zoom < 460) continue;
          const [x, py] = project(label.lon, label.lat);
          if (x < 20 || x > W - 65 || py < 40 || py > H - 65) continue;
          ctx.font = `${label.level === 1 ? '500 12' : '11'}px Arial, sans-serif`;
          const words = label.name.replace(/-/g, ' · ').split(' '), lines = [''];
          for (const word of words) {
            const last = lines.length - 1, next = (lines[last] + ' ' + word).trim();
            if (ctx.measureText(next).width > 135 && lines[last]) lines.push(word); else lines[last] = next;
          }
          const width = Math.max(...lines.map(t => ctx.measureText(t).width));
          let box, y, labelX;
          // Individual bag targets can occupy the first label slot. Keep the
          // borough name nearby by trying compact alternatives around them.
          const reach = width / 2 + 32;
          const slots = [0, reach, -reach].flatMap(dx => [18, 34, -24, 50, -40, 66, -56].map(dy => [dx, dy]));
          for (const [dx, offset] of slots) {
            y = py + offset;
            labelX = x + dx;
            const candidate = [labelX - width / 2 - 5, y - 9, labelX + width / 2 + 5, y + lines.length * 14 - 2];
            if (candidate[0] < 8 || candidate[2] > W - 8 || candidate[1] < 55 || candidate[3] > H - 55 || occupied.some(b => candidate[0] < b[2] && candidate[2] > b[0] && candidate[1] < b[3] && candidate[3] > b[1])) continue;
            box = candidate; break;
          }
          if (!box) continue;
          occupied.push(box); labelNames.push(label.name);
          worldOccupied.push(box); usedNames.add(cityKey(label.name));
          ctx.textAlign = 'center'; ctx.textBaseline = 'middle'; ctx.lineWidth = 3; ctx.strokeStyle = '#fff'; ctx.fillStyle = '#333';
          lines.forEach((t, i) => { ctx.strokeText(t, labelX, y + i * 14); ctx.fillText(t, labelX, y + i * 14); });
        }
      }
    }
    canvas.dataset.labels = JSON.stringify(labelNames);
    canvas.dataset.worldCandidates = '0';
    if (worldCities && view.zoom >= 2) {
      const limit = Math.min(36, Math.max(8, Math.floor(W * H / 24000)));
      const minimumPopulation = view.zoom >= 128 ? 0 : 1000000 * (2 / view.zoom) ** 2;
      // The viewport sits inside this spherical cap. Query only intersecting 5°
      // cells, wrapping longitude at the dateline and including all longitudes
      // when the cap reaches a pole. Deep zoom never scans the entire catalogue.
      const angle = Math.asin(Math.min(1, Math.hypot(W, H) / (2 * r))) / RAD;
      const longitude = Math.abs(view.phi) + angle >= 90 ? 180 : Math.asin(Math.min(1, Math.sin(angle * RAD) / Math.cos(phi))) / RAD;
      const south = Math.max(0, Math.floor((view.phi - angle + 90) / 5));
      const north = Math.min(35, Math.floor((view.phi + angle + 90) / 5));
      const west = Math.floor((view.lam - longitude + 180) / 5);
      const east = Math.min(west + 71, Math.floor((view.lam + longitude + 180) / 5));
      const candidates = [];
      for (let y = south; y <= north; y++) for (let x = west; x <= east; x++) {
        for (const city of worldCities.get(y * 72 + (x % 72 + 72) % 72) || []) {
          if (city.population < minimumPopulation) break;
          candidates.push(city);
        }
      }
      candidates.sort((a, b) => b.population - a.population);
      canvas.dataset.worldCandidates = String(candidates.length);
      const p = [0, 0, 0];
      ctx.font = '11px Arial, sans-serif'; ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
      ctx.lineWidth = 3; ctx.strokeStyle = '#fff'; ctx.fillStyle = '#666';
      for (const city of candidates) {
        if (city.population < minimumPopulation || worldNames.length >= limit) break;
        rot(city.xyz, 0, p);
        const x = sx(p), py = sy(p);
        if (p[2] <= 0 || x < 8 || x > W - 8 || py < 55 || py > H - 75 || usedNames.has(city.key)) continue;
        if (city.width === null) city.width = ctx.measureText(city.name).width;
        if (city.width > Math.min(180, W / 2)) continue;
        for (const offset of [14, -14, 30]) {
          const y = py + offset, half = city.width / 2 + 8;
          const box = [x - half, y - 12, x + half, y + 12];
          if (box[0] < 8 || box[2] > W - 8 || box[1] < 55 || box[3] > H - 75 ||
            worldOccupied.some(b => box[0] < b[2] && box[2] > b[0] && box[1] < b[3] && box[3] > b[1])) continue;
          // At low zoom, keep the entire label inside the visible globe limb.
          if (!fullScreen && [box[0], box[2]].some(bx => [box[1], box[3]].some(by => (bx - cx) ** 2 + (by - cy) ** 2 > r * r))) continue;
          worldOccupied.push(box); usedNames.add(city.key); worldNames.push(city.name);
          ctx.strokeText(city.name, x, y); ctx.fillText(city.name, x, y);
          break;
        }
      }
    }
    canvas.dataset.worldLabels = JSON.stringify(worldNames);
    ctx.restore();
    if (!fullScreen) {
      ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI * 2);
      ctx.strokeStyle = '#0a0a0a'; ctx.lineWidth = 1; ctx.stroke();
    }
    const scale = stage.querySelector('[data-atlas-scale]');
    if (scale) {
      scale.hidden = view.zoom < 16;
      const km = 100 * 6371 / r, power = 10 ** Math.floor(Math.log10(km));
      const distance = [5, 2, 1].find(n => n * power <= km) * power;
      scale.style.width = `${distance * r / 6371}px`;
      scale.textContent = distance >= 1 ? `${distance} km` : `${Math.round(distance * 1000)} m`;
    }
    canvas.dataset.lam = view.lam.toFixed(6);
    canvas.dataset.phi = view.phi.toFixed(6);
    canvas.dataset.zoom = view.zoom.toFixed(2);
  }
  let frame = 0;
  const redraw = () => { if (!frame) frame = requestAnimationFrame(() => { frame = 0; draw(); }); };
  const wrapLon = (l) => ((((l + 180) % 360) + 360) % 360) - 180;
  const setView = (lam, phi, zoom) => {
    view.lam = wrapLon(lam);
    view.phi = clamp(phi, -85, 85);
    view.zoom = clamp(zoom, ZMIN, ZMAX);
    redraw();
  };

  /* ---------- easing to a target (reset, buttons) ---------- */
  let tween = 0, targetView = null;
  const stopTween = () => { cancelAnimationFrame(tween); targetView = null; };
  function goTo(target, say) {
    stopTween();
    targetView = target;
    if (status && say) status.textContent = say;
    if (reduced()) { setView(target.lam, target.phi, target.zoom); targetView = null; return; }
    const from = {...view};
    let dl = wrapLon(target.lam - from.lam);
    const t0 = performance.now(), dur = 420;
    const ease = (t) => 1 - Math.pow(1 - t, 4);
    const step = (now) => {
      const t = Math.min(1, (now - t0) / dur), k = ease(t);
      view.lam = wrapLon(from.lam + dl * k);
      view.phi = from.phi + (target.phi - from.phi) * k;
      view.zoom = from.zoom * Math.pow(target.zoom / from.zoom, k);
      draw();
      if (t < 1) tween = requestAnimationFrame(step);
      else { setView(target.lam, target.phi, target.zoom); targetView = null; }
    };
    tween = requestAnimationFrame(step);
  }

  /* ---------- input ---------- */
  const zoomBy = factor => {
    const next = {...(targetView || view)};
    goTo({...next, zoom: clamp(next.zoom * factor, ZMIN, ZMAX)}, factor > 1 ? 'zoomed in' : 'zoomed out');
  };
  function unproject(point) {
    const rect = canvas.getBoundingClientRect();
    const x = (point[0] - rect.left - W / 2) / (R * view.zoom);
    const y = -(point[1] - rect.top - H / 2) / (R * view.zoom);
    if (x * x + y * y > 1) return null;
    const z = Math.sqrt(1 - x * x - y * y), phi = view.phi * RAD;
    return [view.lam + Math.atan2(x, z * Math.cos(phi) - y * Math.sin(phi)) / RAD,
      Math.asin(clamp(z * Math.sin(phi) + y * Math.cos(phi), -1, 1)) / RAD];
  }
  function zoomAt(zoom, fromPoint, toPoint = fromPoint) {
    const anchor = unproject(fromPoint);
    setView(view.lam, view.phi, zoom);
    if (!anchor) return;
    // Two corrections keep the location under the cursor/fingers as the camera moves.
    for (let i = 0; i < 2; i++) {
      const after = unproject(toPoint);
      if (!after) break;
      setView(view.lam + wrapLon(anchor[0] - after[0]), view.phi + anchor[1] - after[1], view.zoom);
    }
  }
  const pointers = new Map();
  let pinch = 0, pinchCenter = null;
  const midpoint = (p, q) => [(p[0] + q[0]) / 2, (p[1] + q[1]) / 2];
  canvas.addEventListener('pointerdown', (ev) => {
    closeSample();
    stopTween();
    pointers.set(ev.pointerId, [ev.clientX, ev.clientY]);
    try { canvas.setPointerCapture(ev.pointerId); } catch (e) { /* ignore */ }
    canvas.classList.add('is-dragging');
    if (pointers.size === 2) { const [p, q] = [...pointers.values()]; pinch = Math.hypot(p[0] - q[0], p[1] - q[1]); pinchCenter = midpoint(p, q); }
  });
  canvas.addEventListener('pointermove', (ev) => {
    const last = pointers.get(ev.pointerId);
    if (!last) return;
    const now = [ev.clientX, ev.clientY];
    if (pointers.size >= 2) {
      pointers.set(ev.pointerId, now);
      const [p, q] = [...pointers.values()];
      const d = Math.hypot(p[0] - q[0], p[1] - q[1]);
      const center = midpoint(p, q);
      if (pinch > 0 && d > 0) zoomAt(view.zoom * (d / pinch), pinchCenter, center);
      pinch = d; pinchCenter = center;
      return;
    }
    const k = 180 / Math.PI / (R * view.zoom);
    setView(view.lam - (now[0] - last[0]) * k / Math.cos(view.phi * RAD), view.phi + (now[1] - last[1]) * k, view.zoom);
    pointers.set(ev.pointerId, now);
  });
  const lift = (ev) => {
    pointers.delete(ev.pointerId);
    if (pointers.size < 2) { pinch = 0; pinchCenter = null; }
    if (!pointers.size) canvas.classList.remove('is-dragging');
  };
  canvas.addEventListener('pointerup', lift);
  canvas.addEventListener('pointercancel', lift);
  canvas.addEventListener('lostpointercapture', lift);
  canvas.addEventListener('wheel', (ev) => {
    ev.preventDefault();
    stopTween();
    const delta = ev.deltaY * (ev.deltaMode === 1 ? 16 : ev.deltaMode === 2 ? H : 1);
    zoomAt(view.zoom * Math.exp(-delta * (ev.ctrlKey ? 0.01 : 0.0015)), [ev.clientX, ev.clientY]);
  }, {passive: false});
  canvas.addEventListener('keydown', (ev) => {
    if (ev.key.startsWith('Arrow')) stopTween();
    const turn = 10 / view.zoom;
    const keys = {
      ArrowLeft: () => setView(view.lam - turn, view.phi, view.zoom),
      ArrowRight: () => setView(view.lam + turn, view.phi, view.zoom),
      ArrowUp: () => setView(view.lam, view.phi + turn, view.zoom),
      ArrowDown: () => setView(view.lam, view.phi - turn, view.zoom),
      '+': () => zoomBy(1.6),
      '=': () => zoomBy(1.6),
      '-': () => zoomBy(1 / 1.6),
      '0': () => goTo(HOME, 'globe reset'),
      Home: () => goTo(HOME, 'globe reset'),
    };
    if (keys[ev.key]) { ev.preventDefault(); keys[ev.key](); }
  });
  stage.addEventListener('click', (ev) => {
    const b = ev.target.closest('button');
    if (!b) return;
    if (b.hasAttribute('data-atlas-next')) {
      const index = selected ? markers.indexOf(selected) : -1;
      const next = markers[(index + 1) % markers.length];
      if (next) {
        // Cycling also reaches dense cities and markers behind the globe.
        stopTween();
        setView(Number(next.dataset.lon), Number(next.dataset.lat), view.zoom);
        showSample(next);
      }
    }
    else if (b.dataset.atlasZoom === 'in') zoomBy(1.6);
    else if (b.dataset.atlasZoom === 'out') zoomBy(1 / 1.6);
    else if (b.hasAttribute('data-atlas-nyc')) {
      closeSample();
      const zoom = Math.min(W * 0.85 / (R * RAD * Math.cos(40.7 * RAD) * 0.85), H * 0.75 / (R * RAD * 0.65));
      goTo({lam: -74.02, phi: 40.70, zoom: clamp(zoom, ZMIN, ZMAX)}, 'New York City. Zoom in to explore boroughs and neighborhoods.');
    }
    else if (b.hasAttribute('data-atlas-reset')) { closeSample(); goTo(HOME, 'globe reset'); }
  });

  document.querySelectorAll('[data-atlas-js]').forEach((el) => { el.hidden = false; });
  resize();
  if (window.ResizeObserver) new ResizeObserver(() => { if (Math.round(canvas.clientWidth) !== W || Math.round(canvas.clientHeight) !== H) resize(); }).observe(canvas);
  else addEventListener('resize', resize);
  fetch('/static/geo/land-110m.json')
    .then((r) => { if (!r.ok) throw new Error('land'); return r.json(); })
    .then((json) => { prepare(json); canvas.dataset.land = String(land.length); draw(); })
    .catch(() => { canvas.dataset.land = 'unavailable'; });
})();
