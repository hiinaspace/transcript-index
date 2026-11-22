// Viewer perf gate: loads `tix serve` over a synthetic store (>= 20k sessions over a year),
// scripts zoom / pan / scroll gestures at a 90-day and an all-history range, and reports
//   - draw time per frame (the page's own draw(), wrapped from outside), p50 / p95 / max
//   - rAF frame interval during the gestures
//   - size of every /api response (decoded JSON bytes and bytes on the wire)
// Gate (exit 1 when --gate and it fails): p95 draw < 8 ms, no response over 300 KB.
//
//   node tests/js/perf.js --db perf.db [--mode new|old] [--tix DIR] [--gate] [--json out.json]
// `--mode old` drives the pre-viewer2 page (wheel on the rows canvas); `--tix DIR` serves that tree.
// Environment: PLAYWRIGHT (path of the playwright module, default `playwright`), CHROMIUM
// (browser executable, default: playwright's own). Not Firefox: only Chromium is exercised.
'use strict';
const {spawn, spawnSync} = require('child_process');
const fs = require('fs'), path = require('path'), net = require('net');
const arg = (k, d) => { const i = process.argv.indexOf('--' + k); return i < 0 ? d : (process.argv[i + 1] && !process.argv[i + 1].startsWith('--') ? process.argv[i + 1] : true); };
const repo = path.resolve(__dirname, '../..');
const dbPath = path.resolve(arg('db', '/tmp/tix-perf.db'));
const mode = arg('mode', 'new'), tixDir = path.resolve(arg('tix', repo));
const {chromium} = require(process.env.PLAYWRIGHT || 'playwright');

const sleep = ms => new Promise(r => setTimeout(r, ms));
const pct = (a, p) => { if (!a.length) return NaN; const s = [...a].sort((x, y) => x - y); return s[Math.min(s.length - 1, Math.floor(p * s.length))]; };
const freePort = () => new Promise(res => { const s = net.createServer(); s.listen(0, '127.0.0.1', () => { const p = s.address().port; s.close(() => res(p)); }); });

async function main() {
  if (!fs.existsSync(dbPath)) {
    const r = spawnSync('uv', ['run', 'python', path.join(repo, 'tests/perfdb.py'), dbPath], {cwd: repo, stdio: 'inherit'});
    if (r.status) process.exit(2);
  }
  const port = await freePort();
  const code = `import sys; sys.argv=['tix','--db',${JSON.stringify(dbPath)},'serve','--port','${port}']; from tix.cli import main; main()`;
  const srv = spawn('uv', ['run', '--no-project', 'python', '-c', code], {cwd: tixDir, stdio: ['ignore', 'ignore', 'pipe']});
  let serr = ''; srv.stderr.on('data', d => { serr += d; });
  const base = `http://127.0.0.1:${port}`;
  for (let i = 0; ; i++) {
    try { if ((await fetch(base + '/api/meta')).ok) break; } catch (e) { /* not up yet */ }
    if (i > 100) { console.error('server did not start\n' + serr); srv.kill(); process.exit(2); }
    await sleep(200);
  }
  const results = [];
  let browser = null;
  try {   // the server is already up: every exit path, a failed browser launch included, stops it
    browser = await chromium.launch({executablePath: process.env.CHROMIUM || undefined, args: ['--no-sandbox']});
    for (const range of ['90d', 'all']) results.push(await runRange(browser, base, range));
  } finally { if (browser) await browser.close(); srv.kill(); }
  report(results);
}

