#!/usr/bin/env node
// ip: the inverse pi. Same components as pi, sitting in the other chair.
//
//   pi:  you type -> the model answers (text, tool calls) -> tools run -> results come back
//   ip:  the harness "answers" (its prompt, its tool results) -> you type the model's turn
//        (text, tool calls) -> the harness runs the tools -> results come back
//
// It speaks to a `tix seat serve` page API: long-poll /api/turns, GET /api/turn/N, POST
// /api/turn/N/reply. Nothing leaves loopback. The look comes from pi's own exported components.
import {
  TUI, ProcessTerminal, Editor, Container, Text, Loader, Spacer, Markdown,
  CombinedAutocompleteProvider, matchesKey, truncateToWidth, visibleWidth,
} from "@mariozechner/pi-tui";
import {
  initTheme, UserMessageComponent, AssistantMessageComponent, ToolExecutionComponent,
  getMarkdownTheme, getSelectListTheme,
} from "@mariozechner/pi-coding-agent";
import { parseCall, usage, bashTool, positionalKey } from "./args.mjs";
import { isLoopbackUrl, sanitize, sanitizeDeep, delayFor, commonPrefix } from "./lib.mjs";

const BASE = (process.argv.find((a) => a.startsWith("--url=")) || "").slice(6)
  || process.env.IP_URL || "http://127.0.0.1:8791";
if (!isLoopbackUrl(BASE)) {
  console.error(`ip: refusing ${BASE}: the seat server must be on loopback (127.0.0.1, ::1 or localhost).`);
  process.exit(2);
}

// pi's palette, as raw ANSI (pi's theme object is not exported, its components use it internally)
const fg = (hex, s) => {
  const n = parseInt(hex.slice(1), 16);
  return `\x1b[38;2;${n >> 16};${(n >> 8) & 255};${n & 255}m${s}\x1b[39m`;
};
const accent = (s) => fg("#8abeb7", s);
const muted = (s) => fg("#808080", s);
const dim = (s) => fg("#666666", s);
const warn = (s) => fg("#ffff00", s);
const err = (s) => fg("#cc6666", s);
const bold = (s) => `\x1b[1m${s}\x1b[22m`;

initTheme(undefined, false);
const md = getMarkdownTheme();
const tui = new TUI(new ProcessTerminal(), false);
const cwd = process.cwd();

const chat = new Container();
const queueBox = new Container();
const status = new Container();
const tokens = (chars) => Math.ceil(chars / 4);
const kfmt = (n) => (n < 1000 ? `${n}` : n < 10000 ? `${(n / 1000).toFixed(1)}k` : `${Math.round(n / 1000)}k`);

// ---- state
let tools = [];             // the harness's tool list = our "tool definitions"
let system = "";
let harness = "harness";
let cur = null;             // the turn we are composing a reply for
let lastTurn = null;
let lastMsgs = [];          // messages of the last request we ingested
let seen = 0;               // highest turn id ingested
let outTokens = 0;
let connected = false;
let queue = [];             // [{name, args, comp}]
let queuedText = "";
const byId = new Map();     // tool_call_id -> ToolExecutionComponent (ids we assigned or the seat will)
let sending = null;         // the turn whose reply POST is in flight
let boot = null;            // seat server boot id: turn ids restart when it changes
let latest = [];            // most recent turn summaries from the long poll
const mine = new Set();     // turn ids we answered ourselves

const note = (s) => chat.addChild(new Text(dim(s), 1, 0));
const gap = () => chat.addChild(new Spacer(1));

function toolComp(name, id, args) {
  const c = new ToolExecutionComponent(sanitize(name), id, sanitizeDeep(args), { showImages: false }, undefined, tui, cwd);
  c.setExpanded(true);   // pi's collapsed view hides result lines the operator needs to compose the next answer
  c.ipName = name;
  return c;
}

