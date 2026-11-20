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
  user.querySelector = () => null;
  answer.querySelectorAll = () => [prose];
  user.getClientRects = answer.getClientRects = () => [1];
  const main = {querySelector: () => null, querySelectorAll: selector => selector === "[data-message-author-role]" ? [user, answer] : []};
  const context = {
    window: {addEventListener() {}},
    document: {title: "Fixture", querySelector: selector => selector === "main" ? main : selector.includes("stop-button") && streaming},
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

test("captures Chat/Work search units without including their controls", () => {
  const bubble = {innerText: "A signed-in prompt", querySelectorAll: () => []};
  const prose = {
    innerText: "A signed-in reply",
    parentElement: {closest: () => null},
    getClientRects: () => [1],
  };
  const user = {
    dataset: {contentSearchUnitKey: "turn:0:user"},
    getClientRects: () => [1],
    querySelector: selector => selector.includes("data-user-message-bubble") ? bubble : null,
    innerText: "A signed-in prompt and unwanted controls",
  };
  const answer = {
    dataset: {contentSearchUnitKey: "turn:2:assistant"},
    getClientRects: () => [1],
    querySelectorAll: selector => selector.includes("data-markdown-text-style") ? [prose] : [],
    innerText: "Screen reader heading and answer",
  };
  const transcript = {
    querySelector: () => null,
    querySelectorAll: selector => selector.includes("data-content-search-unit-key") ? [user, answer] : [],
  };
  const context = {
    document: {
      title: "Modern layout",
      querySelector: selector => selector.includes("data-thread-find-target") ? transcript : null,
    },
    location: {origin: "https://chatgpt.com", pathname: "/c/" + id},
    window: {addEventListener() {}},
  };
  vm.createContext(context);
  vm.runInContext(source, context);
  const capture = context.captureConversation();
  assert.equal(capture.messages.length, 2);
  assert.equal(capture.messages[0].text, "A signed-in prompt");
  assert.equal(capture.messages[1].text, "A signed-in reply");
});
