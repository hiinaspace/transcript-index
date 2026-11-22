'use strict';
// tix viewer. Three canvases: the overview strip (whole indexed range, wheel zooms, drag pans),
// the header chart (stacked threads, parked band, tokens, axis) and the rows. The rows canvas is
// only as tall as the viewport and sticks under the header; the page itself scrolls, and the rows
// are drawn for the scroll offset. Every canvas keeps a bitmap of what the server last sent; while
// the view moves (wheel, drag, keys) that bitmap is scaled and shifted into place and the data is
// fetched again once the gesture has settled.
const TZ = 'America/Denver';
const css = getComputedStyle(document.documentElement);
const cv = id => css.getPropertyValue('--' + id).trim();
const STATES = ['inference', 'tool', 'subagent', 'wait_background', 'wait_s', 'park', 'wait_other', 'harness'];
const COL = Object.fromEntries(STATES.map(s => [s, cv(s)]));
const LAYER = ['inference', 'tool', 'wait_background', 'wait_s'];
const LBL = {inference: 'model working', tool: 'tool / compute', subagent: 'waiting on subagent',
  wait_background: 'background job', wait_s: 'waiting on S', park: 'parked on S (30 min+)',
  wait_other: 'other wait', harness: 'harness'};
const THIN = new Set(['wait_s', 'wait_other', 'harness', 'park']);   // drawn as a thin band mid-row
const ALPHA = {park: 0.55, harness: 0.8};
const DIM = 0.32;
const PAD = 16, LW = 300, RH = 24, SRH = 18, PH = 28, GAP = 8;
const OVH = 46;
const CH = 66, PKH = 12, TKH = 12, AY = CH + PKH + TKH + 6, HH = AY + 38;
const MIN_SPAN = 20, MAX_SPAN = 3 * 366 * 86400;
const SETTLE_MS = 220;     // refetch this long after the last view change
const MAX_CACHE_W = 6000;  // css px of a cached bitmap
const LVL_TXT = ['under 0.15', '0.15 to 0.5', '0.5 to 1.5', '1.5 or more'];
const BAR_H = [5, 8, 12, 16];   // coarse bar height per intensity level

const $ = id => document.getElementById(id);
const ov = $('ov'), head = $('head'), body = $('c'), tip = $('tip'), top_ = $('top');
let W = 1200, PW = 900, DPR = 1, rowsH = 400;