// ---- footer: pi shows model / tokens in / tokens out / cost; ip shows harness / request size / turn
const footer = {
  invalidate() {},
  render(width) {
    const where = `(${BASE.replace(/^https?:\/\//, "")})`;
    const room = Math.max(8, width - visibleWidth(where) - 8);
    const dir = cwd.length > room ? "..." + cwd.slice(cwd.length - room + 3) : cwd;
    const l1 = dim(truncateToWidth(` ip  ${dir}  ${where}`, width));
    const inTok = lastTurn ? lastTurn.sizes.approx_tokens : 0;
    const left = `↓${kfmt(inTok)} ↑${kfmt(outTokens)}  turn ${lastTurn ? lastTurn.id : 0}  ` +
      `${lastTurn ? lastTurn.request.messages.length : 0} msgs  ${tools.length} tools`;
    const right = `(${connected ? "seat" : "no seat"}) ${harness}`;
    const gapn = Math.max(2, width - visibleWidth(left) - visibleWidth(right) - 2);
    const l2 = dim(truncateToWidth(` ${left}${" ".repeat(gapn)}${right} `, width));
    return [l1, l2];
  },
};

// ---- editor
const editor = new Editor(tui, { borderColor: dim, selectList: getSelectListTheme() }, { paddingX: 0 });
const builtins = [
  { name: "send", description: "send the queued calls (or ctrl+s)" },
  { name: "drop", description: "drop the queue (or esc)" },
  { name: "system", description: "show the harness's system prompt" },
  { name: "tools", description: "show the harness's tool definitions" },
  { name: "raw", description: "show the last request JSON" },
  { name: "help", description: "how to answer" },
  { name: "quit", description: "leave" },
];
function refreshCommands() {
  const items = tools.map((t) => ({ name: t.name, description: (t.description || "").split("\n")[0].slice(0, 70),
    argumentHint: usage(t).split(" ").slice(1).join(" ") }))
    .map((i) => ({ name: sanitize(i.name), description: sanitize(i.description), argumentHint: sanitize(i.argumentHint) }));
  editor.setAutocompleteProvider(new CombinedAutocompleteProvider([...items, ...builtins], cwd));
}

function setBorder() { editor.borderColor = cur ? accent : dim; }

// ---- status line (pi: spinner while the model works; ip: spinner while the harness works)
let loader = null;
function showStatus() {
  status.clear();
  if (loader) { loader.stop(); loader = null; }
  if (!connected) status.addChild(new Text(err("no seat server at " + sanitize(BASE) + ", retrying"), 1, 0));
  else if (!cur) {
    loader = new Loader(tui, accent, muted, "Waiting for the harness...");
    loader.start();
    status.addChild(loader);
  } else {
    status.addChild(new Text(muted(`Your turn. /command or !cmd queues a call, Enter on text replies, ctrl+s sends. ${queue.length ? `(${queue.length} queued)` : ""}`), 1, 0));
  }
  setBorder();
  tui.requestRender();
}

function showQueue() {
  queueBox.clear();
  for (const q of queue) queueBox.addChild(q.comp);
  if (queuedText) queueBox.addChild(new Text(dim("+ say: " + queuedText), 1, 0));
  showStatus();
}

// ---- ingesting a request from the harness
function incoming(text) {
  text = sanitize(text);
  gap();
  chat.addChild(new AssistantMessageComponent({
    role: "assistant", content: [{ type: "text", text }], stopReason: "stop",
    usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
    api: "openai-completions", provider: "harness", model: "harness", timestamp: Date.now(),
  }, false, md, "Thinking..."));
}
function outgoing(text) { gap(); chat.addChild(new UserMessageComponent(sanitize(text), md)); }
// The wire carries result text only, not pi's success flag or diff details, so pi's write and edit
// renderers (which hide or mis-preview results without them) are bypassed: show the returned text.
function setResult(comp, text) {
  text = sanitize(text);
  if (comp.ipName === "write" || comp.ipName === "edit") {
    chat.addChild(new Text(muted(text || "(empty result)"), 1, 0));
    return;
  }
  comp.updateResult({ content: [{ type: "text", text }], isError: false }, false);
}
function parseArgsText(a) {
  if (a && typeof a === "object") return a;
  try { return JSON.parse(a || "{}"); } catch { return { _raw: String(a) }; }
}

