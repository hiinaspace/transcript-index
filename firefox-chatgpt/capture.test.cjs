const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const {test} = require("node:test");

const id = "00000000-0000-4000-8000-000000000001";
const source = fs.readFileSync(__dirname + "/popup.js", "utf8");
const rules = {
  roots: "main", streaming: ".streaming",
  turns: [{role: "user", selector: ".user", body: ".bubble"},
          {role: "assistant", selector: ".assistant", body: ".prose"}],
};

function element(text, {hidden = false, order = 0, links = []} = {}) {
  return {
    innerText: text,
    closest: selector => selector === "main",
    getClientRects: () => hidden ? [] : [1],
    matches: selector => selector !== "a[href]",
    querySelectorAll: selector => selector === "a[href]" ? links : [],
    contains(candidate) { return candidate === this; },
    compareDocumentPosition: other => order < other.order ? 4 : 2,
    order,
  };
}

function fixture(path, {streaming = false, origin = "https://chatgpt.com", links = []} = {}) {
  const context = {
    URL,
    document: {
      title: "Fixture",
      querySelectorAll: selector => ({
        ".streaming": streaming ? [element("Stop")] : [],
        ".user": [
          element("Hidden duplicate", {hidden: true}),
          element("Where did we discuss this?", {order: 1}),
          element("Follow-up question", {order: 3}),
        ],
        ".assistant": [element("a".repeat(21000) + "\nDistinguishing end phrase", {order: 2, links})],
      })[selector],
    },
    getComputedStyle: () => ({display: "block"}),
    location: {origin, pathname: path},
    Node: {DOCUMENT_POSITION_PRECEDING: 2},
    window: {addEventListener() {}},
  };
  vm.createContext(context);
  vm.runInContext(source, context);
  return () => context.captureConversation(rules);
}

test("skips an earlier hidden copy and preserves rendered turns in order", () => {
  const capture = fixture("/g/p-test/c/" + id)();
  assert.equal(capture.id, id);
  assert.equal(capture.messages.length, 3);
  assert.equal(capture.messages[0].text, "Where did we discuss this?");
  assert.equal(capture.messages[1].role, "assistant");
  assert.match(capture.messages[1].text, /Distinguishing end phrase$/);
  assert.equal(capture.messages[2].text, "Follow-up question");
});

test("rejects a pending answer, a share link, and another origin", () => {
  assert.throws(fixture("/c/" + id, {streaming: true}), /finish/);
  assert.throws(fixture("/share/" + id), /saved chat/);
  assert.throws(fixture("/c/" + id, {origin: "https://example.org"}), /saved chat/);
});

test("loads host rules and reports the save result or host error", async () => {
  const status = {textContent: "Reading this chat…"};
  const tab = {id: 1, url: "https://chatgpt.com/c/" + id};
  const capture = fixture("/c/" + id)();
  const browser = {
    tabs: {query: async () => [tab]},
    scripting: {executeScript: async ({args}) => {
      assert.equal(args[0], rules);
      return [{result: capture}];
    }},
    runtime: {sendNativeMessage: async (name, payload) => {
      assert.equal(name, "tix_chatgpt");
      if (payload.action === "capture_rules") {
        return {ok: true, rules};
      }
      assert.equal(payload, capture);
      assert.equal(status.textContent, "Writing to tix…");
      return {ok: true, messages: 3};
    }},
  };
  const context = {
    browser, URL, document: {getElementById: () => status}, window: {addEventListener() {}},
  };
  vm.createContext(context);
  vm.runInContext(source, context);
  await context.saveChat();
  assert.equal(status.textContent, "Saved 3 turns to tix.");

  browser.runtime.sendNativeMessage = async () => { throw Error("No such native application"); };
  await context.saveChat();
  assert.match(status.textContent, /^Save failed.*No such native application/);
});

test("sweeps virtual windows from the top, deduplicates and restores the scroll position", async () => {
  const scroller = {
    scrollTop: 500,
    scrollHeight: 800,
    clientHeight: 200,
    isConnected: true,
    innerText: "",
    getClientRects: () => [1],
    closest: () => null,
    scrollTo({top}) { this.scrollTop = Math.max(0, Math.min(600, top)); },
    querySelectorAll(selector) {
      return windows.filter(({top, role}) =>
        selector === "." + role && top < this.scrollTop + 200 && top + 180 > this.scrollTop
      ).map(({node}) => node);
    },
  };
  const windows = ["user", "assistant", "user", "assistant"].map((role, order) => {
    const node = element("Message " + order, {order});
    node.textContent = node.innerText;
    node.closest = selector => selector === "main" ? scroller : selector.includes("data-message-id") ? node : null;
    node.getAttribute = name => name === "data-message-id" ? String(order) : null;
    return {role, node, top: order * 200};
  });
  const context = {
    document: {
      title: "Virtual fixture",
      querySelectorAll: selector => selector === ".thread-scroll-container" ? [scroller] : [],
    },
    getComputedStyle: () => ({display: "block"}),
    location: {origin: "https://chatgpt.com", pathname: "/c/" + id},
    Node: {DOCUMENT_POSITION_PRECEDING: 2},
    window: {addEventListener() {}},
    setTimeout: fn => queueMicrotask(fn),
    performance,
  };
  vm.createContext(context);
  vm.runInContext(source, context);
  const capture = await context.captureConversation(rules, true);
  assert.deepEqual(Array.from(capture.messages, message => message.text), windows.map(({node}) => node.textContent));
  assert.equal(scroller.scrollTop, 500);

  windows[0].node.getAttribute = () => null;
  await assert.rejects(context.captureConversation(rules, true), /verify the whole chat/);
  assert.equal(scroller.scrollTop, 500);
});


test("keeps rendered citation URLs once under their own message", () => {
  const citation = Object.assign(element("Research\nsource"), {href: "https://example.org/paper?q=1"});
  const hidden = Object.assign(element("Hidden", {hidden: true}), {href: "https://example.org/hidden"});
  const script = Object.assign(element("Invalid"), {href: "javascript:void(0)"});
  const capture = fixture("/c/" + id, {links: [citation, citation, hidden, script]})();
  assert.match(capture.messages[1].text, /Distinguishing end phrase\n\nLinks:\n- Research source — https:\/\/example.org\/paper\?q=1$/);
  assert.doesNotMatch(capture.messages[0].text, /example.org/);
});