// ---------------------------------------------------------------- time helpers (America/Denver)
// Numeric parts only: month and weekday names come from our own tables, never from the locale
// (en-GB spells September "Sept").
const dtf = new Intl.DateTimeFormat('en-GB', {timeZone: TZ, day: 'numeric', month: 'numeric',
  year: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23'});
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const WDN = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
// Intl is slow (tens of microseconds a call, more in Firefox) and the axis asks for the same
// instants every frame, so results are memoized per whole second. Callers treat them as read-only.
const partsMemo = new Map();
function parts(ep) {
  const key = Math.floor(ep);
  let o = partsMemo.get(key);
  if (o) return o;
  o = {};
  for (const p of dtf.formatToParts(new Date(key * 1000))) o[p.type] = p.value;
  o.mi = +o.month - 1; o.d = +o.day; o.y = +o.year; o.h = +o.hour; o.mn = +o.minute;
  o.month = MON[o.mi]; o.weekday = WDN[new Date(Date.UTC(o.y, o.mi, o.d)).getUTCDay()];
  if (partsMemo.size > 20000) partsMemo.clear();
  partsMemo.set(key, o);
  return o;
}
const offAt = ep => { const o = parts(ep); return Date.UTC(o.y, o.mi, o.d, o.h, o.mn, +o.second) / 1000 - Math.floor(ep); };
// epoch of local midnight at the start of calendar day (y, m0, d)
function localMidnight(y, m0, d) {
  const g = Date.UTC(y, m0, d) / 1000; let e = g - offAt(g); e = g - offAt(e); return e;
}
function dayStart(ep) { const o = parts(ep); return localMidnight(o.y, o.mi, o.d); }
function addDays(ep, n) { const o = parts(ep + 3 * 3600); return localMidnight(o.y, o.mi, o.d + n); }
const p2 = n => String(n).padStart(2, '0');
const dayKey = ep => { const o = parts(ep + 1); return `${o.y}-${p2(o.mi + 1)}-${p2(o.d)}`; };
function dayFromKey(k) { const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(k || ''); return m ? localMidnight(+m[1], +m[2] - 1, +m[3]) : null; }
const fmtD = s => { s = Math.round(s); if (s < 60) return s + 's'; if (s < 3600) return Math.floor(s / 60) + 'm ' + (s % 60) + 's'; const h = Math.floor(s / 3600); return h + 'h ' + Math.round((s % 3600) / 60) + 'm'; };
const fmtH = s => (s / 3600).toFixed(1) + 'h';
const fmtW = s => s < 360 ? Math.max(1, Math.round(s / 60)) + 'm' : fmtH(s);
const fmtT = (ep, secs) => { const o = parts(ep); return `${o.weekday} ${o.d} ${o.month} ${o.hour}:${o.minute}` + (secs ? ':' + o.second : ''); };
const fmtN = n => n >= 1e9 ? (n / 1e9).toFixed(1) + 'B' : n >= 1e6 ? (n / 1e6).toFixed(1) + 'M' : n >= 1e3 ? (n / 1e3).toFixed(0) + 'k' : String(Math.round(n));

// ---------------------------------------------------------------- state and URL hash
const S = {t0: 0, t1: 0, text: '', expanded: new Set(), collapsed: new Set(), meta: null,
  lod: null, sel: null, sortSel: false, metric: 'wall'};
let fetched = null;   // {key, v0, v1, f0, f1, level, sel, rows, bins, kids, ms}
let ovData = null;    // {key, bins}: the whole indexed range, miniature
let seq = 0, ovSeq = 0, aborter = null, loadTimer = null, hashTimer = null, filterTimer = null;
const stat = $('status');

function readHash() {
  const H = new URLSearchParams(location.hash.slice(1));
  const r = H.get('range');
  if (H.get('t0') && H.get('t1')) { S.t0 = +H.get('t0'); S.t1 = +H.get('t1'); }
  else if (r) setRange(r);
  S.text = H.get('f') || '';
  S.expanded = new Set((H.get('x') || '').split(',').filter(Boolean));
  S.collapsed = new Set((H.get('c') || '').split(',').filter(Boolean));
  S.lod = ['coarse', 'medium', 'fine'].includes(H.get('lod')) ? H.get('lod') : null;
  const s0 = +H.get('s0'), s1 = +H.get('s1');
  S.sel = H.get('s0') && H.get('s1') && s1 > s0 ? [s0, s1] : null;
  const so = H.get('sort');
  S.sortSel = !!S.sel && (so === 'wall' || so === 'agent');
  if (so === 'wall' || so === 'agent') S.metric = so;
  if (!(S.t1 > S.t0)) setRange('7d');
  $('filter').value = S.text;
}
function writeHash() {
  const H = new URLSearchParams();
  H.set('t0', Math.round(S.t0)); H.set('t1', Math.round(S.t1));
  if (S.text) H.set('f', S.text);
  if (S.lod) H.set('lod', S.lod);
  if (S.sel) { H.set('s0', Math.round(S.sel[0])); H.set('s1', Math.round(S.sel[1])); if (S.sortSel) H.set('sort', S.metric); }
  if (S.expanded.size) H.set('x', [...S.expanded].join(','));
  if (S.collapsed.size) H.set('c', [...S.collapsed].join(','));
  history.replaceState(null, '', '#' + H.toString());
}
const saveHash = () => { clearTimeout(hashTimer); hashTimer = setTimeout(writeHash, 200); };

function setRange(r) {
  const now = Date.now() / 1000;
  const m = /^(\d+)d$/.exec(r);
  if (m) { S.t1 = now; S.t0 = now - 86400 * +m[1]; }
  else if (r === 'all' && S.meta) { S.t0 = S.meta.min - 600; S.t1 = S.meta.max + 600; }
  else { S.t1 = now; S.t0 = now - 7 * 86400; }
}
function parseFilter(text) {
  const f = {}; const words = [];
  for (const w of text.trim().split(/\s+/)) {
    const m = /^svc:([a-z0-9,\-]+)$/.exec(w);
    if (m) f.service = m[1]; else if (w) words.push(w);
  }
  const rest = words.join(' ');
  if (rest) {
    const hit = S.meta && S.meta.projects.find(p => p.name.toLowerCase() === rest.toLowerCase());
    if (hit) f.project = hit.name; else f.q = rest;
  }
  return f;
}
const filterQS = () => { const f = parseFilter(S.text); return Object.entries(f).map(([k, v]) => `&${k}=${encodeURIComponent(v)}`).join(''); };
// the selection goes to the server only while sorting by it (the server then adds sw / sa to rows)
const selQS = () => S.sel && S.sortSel ? `&s0=${S.sel[0].toFixed(1)}&s1=${S.sel[1].toFixed(1)}` : '';
const lodQS = () => S.lod ? `&lod=${S.lod}` : '';

// ---------------------------------------------------------------- data loading
const LADDER = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400];
function scheduleLoad(delay = SETTLE_MS) { clearTimeout(loadTimer); loadTimer = setTimeout(load, delay); }
const MAX_WIDTH = 4000;   // the server's limit on the sampling width
const get = async (u, sig) => { const r = await fetch(u, {signal: sig}); const j = await r.json(); if (!r.ok) throw new Error(j.error || 'request failed'); return j; };

async function load() {
  const span = S.t1 - S.t0;
  const fq = filterQS() + lodQS() + selQS();
  const key = fq + '|' + [...S.expanded].sort().join(',') + '|' + Math.round(PW);
  // Every load invalidates what is in flight; a response is installed only if it is still the
  // newest request. Summaries are for the visible window, so any change of view refetches.
  const me = ++seq;
  if (aborter) aborter.abort();
  aborter = null;
  if (fetched && fetched.key === key && fetched.v0 === S.t0 && fetched.v1 === S.t1) { setStatus(); return; }
  const f0 = S.t0 - span * 0.25, f1 = S.t1 + span * 0.25, fs = f1 - f0;   // padding is for drawing only
  const px = Math.max(200, Math.min(MAX_WIDTH, Math.round(PW * 1.5)));
  const want = fs / Math.max(50, px / 3);
  const bin = LADDER.find(b => b >= want) || Math.ceil(want / 86400) * 86400;
  const b0 = Math.floor(f0 / bin) * bin;
  const n = Math.min(2000, Math.ceil((f1 - b0) / bin));
  aborter = new AbortController();
  const sig = aborter.signal;
  stat.className = ''; stat.textContent = 'loading…';
  const started = performance.now();
  const win = `t0=${f0.toFixed(1)}&t1=${f1.toFixed(1)}&v0=${S.t0.toFixed(1)}&v1=${S.t1.toFixed(1)}&width=${px}`;
  try {
    const [bins, rows] = await Promise.all([
      get(`/api/bins?t0=${b0}&t1=${b0 + n * bin}&n=${n}${filterQS()}`, sig),
      get(`/api/rows?${win}${fq}`, sig)]);
    if (me !== seq) return;            // a newer request superseded this one
    // expanded rows: only roots on screen, at most 50 per request; a failure here keeps rows and bins
    const kids = {};
    let kidsErr = null;
    if (rows.level !== 'coarse') {
      const shown = new Set(rows.projects.flatMap(p => p.rows.map(x => x.sid)));
      const roots = [...S.expanded].filter(x => shown.has(x));
      for (let i = 0; i < roots.length; i += 50) {
        try {
          const k = await get(`/api/children?roots=${encodeURIComponent(roots.slice(i, i + 50).join(','))}&${win}${lodQS()}${selQS()}`, sig);
          Object.assign(kids, k.children);
        } catch (e) { if (e.name === 'AbortError') throw e; kidsErr = e.message; }
      }
    }
    if (me !== seq) return;
    fetched = {key, v0: S.t0, v1: S.t1, f0, f1, level: rows.level, sel: S.sel && S.sortSel ? S.sel.slice() : null,
      bins, rows, kids, ms: Math.round(performance.now() - started)};
    prepare();
    setStatus(); caches.rows = caches.head = true; layoutRows(); redraw('ohr');
    if (kidsErr) { stat.className = 'err'; stat.textContent = 'subagents: ' + kidsErr; }
  } catch (e) {
    if (e.name === 'AbortError' || me !== seq) return;
    stat.className = 'err'; stat.textContent = e.message;
  }
}
async function loadOverview() {
  if (!S.meta || S.meta.min == null) return;
  const me = ++ovSeq, [r0, r1] = ovRange();
  const key = filterQS();
  const n = Math.max(100, Math.min(1000, Math.round(PW / 2)));
  try {
    const bins = await get(`/api/bins?t0=${r0.toFixed(1)}&t1=${r1.toFixed(1)}&n=${n}&tokens=0${key}`);
    if (me !== ovSeq) return;
    ovData = {key, bins}; caches.ov = true; redraw('o');
  } catch (e) { /* the strip stays as it was */ }
}
function setStatus() {
  if (!fetched) return;
  const r = fetched.rows;
  stat.className = '';
  stat.textContent = `${r.threads} threads · ${r.level === 'coarse' ? 'rooms and projects' : r.mode === 'raw' ? 'raw states' : 'binned rows'} · ${fetched.ms} ms` +
    (r.more_projects ? ` · ${r.more_projects} smaller projects not shown` : '');
  const au = $('lod').firstChild;
  if (au) au.textContent = 'auto · ' + r.level;
}

// Row order depends on the selection only through sw / sa, which the server computes from every
// thread of the session tree (not from the drawn rectangles).
const metricKey = () => S.metric === 'wall' ? 'sw' : 'sa';
function prepare() {
  const r = fetched.rows;
  if (r.level === 'coarse') { r.rooms.forEach(m => { m.base = m.projects.slice(); }); r.baseRooms = r.rooms.slice(); }
  else { r.projects.forEach(p => { p.base = p.rows.slice(); }); r.baseProjects = r.projects.slice(); }
  applySort();
}
function applySort() {
  if (!fetched) return;
  const r = fetched.rows, sorted = !!fetched.sel, mk = metricKey();
  const by = (a, b) => (b[mk] || 0) - (a[mk] || 0);
  const dim = o => { o.dim = sorted && !(o[mk] > 0); };
  if (r.level === 'coarse') {
    r.rooms = r.baseRooms.slice();
    if (sorted) r.rooms.sort(by);
    for (const m of r.rooms) { m.projects = m.base.slice(); if (sorted) m.projects.sort(by); dim(m); m.projects.forEach(dim); }
  } else {
    r.projects = r.baseProjects.slice();
    if (sorted) r.projects.sort(by);
    for (const p of r.projects) {
      p.rows = sorted ? [...p.base.filter(x => !x.agg).sort(by), ...p.base.filter(x => x.agg)] : p.base.slice();
      dim(p); p.rows.forEach(dim);
    }
  }
}

// ---------------------------------------------------------------- canvas plumbing
const caches = {rows: true, head: true, ov: true};   // which bitmaps need rebuilding
const bm = {};                                        // the bitmaps: rows, head, ov -> {c, f0, kx, w}
function setup(c, w, h) {
  const bw = Math.round(w * DPR), bh = Math.round(h * DPR);
  if (c.width !== bw || c.height !== bh) { c.width = bw; c.height = bh; c.style.width = w + 'px'; c.style.height = h + 'px'; }
  const g = c.getContext('2d'); g.setTransform(DPR, 0, 0, DPR, 0, 0); return g;
}
function offscreen(name, w, h) {
  const o = bm[name] || (bm[name] = {c: document.createElement('canvas')});
  const bw = Math.round(w * DPR), bh = Math.round(h * DPR);
  if (o.c.width !== bw || o.c.height !== bh) { o.c.width = bw; o.c.height = bh; }
  const g = o.c.getContext('2d'); g.setTransform(DPR, 0, 0, DPR, 0, 0); g.clearRect(0, 0, w, h);
  o.w = w; o.h = h; return [o, g];
}
// Draw the part of bitmap `o` (time f0 at its x=0, kx css px per second) that lies in the view.
function blit(g, o, y, h, srcY = 0) {
  if (!o) return;
  const sw = (S.t1 - S.t0) * o.kx, sx = (S.t0 - o.f0) * o.kx;
  const a = Math.max(0, sx), b = Math.min(o.w, sx + sw);
  if (b <= a || sw <= 0) return;
  const dx = LW + (a - sx) / sw * PW, dw = (b - a) / sw * PW;
  g.drawImage(o.c, a * DPR, srcY * DPR, (b - a) * DPR, h * DPR, dx, y, dw, h);
}
const X = t => LW + (t - S.t0) / (S.t1 - S.t0) * PW;
const T = x => S.t0 + (x - LW) / PW * (S.t1 - S.t0);
const need = {o: false, h: false, r: false};
let raf = 0;
function redraw(which = 'ohr') {
  for (const k of which) need[k] = true;
  if (!raf) raf = requestAnimationFrame(() => { raf = 0; draw(); });
}
const widths = new Map();
function tw(g, s) {
  const k = g.font + '|' + s;
  let w = widths.get(k);
  if (w === undefined) { w = g.measureText(s).width; if (widths.size > 4000) widths.clear(); widths.set(k, w); }
  return w;
}
const truncs = new Map();
function trunc(g, t, mw) {
  const k = g.font + '|' + mw + '|' + t;
  let s = truncs.get(k);
  if (s !== undefined) return s;
  s = t;
  while (s.length > 3 && tw(g, s) > mw) s = s.slice(0, -2);
  s = s !== t ? s.trimEnd() + '…' : s;
  if (truncs.size > 4000) truncs.clear();
  truncs.set(k, s); return s;
}

// ---------------------------------------------------------------- axis
const STEPS = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200];
let ticks = [];
function buildTicks(g) {
  ticks = [];
  g.font = '600 11px system-ui,sans-serif';
  const span = S.t1 - S.t0, pxs = PW / span;
  // tier A: clock times
  const step = STEPS.find(s => s * pxs >= 58);
  if (step) {
    const off = offAt(S.t0);
    for (let e = Math.ceil((S.t0 + off) / step) * step - off; e < S.t1; e += step) {
      const o = parts(e);
      const txt = step < 60 ? `${p2(o.h)}:${p2(o.mn)}:${o.second}` : `${p2(o.h)}:${p2(o.mn)}`;
      const mid = o.h === 0 && o.mn === 0 && +o.second === 0;
      const w = tw(g, txt);
      ticks.push({x: X(e), txt: mid || X(e) + 2 + w > LW + PW - 2 ? '' : txt, mid, tier: 'a', t: e});
    }
  }
  // tier B: dates. Pick the finest of 1 day, 1 week, 1 month that leaves room.
  const dayPx = 86400 * pxs;
  const unit = dayPx >= 62 ? 'day' : dayPx * 7 >= 62 ? 'week' : 'month';
  const lines = [];
  let e = dayStart(S.t0 - 86400), my = 0, mm = 0;
  if (unit === 'week') { const o0 = parts(e + 3600); e = addDays(e, -((WDN.indexOf(o0.weekday) + 6) % 7)); }
  if (unit === 'month') { const o0 = parts(e + 3600); my = o0.y; mm = o0.mi; e = localMidnight(my, mm, 1); }
  for (let guard = 0; e < S.t1 + 86400 && guard < 5000; guard++) {
    const o = parts(e + 3600);
    const wd = o.weekday;
    let label = null;
    if (unit === 'day') label = dayPx >= 96 ? `${o.weekday} ${o.d} ${o.month}` : `${o.weekday} ${o.d}`;
    else if (unit === 'week' && wd === 'Mon') label = `${o.d} ${o.month}`;
    else if (unit === 'month' && o.d === 1) label = o.mi === 0 ? `${o.month} ${o.y}` : o.month;
    const strong = unit === 'day' || (unit === 'week' && wd === 'Mon') || (unit === 'month' && o.d === 1);
    if (e >= S.t0 - 86400 && e <= S.t1) lines.push({x: X(e), strong, label, t: e});
    if (unit === 'day') e = addDays(e, 1);
    else if (unit === 'week') e = addDays(e, 7);
    else { mm++; e = localMidnight(my + Math.floor(mm / 12), mm % 12, 1); }
  }
  let lastR = -1e9;
  for (const l of lines) {
    if (l.label) {
      const w = tw(g, l.label), x = Math.max(l.x + 3, LW + 3);
      const nx = X(addDays(l.t, 1)), sticky = unit === 'day' && l.x < LW && nx > LW + w + 10;
      if (x + w <= PW + LW - 2 && x > lastR + 6 && (l.x + 3 >= LW - w + 24 || sticky)) { l.lx = x; l.w = w; lastR = x + w; }
      else l.label = null;
    }
    ticks.push({x: l.x, tier: 'b', strong: l.strong, txt: l.label, lx: l.lx, w: l.w, t: l.t});
  }
}

