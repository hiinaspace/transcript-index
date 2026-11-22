'use strict';
// tix viewer: real time axis, level of detail from the server. One canvas for the sticky
// header (stacked threads, parked band, tokens, axis) and one for the project/session rows.
const TZ = 'America/Denver';
const css = getComputedStyle(document.documentElement);
const cv = id => css.getPropertyValue('--' + id).trim();
const STATES = ['inference', 'tool', 'subagent', 'wait_background', 'wait_s', 'park', 'wait_other', 'harness'];
const COL = Object.fromEntries(STATES.map(s => [s, cv(s === 'park' ? 'park' : s)]));
const ACTIVE = new Set(['inference', 'tool', 'wait_background']);
const LAYER = ['inference', 'tool', 'wait_background', 'wait_s'];
const LBL = {inference: 'model working', tool: 'tool / compute', subagent: 'waiting on subagent',
  wait_background: 'background job', wait_s: 'waiting on S', park: 'parked on S (30 min+)',
  wait_other: 'other wait', harness: 'harness'};
const PAD = 16, LW = 300, RH = 24, SRH = 18, PH = 28, GAP = 10;
const CH = 86, PKH = 14, TKH = 14, AH = 44, HH = CH + PKH + TKH + AH + 10;
const MIN_SPAN = 20, MAX_SPAN = 3 * 366 * 86400;

const $ = id => document.getElementById(id);
const head = $('head'), body = $('c'), tip = $('tip');
let W = 1200, PW = 900;

