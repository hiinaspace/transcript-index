import test from "node:test";
import assert from "node:assert/strict";
import { isLoopbackUrl, sanitize, sanitizeDeep, delayFor, commonPrefix } from "../lib.mjs";

test("loopback only", () => {
  for (const u of ["http://127.0.0.1:8791", "http://localhost:1", "http://[::1]:9", "http://127.1.2.3/x"]) assert.ok(isLoopbackUrl(u), u);
  for (const u of ["http://example.com", "http://127.0.0.1.evil.example", "http://192.168.1.2", "ftp://127.0.0.1", "nope", "http://0.0.0.0:1"]) assert.ok(!isLoopbackUrl(u), u);
});
test("sanitize makes controls visible and keeps newline and tab", () => {
  const out = sanitize("a\x1b[2Jb\x07c\r\nd\te\u009bf‮g\x7f");
  assert.ok(!/[\x00-\x08\x0b-\x1f\x7f-\x9f‮]/.test(out), JSON.stringify(out));
  assert.ok(out.includes("\n") && out.includes("\t"));
  assert.ok(out.includes("␛[2J"));
  assert.deepEqual(sanitizeDeep({ "k\x1b": ["v\x1b", 3] }), { "k␛": ["v␛", 3] });
});
test("delay budget counts arguments and skips big or call-only replies", () => {
  assert.equal(delayFor("", [{ args: { a: 1 } }]), 0);
  assert.equal(delayFor("hello", []), Math.min(40, Math.round(1500 / 2)));
  assert.equal(delayFor("hi", [{ args: { content: "x".repeat(100000) } }]), 0);
  assert.ok(delayFor("x".repeat(300), [{ args: { p: "y".repeat(200) } }]) < delayFor("x".repeat(300), []));
  assert.equal(delayFor("x".repeat(601), []), 0);
});
test("commonPrefix is structural", () => {
  assert.equal(commonPrefix([{ a: 1 }, { b: 2 }], [{ a: 1 }, { b: 3 }, 1]), 1);
  assert.equal(commonPrefix([], [1]), 0);
});