// ---------------------------------------------------------------- overview strip
const ovRange = () => {
  const mn = S.meta && S.meta.min != null ? S.meta.min : S.t0, mx = Math.max(S.meta && S.meta.max != null ? S.meta.max : S.t1, Date.now() / 1000);
  const pad = Math.max(3600, (mx - mn) * 0.01);
  return [mn - pad, mx + pad];
};
const OX = t => { const [a, b] = ovRange(); return LW + (t - a) / (b - a) * PW; };
const OT = x => { const [a, b] = ovRange(); return a + (x - LW) / PW * (b - a); };
function stackedBars(g, data, t0f, kx, yv) {
  // stacked layers of `data.series`, one path per layer (batched by colour)
  const n = data.n, w = data.w, ser = data.series, z = new Array(n).fill(0);
  const base = new Array(n).fill(0);
  LAYER.forEach(k => {
    const s = ser[k] || z;
    g.fillStyle = COL[k]; g.beginPath();
    for (let i = 0; i < n; i++) {
      const v = s[i];
      if (v > 0) { const ya = yv(base[i] + v), yb = yv(base[i]); g.rect((data.t0 + i * w - t0f) * kx, ya, Math.max(1, w * kx + 0.4), Math.max(0.5, yb - ya)); }
      base[i] += v;
    }
    g.fill();
  });
}
const capOf = (data) => {
  const n = data.n, ser = data.series, z = new Array(n).fill(0), L = LAYER.map(k => ser[k] || z);
  const tot = z.map((_, i) => L.reduce((a, s) => a + s[i], 0));
  const sorted = [...tot].sort((a, b) => a - b);
  return {tot, peak: sorted[n - 1] || 0, cap: Math.max(2, Math.ceil(sorted[Math.floor(n * 0.995)] / 2) * 2)};
};
function renderOvCache() {
  caches.ov = false;
  const [o, g] = offscreen('ov', PW, OVH);
  const [r0, r1] = ovRange();
  o.f0 = r0; o.kx = PW / (r1 - r0);
  g.fillStyle = '#171a20'; g.fillRect(0, 0, PW, OVH);
  if (ovData) {
    const d = ovData.bins, {cap} = capOf(d), h = OVH - 12;
    stackedBars(g, d, r0, o.kx, v => h - 2 - Math.min(v, cap) / cap * (h - 6));
  }
  // month ticks along the bottom
  g.font = '10px system-ui,sans-serif'; g.textBaseline = 'alphabetic'; g.textAlign = 'left';
  const monthPx = 30.4 * 86400 * o.kx, yearly = monthPx < 38;
  let p = parts(r0 + 3600), my = p.y, mm = p.mi, lastX = -1e9;
  for (let guard = 0; guard < 400; guard++) {
    const e = localMidnight(my + Math.floor(mm / 12), ((mm % 12) + 12) % 12, 1);
    if (e > r1) break;
    const x = (e - r0) * o.kx, q = parts(e + 3600);
    if (x >= 0 && (!yearly || q.mi === 0)) {
      g.fillStyle = '#2f343f'; g.fillRect(x, OVH - 12, 1, 12);
      const lab = q.mi === 0 || yearly ? String(q.y) : q.month;
      if (x > lastX + tw(g, lab) + 8 && x + tw(g, lab) < PW) { g.fillStyle = '#7d8596'; g.fillText(lab, x + 3, OVH - 2); lastX = x; }
    }
    mm++;
  }
}
function drawOverview() {
  const g = setup(ov, W, OVH);
  g.fillStyle = '#14161b'; g.fillRect(0, 0, W, OVH);
  if ((caches.ov || !bm.ov) && (!built || !bm.ov)) { renderOvCache(); built = true; }
  g.drawImage(bm.ov.c, 0, 0, bm.ov.c.width, bm.ov.c.height, LW, 0, PW, OVH);
  g.font = '11px system-ui,sans-serif'; g.textBaseline = 'middle'; g.textAlign = 'left';
  g.fillStyle = '#a4abb9'; g.fillText('overview', 8, 13);
  g.fillStyle = '#6f7788'; g.fillText(S.meta && S.meta.min != null ? 'wheel zooms · drag pans' : '', 8, 29);
  // window rectangle; everything outside it is dimmed
  const x0 = Math.max(LW, OX(S.t0)), x1 = Math.min(LW + PW, OX(S.t1)), wx1 = Math.max(x1, x0 + 4);
  g.fillStyle = 'rgba(8,9,12,.55)'; g.fillRect(LW, 0, Math.max(0, x0 - LW), OVH - 12); g.fillRect(wx1, 0, Math.max(0, LW + PW - wx1), OVH - 12);
  g.strokeStyle = '#8c93a3'; g.lineWidth = 1; g.strokeRect(x0 + 0.5, 0.5, wx1 - x0 - 1, OVH - 13);
  g.fillStyle = '#c3c9d6'; g.fillRect(x0 - 1, 8, 3, OVH - 28); g.fillRect(wx1 - 2, 8, 3, OVH - 28);
  if (S.sel) { const a = OX(S.sel[0]), b = OX(S.sel[1]); g.fillStyle = 'rgba(122,167,255,.55)'; g.fillRect(a, OVH - 12, Math.max(2, b - a), 3); }
  ov._win = [x0, wx1];
}