// ---------------------------------------------------------------- time helpers (America/Denver)
// Numeric parts only: month and weekday names come from our own tables, never from the locale
// (en-GB spells September "Sept").
const dtf = new Intl.DateTimeFormat('en-GB', {timeZone: TZ, day: 'numeric', month: 'numeric',
  year: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23'});
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const WDN = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
function parts(ep) {
  const o = {};
  for (const p of dtf.formatToParts(new Date(ep * 1000))) o[p.type] = p.value;
  o.mi = +o.month - 1; o.d = +o.day; o.y = +o.year; o.h = +o.hour; o.mn = +o.minute;
  o.month = MON[o.mi]; o.weekday = WDN[new Date(Date.UTC(o.y, o.mi, o.d)).getUTCDay()];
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
const S = {t0: 0, t1: 0, text: '', day: null, expanded: new Set(), meta: null};
let fetched = null;   // {f0, f1, vspan, key, rows, bins, children}
let seq = 0, aborter = null, loadTimer = null, hashTimer = null, filterTimer = null;
const stat = $('status');

function readHash() {
  const H = new URLSearchParams(location.hash.slice(1));
  const r = H.get('range');
  if (H.get('t0') && H.get('t1')) { S.t0 = +H.get('t0'); S.t1 = +H.get('t1'); }
  else if (r) setRange(r);
  S.text = H.get('f') || '';
  S.day = dayFromKey(H.get('day')) != null ? H.get('day') : null;
  S.expanded = new Set((H.get('x') || '').split(',').filter(Boolean));
  if (!(S.t1 > S.t0)) setRange('7d');
  $('filter').value = S.text;
}
function writeHash() {
  const H = new URLSearchParams();
  H.set('t0', Math.round(S.t0)); H.set('t1', Math.round(S.t1));
  if (S.text) H.set('f', S.text);
  if (S.day) H.set('day', S.day);
  if (S.expanded.size) H.set('x', [...S.expanded].join(','));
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

// ---------------------------------------------------------------- data loading
const LADDER = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400];
function scheduleLoad(delay = 150) { clearTimeout(loadTimer); loadTimer = setTimeout(load, delay); }

const MAX_WIDTH = 4000;   // the server's limit on the sampling width
async function load() {
  const span = S.t1 - S.t0;
  const fq = filterQS() + (S.day ? `&day=${S.day}` : '');
  const key = fq + '|' + [...S.expanded].sort().join(',');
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
  const get = async u => { const r = await fetch(u, {signal: sig}); const j = await r.json(); if (!r.ok) throw new Error(j.error || 'request failed'); return j; };
  const win = `t0=${f0.toFixed(1)}&t1=${f1.toFixed(1)}&v0=${S.t0.toFixed(1)}&v1=${S.t1.toFixed(1)}&width=${px}`;
  try {
    const [bins, rows] = await Promise.all([
      get(`/api/bins?t0=${b0}&t1=${b0 + n * bin}&n=${n}${filterQS()}`),
      get(`/api/rows?${win}${fq}`)]);
    if (me !== seq) return;            // a newer request superseded this one
    // expanded rows: only roots on screen, at most 50 per request; a failure here keeps rows and bins
    const shown = new Set(rows.projects.flatMap(p => p.rows.map(x => x.sid)));
    const roots = [...S.expanded].filter(x => shown.has(x));
    const kids = {};
    let kidsErr = null;
    for (let i = 0; i < roots.length; i += 50) {
      try {
        const k = await get(`/api/children?roots=${encodeURIComponent(roots.slice(i, i + 50).join(','))}&${win}${S.day ? `&day=${S.day}` : ''}`);
        Object.assign(kids, k.children);
      } catch (e) { if (e.name === 'AbortError') throw e; kidsErr = e.message; }
    }
    if (me !== seq) return;
    fetched = {key, v0: S.t0, v1: S.t1, bins, rows, kids, ms: Math.round(performance.now() - started)};
    prepare();
    setStatus(); draw();
    if (kidsErr) { stat.className = 'err'; stat.textContent = 'subagents: ' + kidsErr; }
  } catch (e) {
    if (e.name === 'AbortError' || me !== seq) return;
    stat.className = 'err'; stat.textContent = e.message;
  }
}
function setStatus() {
  if (!fetched) return;
  const r = fetched.rows;
  stat.className = '';
  stat.textContent = `${r.threads} threads · ${r.mode === 'raw' ? 'raw states' : 'binned rows'} · ${fetched.ms} ms` +
    (r.more_projects ? ` · ${r.more_projects} smaller projects not shown` : '');
}

// Row order depends on the selected day only through `ld`, which the server computes from every
// thread of the session tree (not from the drawn rectangles).
const byLd = (a, b) => (b.ld != null) - (a.ld != null) || (b.ld || 0) - (a.ld || 0);
function prepare() {
  const r = fetched.rows;
  r.projects.forEach(p => { p.base = p.rows.slice(); });
  r.base = r.projects.slice();
  applySort();
}
function applySort() {
  if (!fetched) return;
  const r = fetched.rows, sorted = !!S.day;
  r.projects = r.base.slice();
  if (sorted) {
    r.projects.sort(byLd);
    for (const p of r.projects) p.rows = [...p.base.filter(x => !x.agg).sort(byLd), ...p.base.filter(x => x.agg)];
  } else for (const p of r.projects) p.rows = p.base.slice();
  for (const p of r.projects) {
    p.dim = sorted && p.ld == null;
    for (const x of p.rows) x.dim = sorted && x.ld == null;
  }
}

// ---------------------------------------------------------------- canvas plumbing
function setup(c, w, h) {
  const dpr = window.devicePixelRatio || 1;
  c.width = Math.round(w * dpr); c.height = Math.round(h * dpr);
  c.style.width = w + 'px'; c.style.height = h + 'px';
  const g = c.getContext('2d'); g.setTransform(dpr, 0, 0, dpr, 0, 0); return g;
}
const X = t => LW + (t - S.t0) / (S.t1 - S.t0) * PW;
const T = x => S.t0 + (x - LW) / PW * (S.t1 - S.t0);
let raf = 0;
const redraw = () => { if (!raf) raf = requestAnimationFrame(() => { raf = 0; draw(); }); };

// ---------------------------------------------------------------- axis
const STEPS = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200];
let ticks = [];
function buildTicks() {
  ticks = [];
  const g = head.getContext('2d');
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
      const w = g.measureText(txt).width;
      ticks.push({x: X(e), txt: mid || X(e) + 2 + w > LW + PW - 2 ? '' : txt, mid, tier: 'a', t: e});
    }
  }
  // tier B: dates, clickable. Pick the finest of 1 day, 1 week, 1 month that leaves room.
  const dayPx = 86400 * pxs;
  const unit = dayPx >= 62 ? 'day' : dayPx * 7 >= 62 ? 'week' : 'month';
  const lines = [];
  // step by the tick unit itself, so a three-year window gets ticks all the way across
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
    if (e >= S.t0 - 86400 && e <= S.t1) lines.push({x: X(e), strong, label, t: e, key: dayKey(e)});
    if (unit === 'day') e = addDays(e, 1);
    else if (unit === 'week') e = addDays(e, 7);
    else { mm++; e = localMidnight(my + Math.floor(mm / 12), mm % 12, 1); }
  }
  let lastR = -1e9;
  for (const l of lines) {
    if (l.label) {
      const w = g.measureText(l.label).width, x = Math.max(l.x + 3, LW + 3);
      // a label that would run past the next date line is clipped by its column; keep it if >=24px shows
      const nx = X(addDays(l.t, 1)), sticky = unit === 'day' && l.x < LW && nx > LW + w + 10;
      if (x + w <= PW + LW - 2 && x > lastR + 6 && (l.x + 3 >= LW - w + 24 || sticky)) { l.lx = x; l.w = w; lastR = x + w; }
      else l.label = null;
    }
    ticks.push({x: l.x, tier: 'b', strong: l.strong, txt: l.label, lx: l.lx, w: l.w, t: l.t, key: l.key, line: true, unit});
  }
}
const dateLabelAt = (mx, my) => {
  const ay = CH + PKH + TKH + 6;
  if (my < ay + 22 || my > ay + 40) return null;
  return ticks.find(t => t.tier === 'b' && t.txt && mx >= t.lx - 2 && mx <= t.lx + t.w + 2) || null;
};