async function runRange(browser, base, range) {
  const page = await browser.newPage({viewport: {width: 1440, height: 900}});
  const sizes = [], pend = [], bad = [];
  page.on('response', r => {
    const u = new URL(r.url());
    if (!u.pathname.startsWith('/api/')) return;
    if (!r.ok()) bad.push(`${r.status()} ${u.pathname}${u.search.slice(0, 60)}`);
    pend.push(r.body().then(b => sizes.push({ep: u.pathname, bytes: b.length, wire: +(r.headers()['content-length'] || 0), ms: 0})).catch(() => {}));
  });
  const errs = [];
  page.on('pageerror', e => errs.push(String(e)));
  await page.goto(`${base}/#range=${range}`);
  await page.waitForFunction(() => /threads/.test(document.getElementById('status').textContent), null, {timeout: 120000});
  await sleep(500);
  await page.evaluate(() => {
    const d = window.draw; window.__ms = []; window.__frames = [];
    window.draw = function () { const t = performance.now(); const r = d.apply(this, arguments); window.__ms.push(performance.now() - t); return r; };
    let last = performance.now();
    const tick = t => { window.__frames.push(t - last); last = t; requestAnimationFrame(tick); };
    requestAnimationFrame(tick);
  });
  const nLoad = sizes.length;
  // settled = not loading; an error status (the viewer writes API failures there) fails the gate
  const settle = async () => {
    await sleep(900);
    await page.waitForFunction(() => !/loading/.test(document.getElementById('status').textContent), null, {timeout: 120000});
    const st = await page.evaluate(() => { const s = document.getElementById('status'); return s.className === 'err' ? s.textContent : ''; });
    if (st) bad.push('status: ' + st);
  };
  const m = page.mouse;
  const phases = {};
  const mark = async name => { phases[name] = await page.evaluate(() => { const o = {ms: window.__ms.slice(), fr: window.__frames.slice(), sec: window.__sec ? Object.fromEntries(Object.entries(window.__sec).map(([k, v]) => [k, v.splice(0)])) : {}}; window.__ms = []; window.__frames = []; return o; }); };

  if (mode === 'old') {
    const cv = await page.locator('#c').boundingBox();
    const x = cv.x + 700, y = 600;
    await m.move(x, y);
    for (let i = 0; i < 12; i++) { await m.wheel(0, -120); await sleep(40); }
    await mark('zoom in'); await settle();
    for (let i = 0; i < 12; i++) { await m.wheel(0, 120); await sleep(40); }
    await mark('zoom out'); await settle();
    await m.down();
    for (let i = 1; i <= 30; i++) { await m.move(x - i * 12, y); await sleep(16); }
    await m.up();
    await mark('pan'); await settle();
    for (let i = 0; i < 8; i++) { await m.move(x + i * 17, y + (i % 3) * 20); await sleep(16); }
    await mark('hover');
  } else {
    const ov = await page.locator('#ov').boundingBox();
    const st = await page.evaluate(() => window.__tix());
    const wx = ov.x + st.win[0] + 10;   // inside the window rectangle
    const oy = ov.y + ov.height / 2;
    await m.move(Math.min(wx, ov.x + ov.width - 30), oy);
    for (let i = 0; i < 12; i++) { await m.wheel(0, -120); await sleep(40); }
    await mark('zoom in'); await settle();
    for (let i = 0; i < 12; i++) { await m.wheel(0, 120); await sleep(40); }
    await mark('zoom out'); await settle();
    const s2 = await page.evaluate(() => window.__tix());
    const cx = ov.x + (s2.win[0] + s2.win[1]) / 2;
    await m.move(cx, oy); await m.down();
    for (let i = 1; i <= 30; i++) { await m.move(cx - i * 8, oy); await sleep(16); }
    await m.up();
    await mark('pan'); await settle();
    const rows = await page.locator('#c').boundingBox();
    await m.move(rows.x + 700, Math.min(rows.y + 300, 800));
    for (let i = 0; i < 14; i++) { await m.wheel(0, 150); await sleep(30); }
    for (let i = 0; i < 14; i++) { await m.wheel(0, -150); await sleep(30); }
    await mark('scroll rows');
    for (let i = 0; i < 8; i++) { await m.move(rows.x + 400 + i * 17, 500 + (i % 3) * 20); await sleep(16); }
    await mark('hover');
  }
  await Promise.all(pend);
  const level = await page.evaluate(() => document.getElementById('status').textContent);
  await page.close();
  return {range, phases, sizes, nLoad, errs, bad, status: level};
}

function report(results) {
  let fail = false;
  const out = {mode, results: []};
  for (const r of results) {
    console.log(`\n== ${mode} page, range ${r.range} ==  (${r.status})`);
    console.log('phase          draws   p50 ms   p95 ms   max ms | rAF p95 ms');
    const all = [];
    for (const [name, p] of Object.entries(r.phases)) {
      all.push(...p.ms);
      if (p.sec) console.log('   sections max ms: ' + Object.entries(p.sec).map(([k, v]) => `${k} ${Math.max(0, ...v).toFixed(1)}`).join(', '));
    console.log(`${name.padEnd(14)} ${String(p.ms.length).padStart(5)} ${pct(p.ms, .5).toFixed(2).padStart(8)} ${pct(p.ms, .95).toFixed(2).padStart(8)} ${Math.max(0, ...p.ms).toFixed(2).padStart(8)} | ${pct(p.fr, .95).toFixed(1).padStart(8)}`);
    }
    const p95 = pct(all, .95);
    const big = r.sizes.reduce((a, b) => (b.bytes > a.bytes ? b : a), {bytes: 0, ep: '-'});
    console.log(`ALL gestures   ${String(all.length).padStart(5)} ${pct(all, .5).toFixed(2).padStart(8)} ${p95.toFixed(2).padStart(8)} ${Math.max(0, ...all).toFixed(2).padStart(8)}`);
    const byEp = {};
    for (const s of r.sizes) { const e = (byEp[s.ep] ||= {n: 0, max: 0, wire: 0}); e.n++; e.max = Math.max(e.max, s.bytes); e.wire = Math.max(e.wire, s.wire); }
    console.log('responses (decoded max KB / wire max KB / count): ' + Object.entries(byEp).map(([k, v]) => `${k} ${(v.max / 1024).toFixed(0)}/${(v.wire / 1024).toFixed(0)}/${v.n}`).join(', '));
    const ok = p95 < 8 && big.bytes <= 300 * 1024 && !r.errs.length && !r.bad.length;
    console.log(`gate: p95 draw ${p95.toFixed(2)} ms (< 8), largest response ${(big.bytes / 1024).toFixed(0)} KB ${big.ep} (<= 300), page errors ${r.errs.length}, failed API responses ${r.bad.length}: ${ok ? 'PASS' : 'FAIL'}`);
    if (r.errs.length) console.log(r.errs.slice(0, 3).join('\n'));
    if (r.bad.length) console.log(r.bad.slice(0, 3).join('\n'));
    if (!ok) fail = true;
    out.results.push({range: r.range, p95, maxResp: big.bytes, byEp, phases: Object.fromEntries(Object.entries(r.phases).map(([k, v]) => [k, {n: v.ms.length, p50: pct(v.ms, .5), p95: pct(v.ms, .95), max: Math.max(0, ...v.ms), rafp95: pct(v.fr, .95)}]))});
  }
  const j = arg('json', null); if (j && j !== true) fs.writeFileSync(j, JSON.stringify(out, null, 1));
  if (arg('gate', false) && fail) process.exit(1);
}
main().catch(e => { console.error(e); process.exit(2); });