// ---------------------------------------------------------------- header chart
function renderHeadCache() {
  caches.head = false;
  const data = fetched && fetched.bins;
  if (!data) { bm.head = null; return; }
  const span = fetched.v1 - fetched.v0, range = data.n * data.w;
  const cw = Math.min(MAX_CACHE_W, Math.max(PW, Math.round(PW * range / span)));
  const [o, g] = offscreen('head', cw, CH + PKH + TKH + 6);
  const kx = cw / range;
  o.f0 = data.t0; o.kx = kx;
  const {tot, peak, cap} = capOf(data);
  head._cap = cap; head._peak = peak;
  const yv = v => CH - 4 - Math.min(v, cap) / cap * (CH - 10);
  g.fillStyle = '#2a2e38';
  for (const k of [0, cap / 2, cap]) g.fillRect(0, yv(k), cw, 1);
  stackedBars(g, data, data.t0, kx, yv);
  g.fillStyle = '#fff';
  for (let i = 0; i < data.n; i++) if (tot[i] > cap) g.fillRect((i * data.w) * kx, 0, Math.max(1.5, data.w * kx), 2);
  const z = new Array(data.n).fill(0), ser = data.series;
  const py = CH + 2, park = ser.park || z, pmax = Math.max(1e-9, ...park);
  g.fillStyle = '#1b1e25'; g.fillRect(0, py, cw, PKH);
  g.fillStyle = COL.park;
  for (let i = 0; i < data.n; i++) { const v = park[i]; if (v > 0) { const h = Math.max(1, v / pmax * PKH); g.fillRect(i * data.w * kx, py + PKH - h, Math.max(1, data.w * kx + 0.4), h); } }
  const ty = CH + PKH + 4, tk = data.tokens || {}, ti = tk.input || z, to = tk.output || z;
  const tv = z.map((_, i) => (ti[i] || 0) + (to[i] || 0)), tmax = Math.max(1, ...tv);
  head._tmax = tmax;
  g.fillStyle = '#1b1e25'; g.fillRect(0, ty, cw, TKH);
  g.fillStyle = cv('tokens');
  for (let i = 0; i < data.n; i++) { const v = tv[i]; if (v > 0) { const h = Math.max(1, v / tmax * TKH); g.fillRect(i * data.w * kx, ty + TKH - h, Math.max(1, data.w * kx + 0.4), h); } }
}
function selBand(g, y, h, fill = 'rgba(122,167,255,.13)') {
  if (!S.sel) return;
  const a = Math.max(LW, X(S.sel[0])), b = Math.min(LW + PW, X(S.sel[1]));
  if (b <= a) return;
  g.fillStyle = fill; g.fillRect(a, y, b - a, h);
  g.fillStyle = 'rgba(122,167,255,.75)';
  if (X(S.sel[0]) >= LW) g.fillRect(a, y, 1, h);
  if (X(S.sel[1]) <= LW + PW) g.fillRect(b - 1, y, 1, h);
}
function drawHead() {
  const g = setup(head, W, HH);
  g.fillStyle = '#14161b'; g.fillRect(0, 0, W, HH);
  if (caches.head && !built) { renderHeadCache(); built = true; }
  g.textBaseline = 'middle';
  g.save(); g.beginPath(); g.rect(LW, 0, PW, HH); g.clip();
  blit(g, bm.head, 0, CH + PKH + TKH + 6);
  selBand(g, 0, HH - 6);
  g.restore();
  g.font = '11px system-ui,sans-serif'; g.textAlign = 'right';
  const data = fetched && fetched.bins;
  if (data && head._cap) {
    const cap = head._cap, yv = v => CH - 4 - Math.min(v, cap) / cap * (CH - 10);
    g.fillStyle = '#6f7788';
    for (const k of [0, cap / 2, cap]) g.fillText(String(k), LW - 6, yv(k));
  }
  g.textAlign = 'left'; g.fillStyle = '#a4abb9'; g.fillText('threads in each state', 8, 12);
  if (data && head._peak != null && bm.head) { g.fillStyle = '#6f7788'; g.fillText('peak ' + head._peak.toFixed(0) + (head._peak > head._cap ? ', axis capped' : ''), 8, 27);
    g.fillStyle = '#a4abb9'; g.fillText('tokens in+out', 8, CH + PKH + 4 + TKH / 2); g.fillStyle = '#6f7788'; g.textAlign = 'right'; g.fillText(fmtN(head._tmax) + '/bin', LW - 6, CH + PKH + 4 + TKH / 2); g.textAlign = 'left'; }
  g.fillStyle = '#a4abb9'; g.fillText('parked on S', 8, CH + 2 + PKH / 2);
  buildTicks(g);
  g.fillStyle = '#2a2e38'; g.fillRect(LW, AY, PW, 1);
  g.save(); g.beginPath(); g.rect(LW, AY, PW, HH - AY); g.clip();
  g.textBaseline = 'alphabetic';
  for (const t of ticks) {
    if (t.tier === 'a') {
      g.fillStyle = '#3a3f4c'; g.fillRect(t.x, AY, 1, 4);
      if (t.txt) { g.font = '10.5px system-ui,sans-serif'; g.fillStyle = '#8c93a3'; g.fillText(t.txt, t.x + 2, AY + 16); }
    }
  }
  g.font = '600 11px system-ui,sans-serif';
  for (const t of ticks) {
    if (t.tier !== 'b') continue;
    g.fillStyle = t.strong ? '#4a5160' : '#2a2e38'; g.fillRect(t.x, AY, 1, t.strong ? HH - AY : 6);
    if (t.txt) { g.fillStyle = '#e6e8ee'; g.fillText(t.txt, t.lx, AY + 32); }
  }
  g.restore();
}