// ---------------------------------------------------------------- header
function drawHead() {
  const g = setup(head, W, HH);
  g.textBaseline = 'middle';
  const data = fetched && fetched.bins;
  const ay = CH + PKH + TKH + 6;
  g.save(); g.beginPath(); g.rect(LW, 0, PW, HH); g.clip();
  if (data) {
    const n = data.n, w = data.w, ser = data.series;
    const z = new Array(n).fill(0);
    const L = LAYER.map(k => ser[k] || z);
    const tot = z.map((_, i) => L.reduce((a, s) => a + s[i], 0));
    const sorted = [...tot].sort((a, b) => a - b), peak = sorted[n - 1] || 0;
    const cap = Math.max(2, Math.ceil(sorted[Math.floor(n * 0.995)] / 2) * 2);
    head._cap = cap; head._peak = peak;
    const yv = v => CH - 4 - Math.min(v, cap) / cap * (CH - 10);
    g.fillStyle = '#2a2e38';
    for (const k of [0, cap / 2, cap]) g.fillRect(LW, yv(k), PW, 1);
    const base = new Array(n).fill(0);
    LAYER.forEach((k, li) => {
      g.fillStyle = COL[k];
      for (let i = 0; i < n; i++) {
        const v = L[li][i];
        if (v > 0) {
          const x0 = X(data.t0 + i * w), x1 = X(data.t0 + (i + 1) * w);
          if (x1 < LW || x0 > LW + PW) { base[i] += v; continue; }
          const ya = yv(base[i] + v), yb = yv(base[i]);
          g.fillRect(x0, ya, Math.max(1, x1 - x0 + 0.4), Math.max(.5, yb - ya));
        }
        base[i] += v;
      }
    });
    g.fillStyle = '#fff';
    for (let i = 0; i < n; i++) if (tot[i] > cap) g.fillRect(X(data.t0 + i * w), 0, Math.max(1.5, X(data.t0 + (i + 1) * w) - X(data.t0 + i * w)), 2);
    // parked band
    const py = CH + 2, park = ser.park || z, pmax = Math.max(1e-9, ...park);
    g.fillStyle = '#1b1e25'; g.fillRect(LW, py, PW, PKH);
    g.fillStyle = COL.park;
    for (let i = 0; i < n; i++) { const v = park[i]; if (v > 0) { const h = Math.max(1, v / pmax * PKH); g.fillRect(X(data.t0 + i * w), py + PKH - h, Math.max(1, X(data.t0 + (i + 1) * w) - X(data.t0 + i * w) + 0.4), h); } }
    // tokens band (uncached input + output)
    const ty = CH + PKH + 4, tk = data.tokens || {}, ti = tk.input || z, to = tk.output || z;
    const tv = z.map((_, i) => (ti[i] || 0) + (to[i] || 0)), tmax = Math.max(1, ...tv);
    head._tmax = tmax;
    g.fillStyle = '#1b1e25'; g.fillRect(LW, ty, PW, TKH);
    g.fillStyle = cv('tokens');
    for (let i = 0; i < n; i++) { const v = tv[i]; if (v > 0) { const h = Math.max(1, v / tmax * TKH); g.fillRect(X(data.t0 + i * w), ty + TKH - h, Math.max(1, X(data.t0 + (i + 1) * w) - X(data.t0 + i * w) + 0.4), h); } }
  }
  // selected day tint
  if (S.day) { const ds = dayFromKey(S.day); g.fillStyle = 'rgba(255,210,74,.07)'; g.fillRect(X(ds), 0, X(addDays(ds, 1)) - X(ds), HH - 6); }
  g.restore();
  // y labels and captions
  g.font = '11px system-ui,sans-serif'; g.textAlign = 'right';
  if (data && head._cap) {
    const cap = head._cap, yv = v => CH - 4 - Math.min(v, cap) / cap * (CH - 10);
    g.fillStyle = '#6f7788';
    for (const k of [0, cap / 2, cap]) g.fillText(String(k), LW - 6, yv(k));
  }
  g.textAlign = 'left'; g.fillStyle = '#a4abb9'; g.fillText('threads in each state', 8, 12);
  if (data) { g.fillStyle = '#6f7788'; g.fillText('peak ' + head._peak.toFixed(0) + (head._peak > head._cap ? ', axis capped' : ''), 8, 27);
    g.fillStyle = '#a4abb9'; g.fillText('tokens in+out', 8, CH + PKH + 4 + TKH / 2); g.fillStyle = '#6f7788'; g.textAlign = 'right'; g.fillText(fmtN(head._tmax) + '/bin', LW - 6, CH + PKH + 4 + TKH / 2); g.textAlign = 'left'; }
  g.fillStyle = '#a4abb9'; g.fillText('parked on S', 8, CH + 2 + PKH / 2);
  // axis
  buildTicks();
  g.fillStyle = '#2a2e38'; g.fillRect(LW, ay, PW, 1);
  g.save(); g.beginPath(); g.rect(LW, ay, PW, HH - ay); g.clip();
  g.textBaseline = 'alphabetic';
  for (const t of ticks) {
    if (t.tier === 'a') {
      g.fillStyle = '#3a3f4c'; g.fillRect(t.x, ay, 1, 4);
      if (t.txt) { g.font = '10.5px system-ui,sans-serif'; g.fillStyle = '#8c93a3'; g.fillText(t.txt, t.x + 2, ay + 17); }
    }
  }
  for (const t of ticks) {
    if (t.tier !== 'b') continue;
    g.fillStyle = t.strong ? '#4a5160' : '#2a2e38'; g.fillRect(t.x, ay, 1, t.strong ? 40 : 6);
    if (t.txt) {
      const sel = S.day === t.key;
      g.font = '600 11px system-ui,sans-serif'; g.fillStyle = sel ? '#ffd24a' : '#e6e8ee'; g.fillText(t.txt, t.lx, ay + 36);
      if (sel || head._hov === t.key) g.fillRect(t.lx, ay + 39, t.w, 1);
    }
  }
  g.restore();
}

