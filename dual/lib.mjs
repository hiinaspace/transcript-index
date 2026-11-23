// Pure helpers for ip (no dependencies, unit-testable): loopback check, terminal-safe text,
// streaming-delay budget, prefix comparison.

/** True for http(s) URLs whose host is localhost, 127.0.0.0/8 or ::1. */
export function isLoopbackUrl(s) {
  let u;
  try { u = new URL(s); } catch { return false; }
  if (u.protocol !== "http:" && u.protocol !== "https:") return false;
  const h = u.hostname.replace(/^\[|\]$/g, "").toLowerCase();
  return h === "localhost" || h === "::1" || /^127(?:\.\d{1,3}){3}$/.test(h);
}

/**
 * Make seat-provided text safe to print: ESC and the other C0/C1 controls (except \n and \t)
 * become visible symbols, \r\n becomes \n, bidi overrides are replaced. Apply before adding
 * ip's own styling.
 */
export function sanitize(s) {
  return String(s ?? "")
    .replace(/\r\n/g, "\n")
    .replace(/[\u0000-\u0008\u000b-\u001f]/g, (c) => String.fromCharCode(0x2400 + c.charCodeAt(0)))
    .replace(/\u007f/g, "␡")
    .replace(/[\u0080-\u009f]/g, (c) => `\\x${c.charCodeAt(0).toString(16)}`)
    .replace(/[‎‏‪-‮⁦-⁩]/g, "�");
}

/** sanitize every string (values and keys) in parsed JSON. */
export function sanitizeDeep(v) {
  if (typeof v === "string") return sanitize(v);
  if (Array.isArray(v)) return v.map(sanitizeDeep);
  if (v && typeof v === "object") return Object.fromEntries(Object.entries(v).map(([k, x]) => [sanitize(k), sanitizeDeep(x)]));
  return v;
}

/**
 * Per-chunk streaming delay (ms) for a reply. The seat sleeps this long for every 3 chars of text
 * and every 9 chars of arguments, so the budget counts both; large replies get none. Only text
 * replies (with or without calls) stream slowly, as before.
 */
export function delayFor(text, calls) {
  const argLens = calls.map((c) => JSON.stringify(c.args).length);
  const total = text.length + argLens.reduce((a, b) => a + b, 0);
  if (!text.length || total > 600) return 0;
  const chunks = Math.ceil(text.length / 3) + calls.length + argLens.reduce((a, n) => a + Math.ceil(n / 9), 0);
  return Math.min(40, Math.max(2, Math.round(1500 / chunks)));
}

/** Length of the common prefix of two message lists (structural equality). */
export function commonPrefix(a, b) {
  let n = 0;
  while (n < a.length && n < b.length && JSON.stringify(a[n]) === JSON.stringify(b[n])) n++;
  return n;
}