// ---------------------------------------------------------------- rows
let L = {items: [], H: 0};
let SY = 0;   // scroll offset the rows were last drawn at
const aggLabel = a => [a.brief ? a.brief + ' brief' : '', a.more ? a.more + ' more' : ''].filter(Boolean).join(' + ') + ' sessions';
function layoutRows() {
  const items = [], r = fetched && fetched.rows;
  let y = 0, g = 0;
  const add = (o, h) => { o.y = y; o.h = h; y += h; items.push(o); return o; };
  if (r && r.level === 'coarse') {
    for (const room of r.rooms) {
      const col = S.collapsed.has(room.id);
      add({t: 'room', room, col, g, dim: room.dim}, PH);
      if (!col) for (const p of room.projects) add({t: 'cp', p, room, g, dim: p.dim || room.dim}, RH);
      y += GAP; g++;
    }
  } else if (r) {
    const mk = metricKey();
    for (const p of r.projects) {
      add({t: 'proj', p, g, dim: p.dim}, PH);
      for (const x of p.rows) {
        x.open = S.expanded.has(x.sid);
        x.kids = x.open ? (fetched.kids[x.sid] || []).slice() : [];
        if (fetched.sel) { x.kids.sort((a, b) => (b[mk] || 0) - (a[mk] || 0)); for (const k of x.kids) k.dim = !(k[mk] > 0); }
        add({t: 'row', x, p, g, dim: p.dim || x.dim}, RH);
        if (x.open) for (const k of x.kids) add({t: 'kid', k, x, p, g, dim: p.dim || x.dim || k.dim}, SRH);
      }
      y += GAP; g++;
    }
  }
  L = {items, H: Math.max(y + 4, 40)};
  $('wrap').style.height = Math.max(L.H, rowsH) + 'px';
}
function itemAt(cy) {
  const a = L.items; let lo = 0, hi = a.length - 1, ans = -1;
  while (lo <= hi) { const m = (lo + hi) >> 1; if (a[m].y <= cy) { ans = m; lo = m + 1; } else hi = m - 1; }
  return ans >= 0 && cy < a[ans].y + a[ans].h ? a[ans] : null;
}
function firstVisible(sy) {
  const a = L.items; let lo = 0, hi = a.length;
  while (lo < hi) { const m = (lo + hi) >> 1; if (a[m].y + a[m].h <= sy) lo = m + 1; else hi = m; }
  return lo;
}
// rectangles are collected per colour (and dimmed or not) and filled with one path each
function addRect(B, st, dim, x, y, w, h) {
  const k = dim ? st + '~' : st;
  // whole device pixels: the rasterizer skips edge coverage, and thin bars stay crisp
  const x0 = Math.floor(x * DPR) / DPR, x1 = Math.max(x0 + 1 / DPR, Math.ceil((x + w) * DPR) / DPR);
  (B[k] || (B[k] = [])).push(x0, y, x1 - x0, h);
}
function addBar(B, st, dim, x0, x1, y, bh) {
  const thin = THIN.has(st), w = Math.max(x1 - x0, thin ? 0.5 : 1.2);
  addRect(B, st, dim, x0, thin ? y + bh * 0.3 : y, w, thin ? bh * 0.4 : bh);
}
function flush(g, B) {
  for (const k in B) {
    const dim = k.endsWith('~'), st = dim ? k.slice(0, -1) : k, a = B[k];
    g.globalAlpha = (ALPHA[st] || 1) * (dim ? DIM : 1);
    g.fillStyle = COL[st];
    for (let i = 0; i < a.length; i += 4) g.fillRect(a[i], a[i + 1], a[i + 2], a[i + 3]);   // axis-aligned whole-pixel rects: Skia's fast path
  }
  g.globalAlpha = 1;
}
function renderRowsCache() {
  caches.rows = false;
  const f = fetched;
  if (!f) { bm.rows = null; return; }
  const r = f.rows, span = f.v1 - f.v0, range = r.t1 - r.t0;
  const cw = Math.min(MAX_CACHE_W, Math.max(PW, Math.round(PW * range / span)));
  const [o] = offscreen('rows', cw, rowsH), [lo] = offscreen('labels', LW, rowsH);
  o.f0 = r.t0; o.kx = cw / range; o.dy0 = Math.round(SY * DPR); o.cy0 = o.dy0 / DPR;
  for (const b of [bm.rows, bm.labels]) { const n = b.alt || (b.alt = document.createElement('canvas')); if (n.width !== b.c.width || n.height !== b.c.height) { n.width = b.c.width; n.height = b.c.height; } n.getContext('2d'); }
  paintRows(SY, SY + rowsH);
}
// Scrolling moves what is already in the bitmaps and paints only the rows that came into view.
function scrollRows() {
  // The bitmaps keep an integer device-pixel origin (dy0): each copy moves them by the difference
  // of two rounded origins, so rounding never accumulates and cy0 stays exactly what was painted.
  const o = bm.rows, nd = Math.round(SY * DPR), shift = nd - o.dy0, d = shift / DPR;
  if (Math.abs(d) >= rowsH * 0.9) { renderRowsCache(); return; }
  if (!shift) return;
  for (const k of ['rows', 'labels']) {   // ping-pong: copying a canvas onto itself is slow in software canvas
    const b = bm[k], c = b.c, n = b.alt || (b.alt = document.createElement('canvas'));
    if (n.width !== c.width || n.height !== c.height) { n.width = c.width; n.height = c.height; }
    const g = n.getContext('2d'); g.setTransform(1, 0, 0, 1, 0, 0); g.clearRect(0, 0, n.width, n.height);
    g.drawImage(c, 0, -shift); g.setTransform(DPR, 0, 0, DPR, 0, 0);
    b.alt = c; b.c = n;
  }
  o.dy0 = nd; o.cy0 = nd / DPR;
  paintRows(d > 0 ? o.cy0 + rowsH - d : o.cy0, d > 0 ? o.cy0 + rowsH : o.cy0 - d);
}
// Paint the items overlapping content rows [from, to) into the bars and labels bitmaps (top at o.cy0).
function paintRows(from, to) {
  const o = bm.rows, lo = bm.labels, cy0 = o.cy0, kx = o.kx, r = fetched.rows, states = r.states;
  for (const [bmp, w] of [[o, o.w], [lo, LW]]) {
    const g = bmp.c.getContext('2d'); g.save(); g.beginPath(); g.rect(0, from - cy0, w, to - from); g.clip(); g.clearRect(0, from - cy0, w, to - from);
  }
  const B = {};
  for (let i = firstVisible(from); i < L.items.length && L.items[i].y < to; i++) {
    const it = L.items[i], y = it.y - cy0;
    if (it.t === 'cp') {
      const cs = r.cs;
      for (const v of it.p.iv) {
        const x0 = v[0] * cs * kx, h = BAR_H[v[3] - 1];
        addRect(B, states[v[2]], it.dim, x0, y + 20 - h, Math.max(1.2, (v[1] - v[0]) * cs * kx), h);
      }
    } else if (it.t === 'row') {
      const x = it.x, bh = x.nsub && !x.open ? 10 : 14;
      for (const v of x.iv) addBar(B, states[v[2]], it.dim, v[0] * kx, v[1] * kx, y + 3, bh);
      if (!x.open) for (const v of x.sub) {
        const h = Math.max(1.5, Math.min(v[2], 8));
        addRect(B, states[v[3]], it.dim, v[0] * kx, y + RH - 2 - h, Math.max((v[1] - v[0]) * kx, 1), h);
      }
    } else if (it.t === 'kid') {
      for (const v of it.k.iv) addBar(B, states[v[2]], it.dim, v[0] * kx, v[1] * kx, y + 3, 10);
    }
  }
  flush(o.c.getContext('2d'), B);
  renderLabels(lo.c.getContext('2d'), cy0, from, to);
  o.c.getContext('2d').restore(); lo.c.getContext('2d').restore();
}
function renderLabels(g, cy0, from, to) {
  const items = L.items;
  g.textBaseline = 'middle'; g.textAlign = 'left';
  for (let i = firstVisible(from); i < items.length && items[i].y < to; i++) {
    const it = items[i], y = it.y - cy0, mid = y + it.h / 2;
    g.globalAlpha = it.dim ? DIM : 1;
    if (it.t === 'room') {
      g.font = FONT_B; g.fillStyle = '#e6e8ee';
      const hs = fmtH(it.room.wall), hw = tw(g, hs) + 0;
      const nm = trunc(g, (it.col ? '▸ ' : '▾ ') + it.room.title, LW - 96 - hw);
      g.fillText(nm, 8, mid);
      const nw = tw(g, nm);
      g.font = FONT_H; g.fillStyle = '#a4abb9'; g.fillText(hs, 8 + nw + 10, mid);
      g.fillStyle = '#6f7788'; g.textAlign = 'right'; g.fillText(it.room.projects.length + (it.room.projects.length === 1 ? ' project' : ' projects'), LW - 8, mid); g.textAlign = 'left';
    } else if (it.t === 'cp') {
      g.font = FONT_R; g.fillStyle = '#c3c9d6';
      const hrs = fmtW(it.p.wall); g.textAlign = 'right'; g.fillStyle = '#6f7788'; g.fillText(hrs, LW - 8, mid);
      g.textAlign = 'left'; g.fillStyle = '#c3c9d6'; g.fillText(trunc(g, it.p.name, LW - tw(g, hrs) - 36), 20, mid);
    } else if (it.t === 'proj') {
      const p = it.p;
      g.font = FONT_B; g.fillStyle = '#e6e8ee';
      const hs = fmtH(p.wall), nm = trunc(g, p.name, LW - 30 - tw(g, hs));
      g.fillText(nm, 8, mid);
      const nw = tw(g, nm);
      g.font = FONT_H; g.fillStyle = '#a4abb9'; g.fillText(hs, 8 + nw + 10, mid);
    } else if (it.t === 'row') {
      const x = it.x, can = x.nsub > 0;
      g.font = FONT_R;
      const lab = x.agg ? aggLabel(x.agg) : x.title, suf = can ? '  [' + x.nsub + ' sub]' : '';
      const hrs = fmtW(x.wall), hw2 = tw(g, hrs);
      g.fillStyle = x.agg ? '#6f7788' : '#a4abb9';
      g.fillText((can ? (x.open ? '▾ ' : '▸ ') : '') + trunc(g, lab, LW - hw2 - 44 - tw(g, suf)) + suf, can ? 8 : 16, mid);
      g.textAlign = 'right'; g.fillStyle = '#6f7788'; g.fillText(hrs, LW - 8, mid); g.textAlign = 'left';
    } else if (it.t === 'kid') {
      const k = it.k; g.font = FONT_S;
      const pre = fmtT(k.t0) + '  ';
      g.fillStyle = '#6f7788'; g.fillText(pre, 30, mid);
      const pw = tw(g, pre);
      g.fillStyle = '#8c93a3'; g.fillText(trunc(g, k.title, LW - 44 - pw), 30 + pw, mid);
    }
  }
  g.globalAlpha = 1;
}
const FONT_B = '600 13px system-ui,sans-serif', FONT_R = '11.5px system-ui,sans-serif', FONT_S = '11px system-ui,sans-serif', FONT_H = '12px system-ui,sans-serif';
function drawRows() {
  const g = setup(body, W, rowsH);
  g.fillStyle = '#14161b'; g.fillRect(0, 0, W, rowsH);
  const f = fetched, r = f && f.rows;
  if (!r) { g.fillStyle = '#6f7788'; g.font = '13px system-ui,sans-serif'; g.textBaseline = 'middle'; g.fillText('loading…', LW + 20, 40); return; }
  const a = firstVisible(SY), items = L.items;
  // row backgrounds, then date lines, then the bars bitmap over the plot area, then labels
  let end = a;
  for (; end < items.length && items[end].y < SY + rowsH; end++) {
    const it = items[end], y = it.y - SY;
    g.fillStyle = it.t === 'room' || it.t === 'proj' ? '#1b1e25' : it.g % 2 ? '#171a20' : '#191c22';
    g.fillRect(0, y, W, it.h);
  }
  g.fillStyle = '#ffffff0d';
  for (const t of ticks) if (t.tier === 'b' && t.strong && t.x > LW && t.x < LW + PW) g.fillRect(t.x, 0, 1, rowsH);
  g.save(); g.beginPath(); g.rect(LW, 0, PW, rowsH); g.clip();
  blit(g, bm.rows, 0, rowsH, bm.rows ? SY - bm.rows.cy0 : 0);
  selBand(g, 0, rowsH, 'rgba(122,167,255,.11)');
  g.restore();
  if (bm.labels && bm.rows) g.drawImage(bm.labels.c, 0, (SY - bm.rows.cy0) * DPR, LW * DPR, rowsH * DPR, 0, 0, LW, rowsH);
  g.globalAlpha = 1;
  if (S.sel) {
    const a0 = Math.max(LW, X(S.sel[0])), b0 = Math.min(LW + PW, X(S.sel[1]));
    if (b0 - a0 > 54) { g.font = '600 11px system-ui,sans-serif'; g.fillStyle = '#9dbcff'; g.textAlign = 'center'; g.fillText(fmtD(S.sel[1] - S.sel[0]), (a0 + b0) / 2, 10); g.textAlign = 'left'; }
  }
}
const secs = window.__sec = {ov: [], head: [], cache: [], rows: []};   // per-section draw ms (tests/js/perf.js)
function timed(k, f) { const t = performance.now(); f(); const a = secs[k]; a.push(performance.now() - t); if (a.length > 2000) a.shift(); }
let built = false;   // at most one bitmap is rebuilt per frame; the others wait for the next one
function draw() {
  built = false;
  SY = Math.max(0, Math.min(window.scrollY, L.H - rowsH));
  const which = {...need}; need.o = need.h = need.r = false;
  if (which.o) timed('ov', drawOverview);
  if (which.h) timed('head', drawHead);
  const o = bm.rows;
  if (fetched && (caches.rows || !o)) { built = true; timed('cache', renderRowsCache); }
  else if (fetched && o.dy0 !== Math.round(SY * DPR)) timed('cache', scrollRows);
  if (which.r || which.h) timed('rows', drawRows);
  if (caches.head || caches.ov) redraw('ho');
  if (which.h || which.o) $('range').textContent = `${fmtT(S.t0)} to ${fmtT(S.t1)} · ${fmtD(S.t1 - S.t0)}`;
  if (which.h) presetsOn();
}
window.draw = draw;   // the perf script (tests/js/perf.js) wraps this to time frames
window.__tix = () => ({t0: S.t0, t1: S.t1, LW, PW, win: ov._win, level: fetched && fetched.level});