// ---------------------------------------------------------------- body
let layout = {H: 200};
function layoutRows() {
  let y = 0; const r = fetched && fetched.rows;
  if (!r) { layout.H = 120; return; }
  for (const p of r.projects) {
    p.y = y; y += PH;
    for (const x of p.rows) {
      x.y = y; y += RH; x.open = S.expanded.has(x.sid);
      x.kids = x.open ? (fetched.kids[x.sid] || []).slice() : [];
      if (S.day) { x.kids.sort(byLd); for (const k of x.kids) k.dim = k.ld == null; }
      if (x.open) for (const k of x.kids) { k.y = y; y += SRH; }
    }
    y += GAP;
  }
  layout.H = Math.max(y + 4, 120);
}
function drawBars(g, iv, base, y, bh, dim, states) {
  const lo = LW, hi = LW + PW;
  for (const v of iv) {
    const x0 = X(base + v[0]), x1 = X(base + v[1]);
    if (x1 < lo || x0 > hi) continue;
    const st = states[v[2]];
    const w = Math.max(x1 - x0, st === 'wait_s' || st === 'harness' ? 0.5 : 1.2);
    g.globalAlpha = (st === 'park' ? 0.55 : st === 'harness' ? 0.8 : 1) * dim;
    g.fillStyle = COL[st];
    if (st === 'wait_s' || st === 'wait_other' || st === 'harness' || st === 'park') g.fillRect(x0, y + bh * 0.3, w, bh * 0.4);
    else g.fillRect(x0, y, w, bh);
  }
  g.globalAlpha = dim;
}
function drawBody() {
  const r = fetched && fetched.rows;
  layoutRows();
  const g = setup(body, W, layout.H);
  g.textBaseline = 'middle';
  if (!r) { g.fillStyle = '#6f7788'; g.font = '13px system-ui,sans-serif'; g.fillText('loading…', LW + 20, 40); return; }
  const states = r.states, base = r.t0, dimA = 0.32;
  r.projects.forEach((p, pi) => {
    g.fillStyle = '#1b1e25'; g.fillRect(0, p.y, W, PH);
    let rh = 0; for (const x of p.rows) rh += RH + (x.open ? x.kids.length * SRH : 0);
    g.fillStyle = pi % 2 ? '#171a20' : '#191c22'; g.fillRect(0, p.y + PH, W, rh);
  });
  if (S.day) { const ds = dayFromKey(S.day); g.fillStyle = 'rgba(255,210,74,.07)'; g.fillRect(X(ds), 0, X(addDays(ds, 1)) - X(ds), layout.H); }
  for (const t of ticks) if (t.tier === 'b' && t.strong) { g.fillStyle = '#ffffff0d'; g.fillRect(t.x, 0, 1, layout.H); }
  const trunc = (t, mw) => { let s = t; while (s.length > 3 && g.measureText(s).width > mw) s = s.slice(0, -2); return s !== t ? s.trimEnd() + '…' : s; };
  // bars first, clipped to the plot; then the label column over them
  g.save(); g.beginPath(); g.rect(LW, 0, PW, layout.H); g.clip();
  for (const p of r.projects) for (const x of p.rows) {
    const dim = (p.dim || x.dim) ? dimA : 1; g.globalAlpha = dim;
    const bh = x.nsub && !x.open ? 10 : 14;
    drawBars(g, x.iv, base, x.y + 3, bh, dim, states);
    if (!x.open) for (const v of x.sub) {
      const x0 = X(base + v[0]), x1 = X(base + v[1]), h = Math.max(1.5, Math.min(v[2], 8));
      g.fillStyle = COL[states[v[3]]]; g.fillRect(x0, x.y + RH - 2 - h, Math.max(x1 - x0, 1), h);
    }
    if (x.open) for (const k of x.kids) { const kd = (dim < 1 || k.dim) ? dimA : 1; g.globalAlpha = kd; drawBars(g, k.iv, base, k.y + 3, 10, kd, states); }
  }
  g.restore(); g.globalAlpha = 1;
  g.fillStyle = '#14161b'; g.fillRect(0, 0, LW, layout.H);
  r.projects.forEach((p, pi) => {
    g.fillStyle = '#1b1e25'; g.fillRect(0, p.y, LW, PH);
    let rh = 0; for (const x of p.rows) rh += RH + (x.open ? x.kids.length * SRH : 0);
    g.fillStyle = pi % 2 ? '#171a20' : '#191c22'; g.fillRect(0, p.y + PH, LW, rh);
  });
  for (const p of r.projects) {
    g.globalAlpha = p.dim ? dimA : 1;
    g.font = '600 13px system-ui,sans-serif'; g.textAlign = 'left'; g.fillStyle = '#e6e8ee';
    const hw = g.measureText(fmtH(p.wall)).width;
    const nm = trunc(p.name, LW - 30 - hw); g.fillText(nm, 8, p.y + PH / 2);
    const nw = g.measureText(nm).width;
    g.font = '12px system-ui,sans-serif'; g.fillStyle = '#a4abb9'; g.fillText(fmtH(p.wall), 8 + nw + 10, p.y + PH / 2);
    for (const x of p.rows) {
      g.globalAlpha = (p.dim || x.dim) ? dimA : 1;
      g.font = '11.5px system-ui,sans-serif'; g.textAlign = 'left';
      const can = x.nsub > 0;
      const lab = x.agg ? aggLabel(x.agg) : x.title;
      const suf = can ? '  [' + x.nsub + ' sub]' : '';
      g.fillStyle = x.agg ? '#6f7788' : '#a4abb9';
      const hrs = fmtW(x.wall), hw2 = g.measureText(hrs).width;
      g.fillText((can ? (x.open ? '▾ ' : '▸ ') : '') + trunc(lab, LW - hw2 - 44 - g.measureText(suf).width) + suf, can ? 8 : 16, x.y + RH / 2);
      g.textAlign = 'right'; g.fillStyle = '#6f7788'; g.fillText(hrs, LW - 8, x.y + RH / 2); g.textAlign = 'left';
      if (x.open) for (const k of x.kids) {
        g.globalAlpha = (p.dim || x.dim || k.dim) ? dimA : 1;
        g.font = '11px system-ui,sans-serif';
        const pre = fmtT(k.t0) + '  ';
        g.fillStyle = '#6f7788'; g.fillText(pre, 30, k.y + SRH / 2);
        const pw = g.measureText(pre).width;
        g.fillStyle = '#8c93a3'; g.fillText(trunc(k.title, LW - 44 - pw), 30 + pw, k.y + SRH / 2);
      }
    }
  }
  g.globalAlpha = 1;
}
const aggLabel = a => [a.brief ? a.brief + ' brief' : '', a.more ? a.more + ' more' : ''].filter(Boolean).join(' + ') + ' sessions';
function draw() {
  W = Math.max(900, document.documentElement.clientWidth) - 2 * PAD; PW = W - LW;
  drawHead(); drawBody();
  $('range').textContent = `${fmtT(S.t0)} to ${fmtT(S.t1)} · ${fmtD(S.t1 - S.t0)} (${TZ})`;
  presetsOn();
}

