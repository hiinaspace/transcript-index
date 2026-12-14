"""Span extraction: timed intervals per thread, built from raw transcript records.

A thread is one session or one subagent session. Span kinds:
- inference: one per model response; from the event that triggered the request to the
  last content block of the response.
- tool: tool_use block timestamp to the matching tool_result (paired by tool id).
  detail: bg (launched in the background), unpaired (never saw a result), err.
  name = tool name; ref = child session sid for Agent/Task calls.
- background: launch of a background job/agent/workflow to its completion notification
  (open-ended to the session end, detail.open, when the transcript never shows one).
- wait: end of a turn (no synchronous tool pending) to the entry that started the next
  turn. name = what started it (wake.turn_kind category).

Permission-prompt waits are not recorded by Claude Code; they sit inside the tool span.
"""

from __future__ import annotations

import datetime as dt
import re

from .model import Span
from .wake import turn_kind

NOTIF_RE = re.compile(r"<task-notification>(.*?)</task-notification>", re.S)
TASK_ID_RE = re.compile(r"<task-id>([^<]*)</task-id>")
TOOL_ID_RE = re.compile(r"<tool-use-id>([^<]*)</tool-use-id>")
AGENT_MSG_RE = re.compile(r'<agent-message from="([^"]+)"')

AGENT_TOOLS = {"Agent", "Task"}


def _max(a: str | None, b: str | None) -> str | None:
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)


def _clean(d: dict) -> dict | None:
    """Drop empty flags; None when nothing is left."""
    out = {k: v for k, v in d.items() if v not in (None, False)}
    return out or None


