// Loads the time helpers out of tix/web/app.js and checks every day of 2026 and 2027.
const fs = require('fs'), vm = require('vm'), path = require('path');
const src = fs.readFileSync(path.join(__dirname, '../../tix/web/app.js'), 'utf8');
const a = src.indexOf('// ---------------------------------------------------------------- time helpers');
const b = src.indexOf('// ---------------------------------------------------------------- state and URL hash');
if (a < 0 || b < a) { console.log('markers not found'); process.exit(2); }
const ctx = {Intl, Date, Math, String, Number, Object, console};
vm.createContext(ctx);
vm.runInContext('const TZ = "America/Denver";\n' + src.slice(a, b) +
  '\nthis.api = {parts, offAt, localMidnight, dayStart, addDays, dayKey, dayFromKey, fmtT};', ctx);
const A = ctx.api;
const WD = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'], MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const p2 = n => String(n).padStart(2, '0');
let bad = 0, n = 0;
const fail = m => { if (bad++ < 10) console.log('FAIL', m); };
for (const y of [2026, 2027]) for (let m = 0; m < 12; m++) for (let d = 1; d <= new Date(Date.UTC(y, m + 1, 0)).getUTCDate(); d++) {
  n++;
  const mid = A.localMidnight(y, m, d), key = `${y}-${p2(m + 1)}-${p2(d)}`;
  if (A.dayKey(mid + 3600) !== key) fail(`dayKey ${key} -> ${A.dayKey(mid + 3600)}`);
  if (A.dayStart(mid + 3600) !== mid) fail(`dayStart ${key}`);
  if (A.dayFromKey(key) !== mid) fail(`dayFromKey ${key}`);
  const o = A.parts(mid + 12 * 3600);
  if (o.mi !== m || o.d !== d || o.y !== y) fail(`parts ${key} -> ${o.y} ${o.mi} ${o.d}`);
  if (o.weekday !== WD[new Date(Date.UTC(y, m, d)).getUTCDay()]) fail(`weekday ${key} ${o.weekday}`);
  if (o.month !== MON[m]) fail(`month name ${key} ${o.month}`);
  const nxt = A.addDays(mid, 1), e = new Date(Date.UTC(y, m, d + 1));
  if (A.dayKey(nxt + 3600) !== `${e.getUTCFullYear()}-${p2(e.getUTCMonth() + 1)}-${p2(e.getUTCDate())}`) fail(`addDays ${key}`);
}
console.log(bad ? `${bad} failures in ${n} days` : `ok ${n} days`);
process.exit(bad ? 1 : 0);