// ---------------------------------------------------------------- interaction
function setView(t0, t1) {
  let span = t1 - t0;
  span = Math.min(MAX_SPAN, Math.max(MIN_SPAN, span));
  const c = (t0 + t1) / 2;
  S.t0 = c - span / 2; S.t1 = c + span / 2;
  saveHash(); scheduleLoad(); redraw();
}
function zoomAt(tc, f) { setView(tc - (tc - S.t0) * f, tc + (S.t1 - tc) * f); }
function onWheel(e, c) {
  const rc = c.getBoundingClientRect(), mx = e.clientX - rc.left;
  if (e.shiftKey && Math.abs(e.deltaX) < 1) return;   // shift+wheel: native page scroll
  if (mx < LW) return;                                // over the labels: native scroll
  e.preventDefault();
  const k = e.deltaMode === 1 ? 16 : 1;
  if (Math.abs(e.deltaX) > Math.abs(e.deltaY)) { const dt = e.deltaX * k / PW * (S.t1 - S.t0); setView(S.t0 + dt, S.t1 + dt); return; }
  zoomAt(T(mx), Math.exp(e.deltaY * k * 0.0018));
}
let drag = null;
function onDown(e, c) {
  const rc = c.getBoundingClientRect();
  if (e.button !== 0 || e.clientX - rc.left < LW) return;
  drag = {x: e.clientX, t0: S.t0, t1: S.t1, moved: false, c};
  c.setPointerCapture(e.pointerId);
}
function onMove(e) {
  if (!drag) return;
  const dx = e.clientX - drag.x;
  if (Math.abs(dx) > 3) drag.moved = true;
  if (!drag.moved) return;
  const dt = -dx / PW * (drag.t1 - drag.t0);
  S.t0 = drag.t0 + dt; S.t1 = drag.t1 + dt;
  tip.style.display = 'none';
  saveHash(); scheduleLoad(); redraw();
}
function onUp() { if (drag) { const m = drag.moved; drag.c.style.cursor = ''; setTimeout(() => { drag = null; }, 0); suppress = m; setTimeout(() => { suppress = false; }, 0); } }
let suppress = false;
for (const [c, id] of [[head, 'head'], [body, 'body']]) {
  c.addEventListener('wheel', e => onWheel(e, c), {passive: false});
  c.addEventListener('pointerdown', e => onDown(e, c));
  c.addEventListener('pointermove', onMove);
  c.addEventListener('pointerup', onUp);
  c.addEventListener('pointercancel', onUp);
  c.addEventListener('dblclick', e => {
    const rc = c.getBoundingClientRect(), mx = e.clientX - rc.left;
    if (mx < LW) return;
    const ds = dayStart(T(mx)); setView(ds, addDays(ds, 1));
  });
}
function setDay(key) { S.day = (key === S.day || !key) ? null : key; saveHash(); scheduleLoad(0); redraw(); }
head.addEventListener('click', e => {
  if (suppress) return;
  const rc = head.getBoundingClientRect(), t = dateLabelAt(e.clientX - rc.left, e.clientY - rc.top);
  if (t) setDay(t.key);
});
function rowAt(my) {
  const r = fetched && fetched.rows; if (!r) return {};
  for (const p of r.projects) {
    if (my >= p.y && my < p.y + PH) return {p};
    for (const x of p.rows) {
      if (my >= x.y && my < x.y + RH) return {p, x};
      if (x.open) for (const k of x.kids) if (my >= k.y && my < k.y + SRH) return {p, x, k};
    }
  }
  return {};
}
body.addEventListener('click', e => {
  if (suppress) return;
  const rc = body.getBoundingClientRect(), {x, k} = rowAt(e.clientY - rc.top);
  if (x && !k && x.nsub > 0 && e.clientX - rc.left < LW) {
    S.expanded.has(x.sid) ? S.expanded.delete(x.sid) : S.expanded.add(x.sid);
    saveHash(); fetched.key = ''; scheduleLoad(0); redraw();
  }
});
addEventListener('keydown', e => { if (e.key === 'Escape' && S.day) setDay(null); });