// ---------------------------------------------------------------- sizes
function layoutSizes() {
  DPR = window.devicePixelRatio || 1;
  W = Math.max(900, document.documentElement.clientWidth) - 2 * PAD; PW = W - LW;
  const hh = top_.offsetHeight;
  rowsH = Math.max(160, innerHeight - hh);
  body.style.top = hh + 'px';
  $('wrap').style.height = Math.max(L.H, rowsH) + 'px';
}
let sizeKey = '';
function onResize() {
  const k = [innerWidth, innerHeight, top_.offsetHeight, window.devicePixelRatio].join();
  if (k === sizeKey) return;
  const widthChanged = sizeKey.split(',')[0] !== String(innerWidth);
  sizeKey = k;
  layoutSizes(); caches.rows = caches.head = caches.ov = true;
  redraw('ohr');
  if (widthChanged && fetched) scheduleLoad();
}
new ResizeObserver(onResize).observe(top_);
addEventListener('resize', onResize);

// ---------------------------------------------------------------- view changes
function setView(t0, t1) {
  const [r0, r1] = ovRange();
  const span = Math.min(MAX_SPAN, Math.max(MIN_SPAN, t1 - t0));
  const c = Math.min(r1, Math.max(r0, (t0 + t1) / 2));
  S.t0 = c - span / 2; S.t1 = c + span / 2;
  saveHash(); scheduleLoad(); redraw('ohr');
}
function zoomAt(tc, f) {
  const span = S.t1 - S.t0, ns = Math.min(MAX_SPAN, Math.max(MIN_SPAN, span * f)), k = ns / span;
  setView(tc - (tc - S.t0) * k, tc + (S.t1 - tc) * k);
}
const wheelK = e => (e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? 400 : 1);
const zoomFactor = e => Math.exp(Math.max(-300, Math.min(300, e.deltaY * wheelK(e))) * 0.0018);

// ---------------------------------------------------------------- selection
const selMin = () => 5 / PW * (S.t1 - S.t0);
function syncSelbar() {
  $('selbar').hidden = !S.sel;
  if (S.sel) $('seldur').textContent = fmtD(S.sel[1] - S.sel[0]);
  $('selsort').classList.toggle('on', S.sortSel);
  for (const b of $('metric').children) b.classList.toggle('on', S.sortSel && b.dataset.m === S.metric);
}
function setSel(sel, final = true) {
  S.sel = sel;
  if (!sel) S.sortSel = false;
  syncSelbar();
  if (final) { saveHash(); if (S.sortSel || fetched && fetched.sel) scheduleLoad(120); }
  redraw('ohr');
}
$('selclear').onclick = () => setSel(null);
$('selzoom').onclick = () => { const s = S.sel; if (!s) return; setSel(null); setView(s[0], s[1]); };
$('selsort').onclick = () => { S.sortSel = !S.sortSel; syncSelbar(); saveHash(); scheduleLoad(0); };
for (const b of $('metric').children) b.onclick = () => {
  S.metric = b.dataset.m; S.sortSel = true; syncSelbar(); saveHash();
  if (fetched && fetched.sel) { applySort(); layoutRows(); caches.rows = true; redraw('r'); } else scheduleLoad(0);
};

// ---------------------------------------------------------------- overview interaction
let ovDrag = null;
// What a pointer at x is over: the left / right resize handle, the window body, or outside it.
// Handles reach 6 px outward; they reach inward only while the window is wide enough to keep a
// body to grab (a narrow window, typical for a day in a year, would otherwise be all handle).
function ovZone(mx, x0, x1) {
  const inw = x1 - x0 >= 18 ? 6 : 0;
  if (mx >= x0 - 6 && mx < x0 + inw) return 'l';
  if (mx > x1 - inw && mx <= x1 + 6) return 'r';
  return mx >= x0 && mx <= x1 ? 'move' : 'out';
}
ov.addEventListener('wheel', e => {
  const rc = ov.getBoundingClientRect(), mx = e.clientX - rc.left;
  if (mx < LW) return;
  e.preventDefault();
  if (Math.abs(e.deltaX) > Math.abs(e.deltaY)) { const dt = e.deltaX * wheelK(e) / PW * (S.t1 - S.t0); setView(S.t0 + dt, S.t1 + dt); return; }
  zoomAt(Math.min(S.t1, Math.max(S.t0, OT(mx))), zoomFactor(e));
}, {passive: false});
ov.addEventListener('pointerdown', e => {
  const rc = ov.getBoundingClientRect(), mx = e.clientX - rc.left;
  if (e.button !== 0 || mx < LW) return;
  const [x0, x1] = ov._win || [LW, LW];
  let mode = ovZone(mx, x0, x1);
  if (mode === 'out') { const c = OT(mx), h = (S.t1 - S.t0) / 2; setView(c - h, c + h); mode = 'move'; }
  ovDrag = {mode, mx, t0: S.t0, t1: S.t1};
  ov.setPointerCapture(e.pointerId);
  tip.style.display = 'none';
});
ov.addEventListener('pointermove', e => {
  const rc = ov.getBoundingClientRect(), mx = e.clientX - rc.left;
  if (!ovDrag) {
    const [x0, x1] = ov._win || [0, 0];
    const z = ovZone(mx, x0, x1);
    ov.style.cursor = mx < LW ? 'default' : z === 'l' || z === 'r' ? 'ew-resize' : z === 'move' ? 'grab' : 'pointer';
    if (mx >= LW && S.meta && S.meta.min != null) tipShow(e, `<div class="m">${fmtT(OT(mx))}</div>`); else tip.style.display = 'none';
    return;
  }
  const [r0, r1] = ovRange(), dt = (mx - ovDrag.mx) / PW * (r1 - r0);
  if (ovDrag.mode === 'move') { ov.style.cursor = 'grabbing'; setView(ovDrag.t0 + dt, ovDrag.t1 + dt); }
  else if (ovDrag.mode === 'l') setView(Math.min(ovDrag.t0 + dt, ovDrag.t1 - MIN_SPAN), ovDrag.t1);
  else setView(ovDrag.t0, Math.max(ovDrag.t1 + dt, ovDrag.t0 + MIN_SPAN));
});
const ovUp = () => { ovDrag = null; };
ov.addEventListener('pointerup', ovUp); ov.addEventListener('pointercancel', ovUp);
ov.addEventListener('pointerleave', () => { if (!ovDrag) tip.style.display = 'none'; });