function ingest(turn) {
  const req = turn.request;
  lastTurn = turn;
  tools = req.tools || [];
  system = req.system || "";
  // Compare against what ip itself last showed, not the seat's previous request: turns that were
  // answered while ip was away would otherwise leave a gap.
  const n = seen ? commonPrefix(lastMsgs, req.messages) : 0;
  const changed = seen > 0 && n < lastMsgs.length;
  const m = /inside ([A-Za-z0-9_.-]+)/.exec(system);
  if (m) harness = m[1];
  refreshCommands();
  const replay = seen === 0 || changed;
  if (seen === 0 && req.messages.length > 1) note(`(joined at turn ${turn.id}; replaying ${req.messages.length} messages)`);
  if (changed) { gap(); note("-- history changed (compaction or a new session): replaying --"); }
  if (seen === 0 || changed) {
    gap();
    chat.addChild(new Text(`${bold(accent("ip"))} ${muted("the other side of pi")}\n` +
      dim(`harness: ${sanitize(harness)}   system prompt: ${system.length} chars (/system)\n`) +
      dim(`tools offered: ${tools.map((t) => sanitize(t.name)).join(", ") || "none"} (/tools)   request JSON: /raw   /help`), 1, 0));
    byId.clear();
  }
  const from = replay ? 0 : n;
  for (const msg of req.messages.slice(from)) {
    if (msg.role === "user" || msg.role === "system" || msg.role === "developer") {
      if (msg.text) incoming(msg.text);
    } else if (msg.role === "assistant") {
      // our own earlier reply coming back around; draw it only when replaying
      const calls = msg.tool_calls || [];
      if (replay && msg.text) outgoing(msg.text);
      for (const c of calls) {
        if (c.id && byId.has(c.id)) continue;   // we drew this call when we sent it
        const comp = toolComp(c.name, c.id, parseArgsText(c.arguments));
        comp.setArgsComplete(); comp.markExecutionStarted(); chat.addChild(comp);
        byId.set(c.id, comp);
      }
    } else if (msg.role === "tool") {
      const comp = byId.get(msg.tool_call_id);
      if (comp) setResult(comp, msg.text || "");
      else incoming(msg.text || "(empty tool result)");
    }
  }
  seen = turn.id;
  lastMsgs = req.messages;
}

// ---- replying
async function http(path, opt) {
  const r = await fetch(BASE + path, { ...opt, redirect: "error" });   // never follow a redirect off loopback
  const body = await r.json().catch(() => ({}));
  return { ok: r.ok, status: r.status, body };
}