const tipShow = (e, html) => {
  tip.innerHTML = html; tip.style.display = 'block';
  const w = tip.offsetWidth, h = tip.offsetHeight;
  tip.style.left = Math.min(e.clientX + 14, innerWidth - w - 8) + 'px';
  tip.style.top = Math.min(e.clientY + 14, innerHeight - h - 8) + 'px';
};
const esc = s => String(s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
function pick(iv, base, t, tol) {
  let best = null, bi = false;
  for (const v of iv) {
    const a = base + v[0], b = base + v[1];
    if (t >= a - tol && t <= b + tol) {
      const ins = t >= a && t <= b;
      if (!best || (ins && !bi) || (ins && bi && v[2] < best[2])) { best = v; bi = ins; }
    }
  }
  return best;
}
function barHtml(title, v, r, cs) {
  const st = r.states[v[2]], a = r.t0 + v[0], b = r.t0 + v[1];
  const binned = cs != null;
  return `<b>${esc(title)}</b><div><span style="color:${COL[st]}">■</span> ${LBL[st]}${v[3] ? ' · ' + esc(v[3]) : ''}</div>` +
    `<div class="m">${fmtT(a, b - a < 3600)}<br>${fmtD(b - a)}${binned ? ' (drawn at ' + fmtD(cs) + ' resolution; zoom in for exact states)' : ''}</div>`;
}
body.addEventListener('mousemove', e => {
  if (drag && drag.moved) return;
  const rc = body.getBoundingClientRect(), mx = e.clientX - rc.left, my = e.clientY - rc.top;
  const r = fetched && fetched.rows; if (!r) return;
  const {p, x, k} = rowAt(my); let html = null;
  body.style.cursor = mx >= LW ? 'grab' : x && x.nsub && !k ? 'pointer' : 'default';
  if (p && !x) {
    const h = s => fmtH(p.st[s] || 0);
    html = `<b>${esc(p.name)}</b><div class="m">wall ${fmtH(p.wall)} (time any thread was active)<br>agent-hours ${fmtH(p.agent)} (threads added up)<br>${p.roots} sessions, ${p.n_sub} subagent threads</div>` +
      `<div class="m">agent-hours by state: model ${h('inference')}, tools ${h('tool')}, background ${h('wait_background')}<br>not counted: waiting on S ${h('wait_s')}, parked ${h('park')}</div>`;
  } else if (x) {
    if (mx < LW) {
      html = x.agg ? `<b>${esc(aggLabel(x.agg))}</b><div class="m">sessions under 2 min active with no subagents, plus any beyond the row limit; wall ${fmtH(x.wall)}, agent-hours ${fmtH(x.agent)}</div>`
        : k ? `<b>${esc(k.title)}</b><div class="m">subagent, wall ${fmtD(k.wall)}</div>`
        : `<b>${esc(x.title)}</b><div class="m">${esc(x.svc)}${x.kind === 'interactive' ? '' : ' · ' + esc(x.kind)}<br>wall ${fmtD(x.wall)}, agent-hours ${fmtD(x.agent)} in this window${x.nsub ? '<br>' + x.nsub + ' subagents: click to ' + (x.open ? 'collapse' : 'expand') : ''}</div>`;
    } else {
      const t = T(mx), tol = 6 / PW * (S.t1 - S.t0);
      if (k) { const v = pick(k.iv, r.t0, t, tol); if (v) html = barHtml(k.title, v, r, k.cs); }
      else {
        if (!x.open && x.sub.length && my > x.y + RH - 12) {
          const v = x.sub.find(v => t >= r.t0 + v[0] && t < r.t0 + v[1]);
          if (v) html = `<b>${v[2]} subagent${v[2] > 1 ? 's' : ''} active</b><div class="m">mostly ${LBL[r.states[v[3]]]}<br>${fmtT(r.t0 + v[0])}</div>`;
        }
        if (!html) { const v = pick(x.iv, r.t0, t, tol); if (v) html = barHtml(x.agg ? aggLabel(x.agg) : x.title, v, r, x.cs); }
      }
    }
  }
  if (html) tipShow(e, html); else tip.style.display = 'none';
});
body.addEventListener('mouseleave', () => { tip.style.display = 'none'; });
head.addEventListener('mousemove', e => {
  if (drag && drag.moved) return;
  const rc = head.getBoundingClientRect(), mx = e.clientX - rc.left, my = e.clientY - rc.top;
  const lt = dateLabelAt(mx, my), hv = lt ? lt.key : null;
  head.style.cursor = lt ? 'pointer' : mx >= LW ? 'grab' : 'default';
  if (hv !== head._hov) { head._hov = hv; redraw(); }
  if (lt) { tip.style.display = 'none'; return; }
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
head.addEventListener('mouseleave', () => { tip.style.display = 'none'; if (head._hov) { head._hov = null; redraw(); } });

// ---------------------------------------------------------------- controls
const PRESETS = [['1d', '1d'], ['7d', '7d'], ['30d', '30d'], ['90d', '90d'], ['all', 'all']];
const presetsEl = $('presets');
for (const [lab, r] of PRESETS) {
  const b = document.createElement('button'); b.textContent = lab; b.dataset.r = r;
  b.onclick = () => { setRange(r); S.day = null; saveHash(); scheduleLoad(0); redraw(); };
  presetsEl.appendChild(b);
}
function presetsOn() {
  const span = S.t1 - S.t0, near = Math.abs(Date.now() / 1000 - S.t1) < 120;
  for (const b of presetsEl.children) {
    const m = /^(\d+)d$/.exec(b.dataset.r);
    b.classList.toggle('on', !!m && near && Math.abs(span - 86400 * +m[1]) < 5);
  }
}
$('filter').addEventListener('input', e => {
  clearTimeout(filterTimer);
  filterTimer = setTimeout(() => { S.text = e.target.value.trim(); saveHash(); if (fetched) fetched.key = ''; scheduleLoad(0); }, 350);
});
$('legend').innerHTML = [['inference', 'model working'], ['tool', 'tools'], ['wait_background', 'background job'], ['wait_s', 'waiting on S'],
  ['park', 'parked on S (30 min+)'], ['subagent', 'waiting on subagent'], ['wait_other', 'other']]
  .map(([k, t]) => `<span><i style="background:${COL[k]}"></i>${t}</span>`).join('');
addEventListener('resize', redraw);
addEventListener('hashchange', () => { readHash(); if (fetched) fetched.key = ''; scheduleLoad(0); redraw(); });

(async function init() {
  try { S.meta = await (await fetch('/api/meta')).json(); } catch (e) { S.meta = null; }
  if (S.meta && S.meta.projects) { $('projects').innerHTML = S.meta.projects.map(p => `<option value="${esc(p.name)}">`).join(''); }
  readHash(); writeHash();
  redraw(); load();
})();