class ClaudeSpans:
    """Feed raw Claude Code records in file order, then call finish()."""

    def __init__(self, is_sub: bool):
        self.is_sub = is_sub
        self.first_ts: str | None = None
        self.last_ts: str | None = None
        self.resp: dict[str, list] = {}  # mid -> [t0, t1, model]
        self.cur_mid: str | None = None
        self.user_ts: str | None = None  # latest user-side record since the last response began
        self.open_tools: dict[str, dict] = {}
        self.spans: list[Span] = []
        self.bg: dict[str, Span] = {}  # completion key -> open background span
        self.bg_all: list[Span] = []
        # When the thread went idle: the end of the last response, or an entry that arrived
        # and got no response. None while a turn is in progress.
        self.idle_from: str | None = None
        self.req_ts: str | None = None  # latest api-request record, not yet claimed by a response
        self.trig_kind = "start"  # what the latest trigger entry was
        self.reminder_ts: str | None = None  # reminder-only entry that did not end the wait

    # -- helpers
    def _close_unpaired(self, ts: str) -> None:
        for tid, t in list(self.open_tools.items()):
            self.spans.append(
                Span(
                    t["t0"],
                    max(ts, t["t0"]),
                    "tool",
                    t["name"],
                    None,
                    _clean({"bg": t["bg"], "unpaired": True}),
                )
            )
            del self.open_tools[tid]

    def _complete(self, key: str, ts: str) -> None:
        sp = self.bg.pop(key, None)
        if sp is not None:
            sp.t1 = max(ts, sp.t0)
            sp.detail = {k: v for k, v in (sp.detail or {}).items() if k != "open"}
            # one job can be registered under several keys; complete them all
            for k, v in list(self.bg.items()):
                if v is sp:
                    del self.bg[k]

    def request(self, ts: str | None) -> None:
        """An api-request record: the moment the request left, when Claude Code writes it."""
        if ts:
            self.req_ts = ts

    # -- main
    def feed(self, d: dict, ts: str | None) -> None:
        t = d.get("type")
        if t not in ("user", "assistant") or not ts:
            return
        if d.get("isSidechain") and not self.is_sub:
            return
        if self.first_ts is None:
            self.first_ts = ts
        self.last_ts = _max(self.last_ts, ts)
        msg = d.get("message") or {}
        content = msg.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        blocks = [b for b in content or [] if isinstance(b, dict)]
        if t == "assistant":
            self._assistant(d, msg, blocks, ts)
        else:
            self._user(d, blocks, ts)

    def _assistant(self, d, msg, blocks, ts) -> None:
        mid = msg.get("id") or d.get("requestId") or d.get("uuid")
        if mid != self.cur_mid:
            self._close_unpaired(ts)
            if self.reminder_ts and self.idle_from:
                # A reminder that did get a response ended its wait after all.
                self.spans.append(Span(self.idle_from, self.reminder_ts, "wait", "reminder-only"))
            self.reminder_ts = None
            if mid not in self.resp:
                trig = self.user_ts or ts
                start = trig
                req = self.req_ts
                if req and trig < req <= ts:
                    # Trigger to request start is harness time (hooks, context assembly).
                    self.spans.append(
                        Span(trig, req, "harness", None, None, {"trig": self.trig_kind})
                    )
                    start = req
                self.resp[mid] = [start, ts, msg.get("model")]
            self.req_ts = None
            self.user_ts = None
            self.cur_mid = mid
        r = self.resp[mid]
        r[1] = max(r[1], ts)
        if not r[2]:
            r[2] = msg.get("model")
        for b in blocks:
            if b.get("type") == "tool_use" and b.get("id"):
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                self.open_tools[b["id"]] = {
                    "t0": ts,
                    "name": b.get("name") or "?",
                    "bg": bool(inp.get("run_in_background")),
                }
        self.idle_from = ts

    def _user(self, d, blocks, ts) -> None:
        self.user_ts = _max(self.user_ts, ts)
        results = [b for b in blocks if b.get("type") == "tool_result"]
        texts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
        tur = d.get("toolUseResult")
        tur = tur if isinstance(tur, dict) else {}
        for b in results:
            self._result(b, tur if len(results) == 1 else {}, ts)
        text = " ".join(texts)
        if text:
            for m in NOTIF_RE.finditer(text):
                body = m.group(1)
                for rx in (TASK_ID_RE, TOOL_ID_RE):
                    mm = rx.search(body)
                    if mm:
                        self._complete(mm.group(1), ts)
            for m in AGENT_MSG_RE.finditer(text):
                self._complete(m.group(1), ts)
        if results and not texts:
            self.idle_from = None
            self.trig_kind = "tool_result"
            return
        # A non-tool-result entry: it may start a turn.
        origin = d.get("origin")
        okind = origin.get("kind") if isinstance(origin, dict) else None
        meta = bool(d.get("isMeta")) and okind not in ("peer", "task-notification")
        compact = bool(d.get("isCompactSummary"))
        kind = None if meta else turn_kind(text, compact)
        if kind == "reminder-only":
            # Not a real turn start: the wait runs on to the next real entry, which names it.
            if self.idle_from and self.reminder_ts is None:
                self.reminder_ts = ts
            self.trig_kind = kind
            return
        if kind:
            self.trig_kind = kind
        if kind == "S message" and self.open_tools and not results:
            # A fresh entry while a tool never answered: it was interrupted.
            self._close_unpaired(ts)
            self.idle_from = None
        if kind and not self.is_sub and self.idle_from and not self.open_tools:
            self.spans.append(Span(self.idle_from, max(ts, self.idle_from), "wait", kind))
        if kind:
            self.idle_from = ts
            self.reminder_ts = None
        if results:
            self.idle_from = None

    def _result(self, b: dict, tur: dict, ts: str) -> None:
        t = self.open_tools.pop(b.get("tool_use_id"), None)
        if t is None:
            return
        name = t["name"]
        agent_id = tur.get("agentId") if isinstance(tur.get("agentId"), str) else None
        task = tur.get("backgroundTaskId") or tur.get("taskId")
        launched_async = tur.get("status") == "async_launched" or tur.get("isAsync") is True
        is_bg = bool(t["bg"] or launched_async or task)
        ref = f"claude-code:agent-{agent_id}" if agent_id and name in AGENT_TOOLS else None
        self.spans.append(
            Span(
                t["t0"],
                max(ts, t["t0"]),
                "tool",
                name,
                ref,
                _clean({"bg": is_bg, "err": bool(b.get("is_error"))}),
            )
        )
        if is_bg:
            sp = Span(
                ts,
                ts,
                "background",
                name,
                ref,
                _clean({"open": True, "task": task or agent_id}),
            )
            self.bg_all.append(sp)
            for k in (b.get("tool_use_id"), task, agent_id):
                if k:
                    self.bg[k] = sp

    def finish(self) -> list[Span]:
        end = self.last_ts
        if end is None:
            return []
        self._close_unpaired(end)
        for sp in self.bg_all:
            sp.t1 = max(sp.t1, sp.t0)
            if sp.detail and sp.detail.get("open"):
                sp.t1 = max(end, sp.t0)
        out = list(self.spans) + self.bg_all
        for t0, t1, model in self.resp.values():
            out.append(Span(t0, max(t1, t0), "inference", model))
        return out