// ---------------------------------------------------------------- header (time axis) interaction
let hdrag = null;
head.addEventListener('wheel', e => {
  const rc = head.getBoundingClientRect(), mx = e.clientX - rc.left;
  if (mx < LW) return;
  e.preventDefault();
  if (Math.abs(e.deltaX) > Math.abs(e.deltaY)) { const dt = e.deltaX * wheelK(e) / PW * (S.t1 - S.t0); setView(S.t0 + dt, S.t1 + dt); return; }
  zoomAt(T(mx), zoomFactor(e));
}, {passive: false});
head.addEventListener('pointerdown', e => {
  const rc = head.getBoundingClientRect();
  if (e.button !== 0 || e.clientX - rc.left < LW) return;
  hdrag = {x: e.clientX, t0: S.t0, t1: S.t1, moved: false};
  head.setPointerCapture(e.pointerId);
});
head.addEventListener('pointerup', () => { hdrag = null; head.style.cursor = ''; });
head.addEventListener('pointercancel', () => { hdrag = null; });
head.addEventListener('dblclick', e => {
  const rc = head.getBoundingClientRect(), mx = e.clientX - rc.left;
  if (mx < LW) return;
  const ds = dayStart(T(mx)); setView(ds, addDays(ds, 1));
});

// ---------------------------------------------------------------- rows interaction
// Wheel over the rows is not handled: the page scrolls natively. Dragging selects a time range;
// a click without a drag expands a row or collapses a room.
let sdrag = null;
body.addEventListener('wheel', e => {   // passive: a horizontal wheel pans, nothing else is scrollable that way
  if (Math.abs(e.deltaX) > Math.abs(e.deltaY) && Math.abs(e.deltaX) > 1) { const dt = e.deltaX * wheelK(e) / PW * (S.t1 - S.t0); setView(S.t0 + dt, S.t1 + dt); }
}, {passive: true});
body.addEventListener('pointerdown', e => {
  const rc = body.getBoundingClientRect(), mx = e.clientX - rc.left;
  if (e.button !== 0) return;
  sdrag = {cx: e.clientX, cy: e.clientY, mx, my: e.clientY - rc.top, t: mx >= LW ? T(mx) : null, moved: false, hadSel: !!S.sel};
  body.setPointerCapture(e.pointerId);
});
body.addEventListener('pointermove', e => {
  const rc = body.getBoundingClientRect(), mx = Math.max(LW, Math.min(LW + PW, e.clientX - rc.left));
  if (sdrag && sdrag.t != null) {
    if (!sdrag.moved && Math.abs(e.clientX - sdrag.cx) > 4) sdrag.moved = true;
    if (sdrag.moved) {
      tip.style.display = 'none';
      const t = T(mx);
      setSel([Math.min(sdrag.t, t), Math.max(sdrag.t, t)], false);
      return;
    }
  }
  if (!sdrag) hoverRows(e);
});
body.addEventListener('pointerup', e => {
  const d = sdrag; sdrag = null;
  if (!d) return;
  if (d.moved) {
    if (S.sel && S.sel[1] - S.sel[0] < selMin()) setSel(null);
    else setSel(S.sel, true);
    return;
  }
  const it = itemAt(d.my + SY);
  if (it && it.t === 'room') {
    S.collapsed.has(it.room.id) ? S.collapsed.delete(it.room.id) : S.collapsed.add(it.room.id);
    saveHash(); layoutRows(); caches.rows = true; redraw('r');
  } else if (it && it.t === 'row' && it.x.nsub > 0) {
    S.expanded.has(it.x.sid) ? S.expanded.delete(it.x.sid) : S.expanded.add(it.x.sid);
    saveHash(); if (fetched) fetched.key = ''; scheduleLoad(0);
    layoutRows(); caches.rows = true; redraw('r');
  } else if (S.sel) setSel(null);
});
body.addEventListener('pointercancel', () => { sdrag = null; });
body.addEventListener('pointerleave', () => { if (!sdrag) tip.style.display = 'none'; });