async function send(text, calls) {
  if (!cur || sending) return;
  const t = cur;
  sending = t;
  mine.add(t.id);
  const rnd = Math.random().toString(36).slice(2, 6);
  const ids = calls.map((_, k) => `ip_${t.id}_${k + 1}_${rnd}`);
  const body = { text, delay_ms: delayFor(text, calls),
    tool_calls: calls.map((c, k) => ({ id: ids[k], name: c.name, arguments: c.args })) };
  const giveBack = () => { if (text && !calls.length && !editor.getText()) editor.setText(text); };
  try {
    const r = await http(`/api/turn/${t.id}/reply`, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
    if (!r.ok) {
      mine.delete(t.id);
      if (r.status === 409) note("The page answered first; showing its reply.");
      else note(`reply refused: ${sanitize(r.body.error || r.status)}`);
      giveBack();
      return;
    }
    if (cur !== t) return;   // the seat restarted underneath us; state was reset
    if (text) outgoing(text);
    calls.forEach((c, k) => { c.comp.setArgsComplete(); c.comp.markExecutionStarted(); queueBox.removeChild(c.comp); chat.addChild(c.comp); byId.set(ids[k], c.comp); });
    outTokens += tokens(text.length + calls.reduce((s, c) => s + c.name.length + JSON.stringify(c.args).length, 0));
    queue = []; queuedText = ""; cur = null;
    showQueue();
  } catch (e) {
    // ambiguous: the POST may or may not have landed. Do not resend; the poll shows what happened.
    mine.delete(t.id);
    note(err(`reply not confirmed (${sanitize(e && e.message || e)}); the draft is back in the editor if it was plain text`));
    giveBack();
  } finally {
    sending = null;
    reconcile().catch(() => {});
  }
}

function queueCall(tool, rest) {
  const r = parseCall(tool, rest);
  if (r.error) { note(err(r.error)); return; }
  const comp = toolComp(tool.name, "queued", r.args);
  queue.push({ name: tool.name, args: r.args, comp });
  showQueue();
}

function show(title, text) {
  gap();
  chat.addChild(new Text(muted(sanitize(title)), 1, 0));
  chat.addChild(new Text(dim(sanitize(text)), 1, 0));
}

const HELP = [
  "You are the model. The harness is on the other side.",
  "  plain text + Enter     reply with text (ends the harness's agent loop)",
  "  /read notes.txt        queue a call: first required string is positional, key=value for the rest,",
  "                         or raw JSON:  /edit {\"path\":\"a\",\"edits\":[...]}",
  "  !wc -l notes.txt       queue the bash-like tool with that command",
  "  ctrl+s, /send, or Enter on an empty line   send the queued calls (text typed while queued rides along)",
  "  esc or /drop           drop the queue          /system /tools /raw   the didactic views",
].join("\n");

async function onSubmit(text) {
  text = text.trim();
  if (!text) {
    if (cur && (queue.length || queuedText)) return send(queuedText, queue);
    return;
  }
  const mm = /^\/(\S+)\s*([\s\S]*)$/.exec(text);
  if (mm && mm[1] === "quit") return quit();
  if (mm && mm[1] === "help") return show("help", HELP);
  if (mm && mm[1] === "system") return show(`system prompt (${system.length} chars)`, system || "(none)");
  if (mm && mm[1] === "tools") {
    return show(`tool definitions (${tools.length})`, tools.map((t) => {
      const ps = Object.entries((t.parameters && t.parameters.properties) || {}).map(([k, v]) => `    ${k}: ${v.type || "?"}${v.description ? "  " + v.description.split("\n")[0] : ""}`);
      return `${t.name}  ${usage(t)}\n  ${(t.description || "").split("\n")[0]}\n${ps.join("\n")}`;
    }).join("\n\n") || "(none)");
  }
  if (mm && mm[1] === "raw") {
    const raw = lastTurn ? lastTurn.request.raw : "";
    let pretty = raw;
    try { pretty = JSON.stringify(JSON.parse(raw), null, 2); } catch {}
    return show(`last request (${raw.length} bytes)`, pretty.length > 30000 ? pretty.slice(0, 30000) + "\n... (truncated)" : pretty || "(none yet)");
  }
  if (!cur) { note("Nothing is waiting on you. The harness is working or idle."); editor.setText(text); return; }
  if (mm && mm[1] === "send") return send(queuedText, queue);
  if (mm && mm[1] === "drop") return dropQueue();
  if (mm) {
    const tool = tools.find((t) => t.name === mm[1]);
    if (!tool) { note(err(`no tool "${sanitize(mm[1])}" in this request (offered: ${tools.map((t) => sanitize(t.name)).join(", ")})`)); return; }
    return queueCall(tool, mm[2]);
  }
  if (text.startsWith("!")) {
    const b = bashTool(tools);
    if (!b) { note(err("no bash-like tool in this request")); return; }
    return queueCall(b, JSON.stringify({ [positionalKey(b.parameters)]: text.slice(1).trim() }));
  }
  if (queue.length) { queuedText = queuedText ? queuedText + "\n" + text : text; return showQueue(); }
  return send(text, []);
}

function dropQueue() {
  if (!queue.length && !queuedText) return;
  queue = []; queuedText = "";
  note("(queue dropped)");
  showQueue();
}

editor.onSubmit = (t) => { onSubmit(t).catch((e) => note(err(String(e)))); };
tui.addInputListener((data) => {
  if (matchesKey(data, "ctrl+s")) {
    if (cur) {
      if (!queue.length && !queuedText) note(warn("sending an empty reply"));
      send(queuedText, queue).catch((e) => note(err(String(e))));
    }
    return { consume: true };
  }
  if (matchesKey(data, "escape") && (queue.length || queuedText)) { dropQueue(); return { consume: true }; }
  if (matchesKey(data, "ctrl+c") || (matchesKey(data, "ctrl+d") && !editor.getText())) { quit(); return { consume: true }; }
  return undefined;
});

function quit() { if (loader) loader.stop(); tui.stop(); process.exit(0); }

// ---- the long-poll loop: also how the page answering first shows up
async function replyElsewhere(turn) {
  const full = (await http(`/api/turn/${turn.id}`)).body;
  const r = full.reply;
  if (!r) return;
  note(`(turn ${turn.id} was answered from the page)`);
  if (r.error) note(err(`page replied with an error: HTTP ${sanitize(r.error.status)} ${sanitize(r.error.message)}`));
  if (r.text) outgoing(r.text);
  (r.tool_calls || []).forEach((c, k) => {
    const comp = toolComp(c.name, "page", parseArgsText(c.arguments));
    comp.setArgsComplete(); comp.markExecutionStarted(); chat.addChild(comp);
    byId.set(c.id || `call_${turn.id}_${k + 1}`, comp);   // the seat names unnamed calls call_<turn>_<n>
  });
}

// forget everything about the old session (seat restarted: turn ids start over)
function resetSession() {
  cur = null; queue = []; queuedText = ""; seen = 0; lastTurn = null; lastMsgs = [];
  byId.clear(); mine.clear(); latest = [];
  queueBox.clear();
  gap(); note("-- the seat server restarted; starting over --");
  showQueue();
}

// Settle the turn we were composing for and pick up the next waiting one. Serialized, and held off
// while a reply POST is in flight so the poll cannot clear or replace the turn being answered.
let chain = Promise.resolve();
function reconcile() {
  const p = chain.then(doReconcile);
  chain = p.catch(() => {});
  return p;
}
async function doReconcile() {
  if (sending) return;
  const turns = latest;
  if (cur) {
    const s = turns.find((x) => x.id === cur.id);
    if (s && s.state !== "waiting") {
      const t = cur;
      cur = null; queue = []; queuedText = "";
      if (s.state === "abandoned") note("(the harness hung up on this turn)");
      else if (!mine.has(t.id)) await replyElsewhere(t);
      showQueue();
    }
  }
  if (!cur) {
    const w = turns.find((x) => x.state === "waiting" && x.id > seen);
    if (w) {
      const full = (await http(`/api/turn/${w.id}`)).body;
      if (full && full.request && !cur && !sending) {
        ingest(full);
        cur = full;
        showQueue();
      }
    }
  }
}

async function poll() {
  let since = -1;
  for (;;) {
    try {
      const info = (await http("/api/info")).body;
      if (info && info.boot && info.boot !== boot) {
        if (boot !== null) { resetSession(); since = -1; }
        boot = info.boot;
      }
      const r = await http(`/api/turns?since=${since}&wait=20`);
      if (!r.ok) throw new Error("bad status");
      if (!connected) { connected = true; showStatus(); }
      since = r.body.version;
      latest = r.body.turns;
      await reconcile();
    } catch {
      since = -1;
      if (connected) { connected = false; showStatus(); }
      await new Promise((r) => setTimeout(r, 1000));
    }
  }
}

tui.addChild(chat);
tui.addChild(queueBox);
tui.addChild(status);
tui.addChild(editor);
tui.addChild(footer);
tui.setFocus(editor);
refreshCommands();
showStatus();
tui.start();
poll();
