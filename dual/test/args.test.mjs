import test from "node:test";
import assert from "node:assert/strict";
import { parseCall, tokenize, usage, bashTool } from "../args.mjs";

const read = { name: "read", parameters: { type: "object", required: ["path"],
  properties: { path: { type: "string" }, offset: { type: "integer" }, limit: { type: "integer" } } } };
const bash = { name: "bash", parameters: { type: "object", required: ["command"],
  properties: { command: { type: "string" }, timeout: { type: "number" } } } };

test("positional fills the first required string", () => {
  assert.deepEqual(parseCall(read, "notes.txt").args, { path: "notes.txt" });
});
test("key=value coerces by schema type", () => {
  assert.deepEqual(parseCall(read, "a.txt offset=10 limit=5").args, { path: "a.txt", offset: 10, limit: 5 });
});
test("quoted positional with spaces and quoted value", () => {
  assert.deepEqual(parseCall(read, '"my file.txt" offset="3"').args, { path: "my file.txt", offset: 3 });
});
test("raw JSON accepted, bad JSON reported", () => {
  assert.deepEqual(parseCall(read, '{"path":"x"}').args, { path: "x" });
  assert.match(parseCall(read, "{oops").error, /bad JSON/);
});
test("missing required and unknown key as text", () => {
  assert.match(parseCall(read, "offset=1").error, /missing path/);
  assert.deepEqual(parseCall(bash, "echo a=b").args, { command: "echo a=b" });
});
test("bad number", () => {
  assert.match(parseCall(read, "a offset=x").error, /expected integer/);
});
test("usage and bashTool", () => {
  assert.equal(usage(read), "/read <path> [offset=<integer>] [limit=<integer>]");
  assert.equal(bashTool([read, bash]).name, "bash");
  assert.equal(bashTool([read]), null);
  assert.equal(tokenize("a 'b c' d").length, 3);
});
