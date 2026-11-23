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

const edit = { name: "edit", parameters: { type: "object", required: ["path", "edits"],
  properties: { path: { type: "string" }, edits: { type: "array" } } } };
test("structured values keep their JSON quotes", () => {
  const want = [{ oldText: "a", newText: "b" }];
  assert.deepEqual(parseCall(edit, 'f edits=[{"oldText":"a","newText":"b"}]').args, { path: "f", edits: want });
  assert.deepEqual(parseCall(edit, `f edits='[{"oldText":"a b","newText":"c"}]'`).args.edits, [{ oldText: "a b", newText: "c" }]);
});
test("numbers must be finite and integers whole", () => {
  assert.match(parseCall(read, "a offset=Infinity").error, /expected integer/);
  assert.match(parseCall(read, "a offset=1.5").error, /expected integer/);
  assert.deepEqual(parseCall(bash, "x timeout=1.5").args, { command: "x", timeout: 1.5 });
  assert.match(parseCall(bash, "x timeout=Infinity").error, /expected number/);
});
test("bashTool needs a real shell-tool name", () => {
  const show = { name: "show_status", parameters: { type: "object", required: ["what"], properties: { what: { type: "string" } } } };
  assert.equal(bashTool([show, bash]).name, "bash");
  assert.equal(bashTool([show]), null);
  assert.equal(bashTool([{ ...bash, name: "run_command" }]).name, "run_command");
});