// ---------------------------------------------------------------- tooltips
const tipShow = (e, html) => {
  tip.innerHTML = html; tip.style.display = 'block';
  const w = tip.offsetWidth, h = tip.offsetHeight;
  tip.style.left = Math.min(e.clientX + 14, innerWidth - w - 8) + 'px';
  tip.style.top = Math.min(e.clientY + 14, innerHeight - h - 8) + 'px';
};
const esc = s => String(s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
function pick(iv, base, t, tol) {
  let best = null, bi = false, bd = Infinity;
  for (const v of iv) {   // a bar containing the pointer beats any nearby one; else the nearest
    const a = base + v[0], b = base + v[1];
    const d = t < a ? a - t : t > b ? t - b : 0;
    if (d > tol) continue;
    const ins = d === 0;
    if (!best || (ins && !bi) || (ins === bi && (ins ? v[2] < best[2] : d < bd))) { best = v; bi = ins; bd = d; }
  }
  return best;
}
function barHtml(title, v, r, cs) {
  const st = r.states[v[2]], a = r.t0 + v[0], b = r.t0 + v[1];
  const binned = cs != null;
  return `<b>${esc(title)}</b><div><span style="color:${COL[st]}">■</span> ${LBL[st]}${v[3] ? ' · ' + esc(v[3]) : ''}</div>` +
    `<div class="m">${fmtT(a, b - a < 3600)}<br>${fmtD(b - a)}${binned ? ' (drawn at ' + fmtD(cs) + ' resolution; zoom in for exact states)' : ''}</div>`;
}
const hrs = s => fmtH(s || 0);
function hoverRows(e) {
  const rc = body.getBoundingClientRect(), mx = e.clientX - rc.left, my = e.clientY - rc.top;
  const r = fetched && fetched.rows; if (!r) return;
  const it = itemAt(my + SY); let html = null;
  body.style.cursor = mx >= LW ? 'crosshair' : it && (it.t === 'room' || it.t === 'row' && it.x.nsub) ? 'pointer' : 'default';
  const t = mx >= LW ? T(mx) : null, tol = 6 / PW * (S.t1 - S.t0);
  if (!it) { tip.style.display = 'none'; return; }
  if (it.t === 'room') {
    const m = it.room;
    html = `<b>${esc(m.title)}</b><div class="m">wall ${hrs(m.wall)} (time any project here was active)<br>sum of project wall hours ${hrs(m.wall_sum)} · agent-hours ${hrs(m.agent)}<br>${m.projects.length} projects · click to ${it.col ? 'expand' : 'collapse'}</div>`;
  } else if (it.t === 'cp') {
    const p = it.p;
    if (mx < LW || !t) {
      html = `<b>${esc(p.name)}</b><div class="m">wall ${hrs(p.wall)} · agent-hours ${hrs(p.agent)}<br>${p.roots} sessions, ${p.n_sub} subagent threads active in the window</div>` +
        `<div class="m">agent-hours by state: model ${hrs(p.st.inference)}, tools ${hrs(p.st.tool)}, background ${hrs(p.st.wait_background)}</div>`;
    } else {
      const cs = r.cs, v = pick(p.iv.map(v => [v[0] * cs, v[1] * cs, v[2], v[3]]), r.t0, t, tol);
      if (v) {
        const a = r.t0 + v[0], b = r.t0 + v[1], st = r.states[v[2]];   // v is in seconds here, see the map above
        html = `<b>${esc(p.name)}</b><div><span style="color:${COL[st]}">■</span> mostly ${LBL[st]}</div>` +
          `<div class="m">mean active threads: ${LVL_TXT[v[3] - 1]}<br>${fmtT(a)} to ${fmtT(b)} (${fmtD(b - a)})<br>coarse view: zoom in for sessions</div>`;
      }
    }
  } else if (it.t === 'proj') {
    const p = it.p;
    html = `<b>${esc(p.name)}</b><div class="m">wall ${hrs(p.wall)} (time any thread was active)<br>agent-hours ${hrs(p.agent)} (threads added up)<br>${p.roots} sessions, ${p.n_sub} subagent threads</div>` +
      `<div class="m">agent-hours by state: model ${hrs(p.st.inference)}, tools ${hrs(p.st.tool)}, background ${hrs(p.st.wait_background)}<br>not counted: waiting on S ${hrs(p.st.wait_s)}, parked ${hrs(p.st.park)}</div>`;
  } else if (it.t === 'kid') {
    const k = it.k;
    if (mx < LW) html = `<b>${esc(k.title)}</b><div class="m">subagent, wall ${fmtD(k.wall)}</div>`;
    else { const v = pick(k.iv, r.t0, t, tol); if (v) html = barHtml(k.title, v, r, k.cs); }
  } else if (it.t === 'row') {
    const x = it.x;
    if (mx < LW) {
      html = x.agg ? `<b>${esc(aggLabel(x.agg))}</b><div class="m">sessions under 2 min active with no subagents, plus any beyond the row limit; wall ${hrs(x.wall)}, agent-hours ${hrs(x.agent)}</div>`
        : `<b>${esc(x.title)}</b><div class="m">${esc(x.svc)}${x.kind === 'interactive' ? '' : ' · ' + esc(x.kind)}<br>wall ${fmtD(x.wall)}, agent-hours ${fmtD(x.agent)} in this window${x.nsub ? '<br>' + x.nsub + ' subagents: click to ' + (x.open ? 'collapse' : 'expand') : ''}</div>`;
    } else {
      if (!x.open && x.sub.length && my + SY > it.y + RH - 12) {
        const v = x.sub.find(v => t >= r.t0 + v[0] && t < r.t0 + v[1]);
        if (v) html = `<b>${v[2]} subagent${v[2] > 1 ? 's' : ''} active</b><div class="m">mostly ${LBL[r.states[v[3]]]}<br>${fmtT(r.t0 + v[0])}</div>`;
      }
      if (!html) { const v = pick(x.iv, r.t0, t, tol); if (v) html = barHtml(x.agg ? aggLabel(x.agg) : x.title, v, r, x.cs); }
    }
  }
  if (html) tipShow(e, html); else tip.style.display = 'none';
}
head.addEventListener('pointermove', e => {
  const rc = head.getBoundingClientRect(), mx = e.clientX - rc.left, my = e.clientY - rc.top;
  head.style.cursor = mx >= LW ? (hdrag ? 'grabbing' : 'grab') : 'default';
  if (hdrag) {
    const dx = e.clientX - hdrag.x;
    if (Math.abs(dx) > 3) hdrag.moved = true;
    if (!hdrag.moved) return;
    const dt = -dx / PW * (hdrag.t1 - hdrag.t0);
    tip.style.display = 'none';
    S.t0 = hdrag.t0 + dt; S.t1 = hdrag.t1 + dt;
    saveHash(); scheduleLoad(); redraw('ohr');
    return;
  }
  const d = fetched && fetched.bins; let html = null;
  if (d && mx >= LW && my < CH + PKH + TKH + 8) {
    const t = T(mx), i = Math.floor((t - d.t0) / d.w);
    if (i >= 0 && i < d.n) {
      const row = (l, c, v) => `<div><span style="color:${c}">■</span> ${l} ${v.toFixed(2)}</div>`;
      html = `<div class="m">${fmtT(d.t0 + i * d.w, d.w < 3600)}, mean threads over ${fmtD(d.w)}</div>` +
        LAYER.map(k => row(LBL[k], COL[k], (d.series[k] || [])[i] || 0)).join('') + row('parked on S', COL.park, (d.series.park || [])[i] || 0);
      const tk = d.tokens || {};
      const tin = (tk.input || [])[i] || 0, tout = (tk.output || [])[i] || 0, tcr = (tk.cache_read || [])[i] || 0;
      html += `<div class="m">tokens: ${fmtN(tin)} in, ${fmtN(tout)} out, ${fmtN(tcr)} cache read</div>`;
    }
  }
  if (html) tipShow(e, html); else tip.style.display = 'none';
});
head.addEventListener('mouseleave', () => { tip.style.display = 'none'; });

// ---------------------------------------------------------------- keyboard
addEventListener('keydown', e => {
  if (e.target instanceof HTMLInputElement || e.ctrlKey || e.metaKey || e.altKey) return;
  const span = S.t1 - S.t0, c = (S.t0 + S.t1) / 2;
  if (e.key === 'Escape') { if (S.sel) setSel(null); }
  else if (e.key === 'ArrowLeft') { e.preventDefault(); const d = span * (e.shiftKey ? 0.5 : 0.15); setView(S.t0 - d, S.t1 - d); }
  else if (e.key === 'ArrowRight') { e.preventDefault(); const d = span * (e.shiftKey ? 0.5 : 0.15); setView(S.t0 + d, S.t1 + d); }
  else if (e.key === '+' || e.key === '=') zoomAt(c, 0.7);
  else if (e.key === '-' || e.key === '_') zoomAt(c, 1 / 0.7);
});
addEventListener('scroll', () => { redraw('r'); tip.style.display = 'none'; }, {passive: true});

// ---------------------------------------------------------------- controls
const PRESETS = [['1d', '1d'], ['7d', '7d'], ['30d', '30d'], ['90d', '90d'], ['all', 'all']];
const presetsEl = $('presets');
for (const [lab, r] of PRESETS) {
  const b = document.createElement('button'); b.textContent = lab; b.dataset.r = r;
  b.onclick = () => { setRange(r); saveHash(); scheduleLoad(0); redraw('ohr'); };
  presetsEl.appendChild(b);
}
function presetsOn() {
  const span = S.t1 - S.t0, near = Math.abs(Date.now() / 1000 - S.t1) < 120;
  for (const b of presetsEl.children) {
    const m = /^(\d+)d$/.exec(b.dataset.r);
    b.classList.toggle('on', !!m && near && Math.abs(span - 86400 * +m[1]) < 5);
  }
}
const lodEl = $('lod');
for (const [lab, v] of [['auto', null], ['coarse', 'coarse'], ['medium', 'medium'], ['fine', 'fine']]) {
  const b = document.createElement('button'); b.textContent = lab; b.dataset.v = v || '';
  b.title = v ? `pin the level of detail to ${v}` : 'level follows the zoom';
  b.onclick = () => { S.lod = v; lodOn(); saveHash(); scheduleLoad(0); };
  lodEl.appendChild(b);
}
function lodOn() { for (const b of lodEl.children) b.classList.toggle('on', (b.dataset.v || null) === S.lod); if (S.lod) lodEl.firstChild.textContent = 'auto'; }
$('filter').addEventListener('input', e => {
  clearTimeout(filterTimer);
  filterTimer = setTimeout(() => { S.text = e.target.value.trim(); saveHash(); if (fetched) fetched.key = ''; scheduleLoad(0); loadOverview(); }, 350);
});
$('legend').innerHTML = [['inference', 'model working'], ['tool', 'tools'], ['wait_background', 'background job'], ['wait_s', 'waiting on S'],
  ['park', 'parked on S (30 min+)'], ['subagent', 'waiting on subagent'], ['wait_other', 'other']]
  .map(([k, t]) => `<span><i style="background:${COL[k]}"></i>${t}</span>`).join('');
addEventListener('hashchange', () => {
  readHash(); syncSelbar(); lodOn(); if (fetched) fetched.key = ''; scheduleLoad(0); redraw('ohr');
  if (!ovData || ovData.key !== filterQS()) loadOverview();   // the whole-history strip follows the filter too
});

(async function init() {
  try { S.meta = await (await fetch('/api/meta')).json(); } catch (e) { S.meta = null; }
  if (S.meta && S.meta.projects) { $('projects').innerHTML = S.meta.projects.map(p => `<option value="${esc(p.name)}">`).join(''); }
  readHash(); writeHash(); syncSelbar(); lodOn();
  onResize();
  redraw(); load(); loadOverview();
})();