# ---------------------------------------------------------------- Codex


class CodexSpans:
    """Codex rollouts: inference from per-response usage records, tools by call_id,
    waits between task_complete and the next task_started."""

    CALLS = ("function_call", "custom_tool_call", "local_shell_call")
    OUTS = ("function_call_output", "custom_tool_call_output")

    def __init__(self, interactive: bool):
        self.interactive = interactive
        self.first_ts: str | None = None
        self.last_ts: str | None = None
        self.inputs: list[str] = []
        self.events: list[tuple[str, str, str]] = []  # (kind, ts, extra) for turn bookkeeping
        self.open_tools: dict[str, dict] = {}
        self.spans: list[Span] = []
        self.model: str | None = None

    def feed(self, d: dict, ts: str | None) -> None:
        if not ts:
            return
        self.first_ts = self.first_ts or ts
        self.last_ts = _max(self.last_ts, ts)
        t = d.get("type")
        p = d.get("payload") or {}
        pt = p.get("type")
        if t == "turn_context":
            self.model = p.get("model") or self.model
        elif t == "event_msg" and pt == "task_started":
            self.inputs.append(ts)
            self.events.append(("start", ts, ""))
        elif t == "event_msg" and pt == "task_complete":
            self.events.append(("complete", ts, ""))
        elif t == "response_item":
            if pt == "message" and p.get("role") == "user":
                self.inputs.append(ts)
                self.events.append(("user", ts, ""))
            elif pt == "agent_message":
                self.inputs.append(ts)
                self.events.append(("agent", ts, ""))
            elif pt in self.CALLS and p.get("call_id"):
                self.open_tools[p["call_id"]] = {"t0": ts, "name": p.get("name") or "?"}
            elif pt in self.OUTS:
                self.inputs.append(ts)
                t0 = self.open_tools.pop(p.get("call_id"), None)
                if t0:
                    self.spans.append(Span(t0["t0"], max(ts, t0["t0"]), "tool", t0["name"]))

    def finish(self, resp_ts: list[str]) -> list[Span]:
        end = self.last_ts
        if end is None:
            return []
        out = list(self.spans)
        for t in self.open_tools.values():
            out.append(
                Span(t["t0"], max(end, t["t0"]), "tool", t["name"], None, {"unpaired": True})
            )
        # inference: previous input (or previous response end) to this response's end
        inputs = sorted(self.inputs)
        prev = self.first_ts
        i = 0
        latest: str | None = None
        for e in sorted(x for x in resp_ts if x):
            while i < len(inputs) and inputs[i] <= e:
                latest = inputs[i]
                i += 1
            start = latest if latest and (prev is None or latest >= prev) else prev
            out.append(Span(min(start or e, e), e, "inference", self.model))
            prev = e
            latest = None
        # waits: end of one turn to the start of the next, named by the first user or
        # inter-agent message seen once the turn is over (it can land after task_started).
        waits: list[Span] = []
        pending: str | None = None
        pre: str | None = None
        unnamed: Span | None = None
        for kind, ts, _x in self.events:
            if kind == "complete":
                pending, pre, unnamed = ts, None, None
            elif kind in ("user", "agent"):
                nm = (
                    "agent/subagent message"
                    if kind == "agent" or not self.interactive
                    else "S message"
                )
                if unnamed is not None:
                    unnamed.name, unnamed = nm, None
                elif pending and pre is None:
                    pre = nm
            elif kind == "start" and pending:
                unnamed = Span(pending, max(ts, pending), "wait", pre)
                waits.append(unnamed)
                if pre is not None:
                    unnamed = None
                pending = None
        for w in waits:
            w.name = w.name or "other"
        return out + waits


# ---------------------------------------------------------------- Antigravity

