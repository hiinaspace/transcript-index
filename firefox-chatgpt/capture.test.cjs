const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const {test} = require("node:test");

const id = "00000000-0000-4000-8000-000000000001";
const source = fs.readFileSync(__dirname + "/popup.js", "utf8");

function fixture(path, {streaming = false, origin = "https://chatgpt.com"} = {}) {
  const user = {dataset: {messageAuthorRole: "user"}, innerText: "Where did we discuss this?"};
  const answer = {dataset: {messageAuthorRole: "assistant"}, innerText: "Copy button"};
  const prose = {
    parentElement: {closest: () => null},
    getClientRects: () => [1],
    innerText: "a".repeat(21000) + "\nDistinguishing end phrase",
  };
  user.querySelectorAll = () => [];
  answer.querySelectorAll = () => [prose];
  user.getClientRects = answer.getClientRects = () => [1];
  const main = {querySelector: () => null, querySelectorAll: () => [user, answer]};
  const context = {
    window: {addEventListener() {}},
    document: {title: "Fixture", querySelector: selector => selector === "main" ? main : streaming},
    location: {origin, pathname: path},
  };
  vm.createContext(context);
  vm.runInContext(source, context);
  return context.captureConversation;
}

test("captures a project chat and keeps the full answer", () => {
  const capture = fixture("/g/p-test/c/" + id)();
  assert.equal(capture.id, id);
  assert.equal(capture.messages[0].role, "user");
  assert.equal(capture.messages[1].role, "assistant");
  assert.match(capture.messages[1].text, /Distinguishing end phrase$/);
  assert.doesNotMatch(capture.messages[1].text, /Copy button/);
});

test("rejects a pending answer, a share link, and another origin", () => {
  assert.throws(fixture("/c/" + id, {streaming: true}), /finish/);
  assert.throws(fixture("/share/" + id), /saved chat/);
  assert.throws(fixture("/c/" + id, {origin: "https://example.org"}), /saved chat/);
});

test("shows the save result or native host error in the popup", async () => {
  const status = {textContent: "Reading this chat…"};
  const tab = {id: 1, url: "https://chatgpt.com/c/" + id};
  const capture = fixture("/c/" + id)();
  const browser = {
    tabs: {query: async () => [tab]},
    scripting: {executeScript: async () => [{result: capture}]},
    runtime: {sendNativeMessage: async (name, payload) => {
      assert.equal(name, "tix_chatgpt");
      assert.equal(payload, capture);
      assert.equal(status.textContent, "Writing to tix…");
      return {ok: true, messages: 2};
    }},
  };
  const context = {
    browser, URL, document: {getElementById: () => status}, window: {addEventListener() {}},
  };
  vm.createContext(context);
  vm.runInContext(source, context);
  await context.saveChat();
  assert.equal(status.textContent, "Saved 2 turns to tix.");

  browser.runtime.sendNativeMessage = async () => { throw Error("No such native application"); };
  await context.saveChat();
  assert.match(status.textContent, /^Save failed.*No such native application/);
});
