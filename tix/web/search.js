// Search page: results on the left, the session around a hit on the right. All state is in the
// URL, so a result can be linked and Back works. Transcript text only ever goes in as text nodes.
"use strict";
const $ = (id) => document.getElementById(id);
const el = (tag, cls, ...kids) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  e.append(...kids);
  return e;
};
const api = async (path, params) => {
  const p = Object.entries(params).filter(([, v]) => v !== "" && v != null);
  const r = await fetch(`/api/${path}?${new URLSearchParams(p)}`);
  if (r.status === 401) location.reload();
  const d = await r.json();
  if (!r.ok) throw new Error(d.error || r.statusText);
  return d;
};
const pad = (n) => String(n).padStart(2, "0");
const day = (t) => {
  const d = new Date(/[Z+]|\d-\d\d:\d\d$/.test((t || "").slice(10)) ? t : `${t}Z`); // stored in UTC, shown local
  if (isNaN(d)) return "";
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
};
const state = () => Object.fromEntries(new URLSearchParams(location.search));
let through = {};
let listKey = null;
let run = 0;

function go(change, replace) {
  const s = { ...state(), ...change };
  const p = new URLSearchParams(Object.entries(s).filter(([, v]) => v !== "" && v != null));
  history[replace ? "replaceState" : "pushState"](null, "", `/search?${p}`);
  render("q" in change);
}

function snippet(text) {
  const out = el("span", "x");
  for (const part of (text || "").replace(/\s+/g, " ").split(/(«[^»]*»)/)) {
    if (part.startsWith("«") && part.endsWith("»")) out.append(el("mark", "", part.slice(1, -1)));
    else out.append(part);
  }
  return out;
}

function hit(r, seq) {
  const meta = [day(r.ts || r.started), r.service, r.project].filter(Boolean).join(" · ");
  const b = el("button", "hit", el("span", "t", r.title || r.sid), el("span", "m", meta));
  if (r.snip) b.append(snippet(r.snip));
  b.dataset.sid = r.sid;
  b.onclick = () => go({ sid: r.sid, seq });
  return b;
}

async function showList(s) {
  const key = JSON.stringify([s.q, s.project, s.service, s.owner, s.tools]);
  if (key === listKey) return;
  listKey = key;
  const mine = ++run;
  const f = { project: s.project, service: s.service };

  const note = el("div", "", "Searching…");
  note.id = "note";
  $("list").replaceChildren(note);
  try {
    if (!s.q) {
      const d = await api("recent", { ...f, n: 60 });
      if (mine !== run) return;
      note.textContent = d.sessions.length ? "Recent sessions" : "No sessions here.";
      $("list").append(...d.sessions.map((r) => hit(r, "")));
    } else {
      const d = await api("search", { ...f, q: s.q, owner: s.owner, tools: s.tools || "0", n: 60 });
      if (mine !== run) return;
      const last = s.service ? ` Indexed through ${day(through[s.service])}.` : "";
      note.textContent = `${d.total} session${d.total === 1 ? "" : "s"}, best match first.${last}`;
      $("list").append(...d.hits.map((r) => hit(r, r.seq)), ...d.titles.map((r) => hit(r, "")));
    }
  } catch (e) {
    if (mine === run) note.textContent = `Search failed: ${e.message}`;
  }
}

function message(m, at) {
  const tool = m.kind === "tool_use" || m.kind === "tool_result";
  const who = m.owner ? "S" : tool ? m.kind.replace("_", " ") : m.role;
  const text = m.text + (m.more_chars ? `\n[${m.more_chars} more characters]` : "");
  const e = el("div", `msg${m.owner ? " s" : ""}${tool ? " tool" : ""}${m.seq === at ? " at" : ""}`,
    el("span", "m", `${who} · ${day(m.ts)}`), el("pre", "", text));
  e.dataset.seq = m.seq;
  return e;
}

let open = "";
async function showSession(s) {
  const key = JSON.stringify([s.sid, s.seq, s.tools]);
  if (key === open) return;
  open = key;
  const read = $("read");
  if (!s.sid) return read.replaceChildren();
  const at = s.seq === undefined || s.seq === "" ? -1 : Number(s.seq);
  const get = (start, back, limit) => api("session", { sid: s.sid, start, back, limit, tools: s.tools || "0" });
  try {
    const d = await get(Math.max(at, 0), 0, 60);
    const prev = at > 0 ? await get(at, 1, 6) : { messages: [], earlier: d.earlier };
    if (key !== open) return;
    const m = d.session;
    const head = el("div", "", el("h1", "", m.title || m.sid),
      el("span", "m", [day(m.started), m.service, m.project, m.host, m.sid].filter(Boolean).join(" · ")));
    head.id = "title";
    const body = el("div", "", ...[...prev.messages, ...d.messages].map((x) => message(x, at)));
    const edge = (label, back) => {
      const b = el("button", "more", label);
      b.onclick = async () => {
        b.disabled = true;
        const seqs = [...body.children].map((x) => Number(x.dataset.seq));
        const from = back ? Math.min(...seqs) : Math.max(...seqs) + 1;
        const p = await get(from, back, 60);
        if (key !== open) return;
        const nodes = p.messages.map((x) => message(x, at));
        const h = read.scrollHeight;
        if (back) body.prepend(...nodes);
        else body.append(...nodes);
        if (back) read.scrollTop += read.scrollHeight - h;
        b.disabled = false;
        b.hidden = back ? !p.earlier : !p.later;
      };
      return b;
    };
    const up = edge("Earlier messages", 1);
    const down = edge("Later messages", 0);
    up.hidden = !prev.earlier;
    down.hidden = !d.later;
    read.replaceChildren(head, up, body, down);
    read.scrollTop = 0;
    const target = read.querySelector(".at");
    if (target) read.scrollTop = target.offsetTop - read.offsetTop - head.offsetHeight - 40;
  } catch (e) {
    if (key === open) read.replaceChildren(el("p", "", `Could not open it: ${e.message}`));
  }
}

function render(typing) {
  const s = state();
  for (const id of ["q", "project", "service"]) if (!(typing === true && id === "q")) $(id).value = s[id] || "";
  for (const id of ["owner", "tools"]) $(id).checked = s[id] === "1";
  showList(s).then(() => {
    for (const b of $("list").querySelectorAll(".hit")) b.setAttribute("aria-current", b.dataset.sid === s.sid);
  });
  showSession(s);
}

let timer;
$("q").addEventListener("input", () => {
  clearTimeout(timer);
  timer = setTimeout(() => go({ q: $("q").value.trim() }, true), 250);
});
for (const id of ["project", "service"]) $(id).addEventListener("change", () => go({ [id]: $(id).value }));
for (const id of ["owner", "tools"]) $(id).addEventListener("change", () => go({ [id]: $(id).checked ? "1" : "" }));
addEventListener("popstate", render);
(async () => {
  try {
    const c = await api("coverage", {});
    through = c.through;
    $("projects").append(...c.projects.map((p) => new Option(p, p)));
    $("service").append(...Object.keys(through).sort().map((x) => new Option(x, x)));
  } catch { /* the lists stay empty; search still works */ }
  render();
})();