AGY_TIMING = re.compile(r"(?:Created|Completed) At: (\S+)")
AGY_SENDER = re.compile(r"\[Message\] timestamp=\S+ sender=(\S+)")
AGY_TASK = re.compile(r"task id: (\S+)")
AGY_CHILD = re.compile(r'"conversationId":\s*"([0-9a-f-]{36})"')
AGY_FAILED = ("ERROR", "INVALID", "CANCELED")


def _agy_iso(t: str) -> str | None:
    try:
        d = dt.datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        return None
    return d.astimezone(dt.UTC).isoformat(timespec="milliseconds")[:-6] + "Z"


class AgySpans:
    """Antigravity brain transcripts: one record per step, whole-second created_at.

    A planner step's created_at is when its model call began; the call ends when the next
    step begins. A turn-ending response (no tool calls) has no next step until S or a
    notification arrives, so its end is estimated from output tokens (detail.est). Tool
    steps carry their own local 'Created At / Completed At' lines, used when present.
    A RUNNING tool step is a background task, closed by the SYSTEM_MESSAGE whose sender
    is that task id."""

    def __init__(self, interactive: bool):
        self.interactive = interactive
        self.recs: list[tuple[str, dict]] = []

    def feed(self, d: dict, ts: str | None) -> None:
        if ts:
            self.recs.append((ts, d))

    def finish(self) -> list[Span]:
        if not self.recs:
            return []
        end = max(ts for ts, _ in self.recs)
        out: list[Span] = []
        pending: list[str] = []
        bg: dict[str, Span] = {}
        idle_from: str | None = None
        model: str | None = None
        for i, (ts, d) in enumerate(self.recs):
            nxt = self.recs[i + 1][0] if i + 1 < len(self.recs) else None
            t = d.get("type")
            c = d.get("content")
            content = c if isinstance(c, str) else ""
            if t == "PLANNER_RESPONSE":
                model = d.get("model") or model
                calls = [
                    c.get("name") or "?" for c in d.get("tool_calls") or [] if isinstance(c, dict)
                ]
                pending = calls
                if calls and nxt:
                    out.append(Span(ts, max(nxt, ts), "inference", model))
                else:
                    secs = 2 + (d.get("output_tokens") or 0) / 60
                    est = _agy_add(ts, secs)
                    t1 = min(est, nxt) if nxt else est
                    out.append(Span(ts, max(t1, ts), "inference", model, None, {"est": True}))
                    if not calls:
                        idle_from = max(t1, ts)
            elif t in ("USER_INPUT", "SYSTEM_MESSAGE"):
                m = AGY_SENDER.search(content) if t == "SYSTEM_MESSAGE" else None
                if m and m.group(1) in bg:
                    sp = bg.pop(m.group(1))
                    sp.t1 = max(ts, sp.t0)
                    sp.detail = None
                if t == "USER_INPUT":
                    nm = "S message" if self.interactive else "agent/subagent message"
                elif m:
                    nm = "task notification" if "/task-" in m.group(1) else "agent/subagent message"
                else:
                    nm = "other"
                if idle_from is not None:
                    out.append(Span(idle_from, max(ts, idle_from), "wait", nm))
                    idle_from = None
            elif t == "CHECKPOINT":
                continue
            else:  # a tool's output
                name = pending.pop(0) if pending else "?"
                stamps = [s for s in map(_agy_iso, AGY_TIMING.findall(content[:200])) if s]
                status = d.get("status")
                if status == "RUNNING":
                    tid = AGY_TASK.search(content)
                    out.append(Span(ts, ts, "tool", name, None, {"bg": True}))
                    if tid:
                        sp = Span(ts, end, "background", name, None, {"open": True})
                        bg[tid.group(1)] = sp
                        out.append(sp)
                    continue
                t0 = stamps[0] if stamps else ts
                t1 = stamps[1] if len(stamps) > 1 else (nxt or ts)
                ref = None
                if name == "invoke_subagent":
                    c = AGY_CHILD.search(content)
                    ref = f"antigravity:{c.group(1)}" if c else None
                out.append(
                    Span(t0, max(t1, t0), "tool", name, ref, _clean({"err": status in AGY_FAILED}))
                )
        return out


def _agy_add(ts: str, secs: float) -> str:
    d = dt.datetime.fromisoformat(ts.replace("Z", "+00:00")) + dt.timedelta(seconds=secs)
    return d.isoformat(timespec="milliseconds")[:-6] + "Z"
