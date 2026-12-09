"""Per-(session, agent) state machine for the live view.

Base states (what the hooks tell us):
  inference  waiting on the model: UserPromptSubmit, last PostToolUse of a batch, SubagentStart
  tool       one or more tool calls open (PreToolUse .. PostToolUse / PostToolUseFailure)
  wait       waiting on S: Stop (kind "stop"), PermissionRequest ("permission"), Notification
  idle       open session, nothing happening (SessionStart, idle_prompt, or a long Stop wait)
  ended      subagent finished (lingers briefly, then disappears)

Derived for display (never stored in history): long_tool, very_long_tool, and idle after
`idle_after` seconds of Stop-waiting.

Everything here is pure: callers pass `now`, so tests need no clock.
"""

from __future__ import annotations

import math
import os
import re
import shlex
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TypeGuard

MAIN = "main"

# The only keys a reduced event may carry. Anything else is dropped by reduce().
REDUCED_KEYS = (
    "ev",
    "sid",
    "aid",
    "atype",
    "tool",
    "tuid",
    "cwd",
    "ts",
    "ntype",
    "cmd",
    "dur",
    "intr",
    "bg",
    "ctx",
    "model",
    "lim",
    "src",
    "host",
    "box",
)

# Context window. `ctx` is a token count (input + cache read + cache creation of the newest
# assistant message), `model` a model id; the forwarder sends nothing else from the transcript.
# Limits are by model-id substring (first match wins); the default is 200k. Transcripts usually
# record the plain model id even for a 1M-window run, so a count past the limit steps up a tier.
CTX_DEFAULT_LIMIT = 200_000
CTX_LIMITS = (("[1m]", 1_000_000), ("-1m", 1_000_000), (":1m", 1_000_000))
CTX_TIERS = (200_000, 1_000_000)
CTX_RESET_RATIO = 0.6  # a new count at or under this share of the old one is a compaction/clear
CTX_RESET_MIN = 20_000  # ...when the old one was at least this big
CTX_MAX = 10**9
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,63}")
HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")  # a machine name
BOX_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")  # a site-file box id


def context_limit(model: str, ctx: int = 0, override: int | None = None) -> int:
    """Window size to show `ctx` against. `override` (the daemon flag) wins over everything."""
    if override:
        return override
    m = (model or "").lower()
    lim = next((v for k, v in CTX_LIMITS if k in m), CTX_DEFAULT_LIMIT)
    for tier in CTX_TIERS:
        if tier >= lim and ctx <= tier:
            return tier
    return max(lim, ctx)


LABEL_CHARS = 24
SUBCMD_TOOLS = frozenset(
    ["git", "uv", "cargo", "npm", "pnpm", "kubectl", "docker", "nix", "systemctl", "gh", "tix"]
)
_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_WORD = re.compile(r"[A-Za-z0-9._+/-]+")
_PROG = re.compile(r"[A-Za-z0-9._+-]{1,%d}" % LABEL_CHARS)  # noqa: UP031
_SUB = re.compile(r"[a-z][a-z0-9-]{0,%d}" % (LABEL_CHARS - 1))  # noqa: UP031
_ENV_ARG_FLAGS = frozenset({"-u", "-C", "-S", "--unset", "--chdir", "--split-string"})


def cmd_label(command) -> str:
    """Privacy-conservative label for a shell command: the program's basename, plus the next word
    only for a few subcommand tools. Nothing else from the command line leaves the forwarder.
    Leading NAME=value words and `env` (with its flags and assignments) are skipped. A command
    that does not parse, or whose program word is odd, is just "?". Idempotent on its own output.
    Keep in sync with tix/live/hook.py (a test compares them)."""
    if not isinstance(command, str) or not command.strip():
        return ""
    try:
        words = shlex.split(command)
    except ValueError:
        return "?"
    i = 0
    while i < len(words):
        w = words[i]
        if _ASSIGN.match(w):
            i += 1
        elif os.path.basename(w) == "env":
            i += 1
            while i < len(words) and (words[i].startswith("-") or _ASSIGN.match(words[i])):
                i += 2 if words[i] in _ENV_ARG_FLAGS else 1
        else:
            break
    if i >= len(words):
        return "?"
    if not _WORD.fullmatch(words[i]):  # redirections (`</x tool`), expansions, globs: fail closed
        return "?"
    prog = os.path.basename(words[i])
    if not _PROG.fullmatch(prog):
        return "?"
    if prog in SUBCMD_TOOLS and i + 1 < len(words) and _SUB.fullmatch(words[i + 1]):
        return f"{prog} {words[i + 1]}"
    return prog


def finite(v) -> TypeGuard[float]:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def reduce(payload: dict, ts: float | None = None) -> dict | None:
    """Hook payload -> the minimal event the state machine needs. Drops prompts, tool inputs and
    outputs, messages and transcripts by construction (whitelist, not blacklist)."""
    if not isinstance(payload, dict):
        return None
    ev = payload.get("hook_event_name", payload.get("ev"))
    sid = payload.get("session_id", payload.get("sid"))
    if not isinstance(ev, str) or not isinstance(sid, str) or not ev or not sid:
        return None
    out: dict = {"ev": ev[:40], "sid": sid[:80]}
    aid = payload.get("agent_id", payload.get("aid"))
    if isinstance(aid, str) and aid:
        out["aid"] = aid[:80]
    atype = payload.get("agent_type", payload.get("atype"))
    if isinstance(atype, str) and atype:
        out["atype"] = atype[:60]
    tool = payload.get("tool_name", payload.get("tool"))
    if isinstance(tool, str) and tool:
        out["tool"] = tool[:80]
    tuid = payload.get("tool_use_id", payload.get("tuid"))
    if isinstance(tuid, str) and tuid:
        out["tuid"] = tuid[:80]
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        out["cwd"] = cwd[:300]
    ntype = payload.get("notification_type", payload.get("ntype"))
    if isinstance(ntype, str) and ntype:
        out["ntype"] = ntype[:40]
    cmd = payload.get("cmd")
    if not isinstance(cmd, str) and tool == "Bash":
        ti = payload.get("tool_input")
        cmd = ti.get("command") if isinstance(ti, dict) else ""
    lab = cmd_label(cmd)
    if lab:
        out["cmd"] = lab
    dur = payload.get("duration_ms", payload.get("dur"))
    if finite(dur):
        out["dur"] = int(dur)
    intr = payload.get("is_interrupt", payload.get("intr"))
    if intr is True:
        out["intr"] = True
    bg = payload.get("bg")
    if bg is None and isinstance(payload.get("background_tasks"), list):
        bg = len(payload["background_tasks"])
    if isinstance(bg, int) and not isinstance(bg, bool) and bg:
        out["bg"] = bg
    ctx = payload.get("ctx")
    if isinstance(ctx, int) and not isinstance(ctx, bool) and 0 < ctx <= CTX_MAX:
        out["ctx"] = ctx
        model = payload.get("model")
        if isinstance(model, str) and MODEL_RE.fullmatch(model):
            out["model"] = model
    lim = payload.get("lim")
    if "ctx" in out and isinstance(lim, int) and not isinstance(lim, bool) and 0 < lim <= CTX_MAX:
        out["lim"] = lim  # a window size the source itself reported (transcript tailer, Codex)
    host = payload.get("host")
    if isinstance(host, str) and HOST_RE.fullmatch(host):
        out["host"] = host  # which machine the agent runs on (a name, never a command)
    box = payload.get("box")
    if isinstance(box, str) and BOX_RE.fullmatch(box):
        out["box"] = (
            box  # the site box a Bash command sent work to, derived where the command was seen
        )
    if payload.get("src") == "tail":
        out["src"] = "tail"  # inferred from transcript files, not from hooks
    t = ts if ts is not None else payload.get("ts")
    if finite(t):
        out["ts"] = float(t)
    return out


@dataclass
class Config:
    long_tool: float = 60.0
    very_long_tool: float = 600.0
    idle_after: float = 90.0  # Stop-waiting this long displays as idle (asleep)
    expire_after: float = 1800.0  # silent session removed
    ended_linger: float = 30.0  # finished subagent stays visible this long
    history: float = 7200.0  # rolling history kept per agent
    ctx_limit: int | None = None  # force this window size for every agent (daemon flag)


@dataclass
class OpenTool:
    name: str
    detail: str
    started: float
    box: str = ""  # site box this call sends work to ("" = none)


@dataclass
class Agent:
    aid: str
    atype: str = ""
    state: str = "inference"
    wait_kind: str = ""
    since: float = 0.0
    created: float = 0.0
    last_ts: float = 0.0
    ended_at: float = 0.0
    tools: dict[str, OpenTool] = field(default_factory=dict)
    tomb: deque = field(default_factory=lambda: deque(maxlen=256))  # closed tool ids
    hist: list[list] = field(default_factory=list)  # [state, t0, t1, wait_kind], closed
    long: list[list] = field(default_factory=list)  # [t0, t1] spans of closed calls past long_tool
    wait_for: set = field(default_factory=set)  # open tool ids a permission/dialog wait belongs to
    wait_bound: bool = False
    ctx: int = 0  # tokens in the context window at the newest assistant message (0 = unknown)
    ctx_model: str = ""
    ctx_lim: int = 0  # window size reported by the source, 0 = use the model table
    ctx_at: float = 0.0
    ctx_reset: float = 0.0  # when the count last fell sharply (compaction or clear)


@dataclass
class Session:
    sid: str
    cwd: str = ""
    host: str = (
        ""  # machine the session's events came from (first writer wins; a hook beats a tailer)
    )
    host_src: str = ""
    host_warned: bool = False
    src: str = "hook"  # "tail" while every event so far was inferred from transcript files
    created: float = 0.0
    last_ts: float = 0.0
    agents: dict[str, Agent] = field(default_factory=dict)


def label_of(cwd: str) -> str:
    parts = [p for p in (cwd or "").replace("\\", "/").split("/") if p]
    return parts[-1] if parts else "session"


class Machine:
    def __init__(self, cfg: Config | None = None):
        self.cfg = cfg or Config()
        self.sessions: dict[str, Session] = {}

    # ---- mutation -----------------------------------------------------------------------

    def _agent(self, s: Session, aid: str, atype: str, t: float, state: str) -> Agent:
        a = s.agents.get(aid)
        if a is None:
            a = Agent(aid=aid, atype=atype, state=state, since=t, created=t, last_ts=t)
            s.agents[aid] = a
        elif atype and not a.atype:
            a.atype = atype
        return a

    def _set(self, a: Agent, state: str, t: float, kind: str = "") -> bool:
        t = max(t, a.since)
        if a.state == state and a.wait_kind == kind:
            return False
        if a.state != "ended":
            a.hist.append([a.state, a.since, t, a.wait_kind])
        a.state, a.wait_kind, a.since = state, kind, t
        if state != "wait" or kind == "stop":
            a.wait_for, a.wait_bound = set(), False
        cut = t - self.cfg.history
        while a.hist and a.hist[0][2] < cut:
            a.hist.pop(0)
        while a.long and a.long[0][1] < cut:
            a.long.pop(0)
        return True

    def _close_tool(self, a: Agent, tuid: str, t: float) -> bool:
        tool = a.tools.pop(tuid, None)
        a.tomb.append(tuid)
        a.wait_for.discard(tuid)
        if tool is None:
            return False
        if t - tool.started > self.cfg.long_tool:
            a.long.append([tool.started + self.cfg.long_tool, t])
            a.long.sort()
        return True

    def _clear_tools(self, a: Agent, t: float) -> None:
        for tuid in list(a.tools):
            self._close_tool(a, tuid, t)

    def _wait_on(self, a: Agent, t: float, kind: str, candidates: set) -> bool:
        """Enter or extend a wait on S that belongs to the open calls in `candidates`."""
        changed = self._set(a, "wait", t, kind)
        if candidates:
            a.wait_for |= candidates
            a.wait_bound = True
        return changed

    def _after_tool_closed(self, a: Agent, t: float) -> None:
        if a.state == "ended":
            return
        if a.state == "wait" and a.wait_kind in ("permission", "notification"):
            # the wait belongs to specific calls; it ends when they are all done
            still = a.wait_for & set(a.tools) if a.wait_bound else set(a.tools)
            if still:
                return
            self._set(a, "tool" if a.tools else "inference", t)
            return
        if a.tools:
            if a.state == "inference":  # a stray late Pre re-opened work; show it
                self._set(a, "tool", t)
            return
        if a.state in ("tool", "inference"):
            self._set(a, "inference", t)

    def _ctx(self, a: Agent, e: dict, t: float) -> bool:
        n, m = e.get("ctx"), e.get("model", "")
        if not isinstance(n, int) or isinstance(n, bool) or n <= 0:
            return False
        if a.ctx >= CTX_RESET_MIN and n <= a.ctx * CTX_RESET_RATIO:
            a.ctx_reset = t
        changed = n != a.ctx or bool(m and m != a.ctx_model)
        a.ctx, a.ctx_at = n, t
        if e.get("lim"):
            a.ctx_lim = e["lim"]
        if m:
            a.ctx_model = m
        return changed

    def _ts(self, e: dict, now: float) -> float:
        t = e.get("ts")
        if not finite(t) or abs(t - now) > 86400:
            return now
        return float(t)

    def apply(self, e: dict, now: float | None = None) -> str | None:
        """Apply one reduced event. Returns the session id when anything visible changed."""
        now = time.time() if now is None else now
        ev, sid = e.get("ev"), e.get("sid")
        if not ev or not sid:
            return None
        t = self._ts(e, now)
        s = self.sessions.get(sid)
        if s is None:
            if ev == "SessionEnd":
                return None
            s = self.sessions[sid] = Session(sid=sid, created=t, last_ts=t)
        s.last_ts = max(s.last_ts, t)
        s.src = "tail" if e.get("src") == "tail" else "hook"
        if e.get("cwd") and (e.get("aid") in (None, "", MAIN) or not s.cwd):
            s.cwd = e["cwd"]  # a subagent in another worktree must not rename the session
        if e.get("host"):
            hook_ev = e.get("src") != "tail"
            if not s.host or (hook_ev and s.host_src == "tail"):
                s.host, s.host_src = e["host"], ("hook" if hook_ev else "tail")
            elif e["host"] != s.host and not s.host_warned:
                s.host_warned = True  # first writer wins; a second machine reporting it is a mirror
                print(
                    f"tix live: session {sid[:12]} reported by {e['host']} but is on {s.host}; keeping {s.host}",
                    file=sys.stderr,
                    flush=True,
                )
        if ev == "SessionEnd":
            for a in s.agents.values():
                if a.state != "ended":
                    self._set(a, "ended", t)
                    a.ended_at = t
            s.agents.pop(MAIN, None)
            self.sessions.pop(sid, None)
            return sid
        aid = e.get("aid") or MAIN
        atype = e.get("atype", "")
        is_sub = aid != MAIN
        changed = False

        if ev == "SubagentStart":
            a = s.agents.get(aid)
            if a is None:
                self._agent(s, aid, atype, t, "inference")
                changed = True
            else:  # resumed subagent
                a.atype = atype or a.atype
                a.ended_at = 0.0
                changed = self._set(a, "inference", t)
            s.agents.setdefault(MAIN, Agent(aid=MAIN, state="idle", since=t, created=t, last_ts=t))
            return sid
        if ev == "SubagentStop":
            a = s.agents.get(aid)
            if a is None or not is_sub:
                return None
            self._clear_tools(a, t)
            self._ctx(a, e, t)
            if self._set(a, "ended", t):
                a.ended_at = t
            return sid

        a = s.agents.get(aid)
        if a is None:
            first = "idle" if ev == "SessionStart" else "inference"
            a = self._agent(s, aid, atype, t, first)
            changed = True
        a.last_ts = max(a.last_ts, t)
        if a.state == "ended":  # late event for a finished subagent
            return None
        changed |= self._ctx(a, e, t)

        if ev == "SessionStart":
            if not a.tools and a.state == "inference" and a.since == a.created:
                changed |= self._set(a, "idle", t)
        elif ev == "UserPromptSubmit":
            self._clear_tools(a, t)
            changed |= self._set(a, "inference", t)
        elif ev == "PreToolUse":
            tuid = e.get("tuid") or f"anon-{len(a.tools)}-{t}"
            if tuid in a.tomb or tuid in a.tools:  # finished already, or a duplicate Pre
                return sid if changed else None
            a.tools[tuid] = OpenTool(e.get("tool") or "tool", e.get("cmd", ""), t, e.get("box", ""))
            changed = True  # the visible tool count changed even if the state did not
            if not (a.state == "wait" and a.wait_bound):  # a sibling starting does not answer
                self._set(a, "tool", t)  # a pending prompt for another call
        elif ev in ("PostToolUse", "PostToolUseFailure", "PermissionDenied"):
            tuid = e.get("tuid")
            if tuid:
                if tuid in a.tomb:
                    return sid if changed else None  # duplicate Post
                changed |= self._close_tool(a, tuid, t)
            elif a.tools and ev != "PermissionDenied":
                # no id: close the oldest open call of the same tool name, if any
                for k, v in list(a.tools.items()):
                    if v.name == e.get("tool"):
                        changed |= self._close_tool(a, k, t)
                        break
            before = (a.state, a.wait_kind)
            self._after_tool_closed(a, t)
            changed |= before != (a.state, a.wait_kind)
        elif ev == "PostToolBatch":
            if not a.tools and a.state == "tool":
                changed |= self._set(a, "inference", t)
        elif ev == "PermissionRequest":
            name = e.get("tool")
            cands = {k for k, v in a.tools.items() if name and v.name == name} or set(a.tools)
            changed |= self._wait_on(a, t, "permission", cands)
        elif ev == "Notification":
            nt = e.get("ntype", "")
            if nt == "permission_prompt":
                if not (a.state == "wait" and a.wait_kind == "permission"):
                    changed |= self._wait_on(a, t, "permission", set(a.tools))
            elif nt in ("elicitation_dialog", "elicitation_url_dialog", "agent_needs_input"):
                changed |= self._wait_on(a, t, "notification", set(a.tools))
            elif nt == "idle_prompt" and a.state == "wait" and a.wait_kind == "stop":
                changed |= self._set(a, "idle", t)
        elif ev in ("Stop", "StopFailure"):
            self._clear_tools(a, t)
            changed |= self._set(a, "wait", t, "stop")
        else:
            return None  # unknown event: ignore without touching state
        return sid if changed else None

    def expire(self, now: float) -> list[str]:
        """Drop silent sessions and lingering finished subagents. Returns changed session ids
        (a vanished session is reported by `sid not in self.sessions`)."""
        out = []
        for sid, s in list(self.sessions.items()):
            if now - s.last_ts > self.cfg.expire_after:
                del self.sessions[sid]
                out.append(sid)
                continue
            for aid, a in list(s.agents.items()):
                if a.state == "ended" and now - a.ended_at > self.cfg.ended_linger:
                    del s.agents[aid]
                    out.append(sid)
        return out

    # ---- views --------------------------------------------------------------------------

    def shown(self, a: Agent, now: float) -> str:
        """Display state including the derived ones."""
        c = self.cfg
        if a.state == "tool" and a.tools:
            el = now - min(t.started for t in a.tools.values())
            if el >= c.very_long_tool:
                return "very_long_tool"
            if el >= c.long_tool:
                return "long_tool"
            return "tool"
        if a.state == "wait" and a.wait_kind == "stop" and now - a.since >= c.idle_after:
            return "idle"
        if a.state == "wait":
            return "waiting_on_s"
        return a.state

    def intervals(self, a: Agent, now: float, window: float) -> list[list]:
        """[state, t0, t1] clipped to the window, open interval ends at now. A Stop wait is
        split into waiting_on_s then idle at idle_after, so the strip shows sleep as sleep."""
        lo = now - window
        raw = [(s, t0, t1, kind) for s, t0, t1, kind in a.hist]
        if a.state != "ended":
            raw.append((a.state, a.since, max(now, a.since), a.wait_kind))
        out: list[list] = []
        for s, t0, t1, kind in raw:
            if t1 < lo:
                continue
            segs = [(s, t0, t1)]
            if s == "wait" and kind == "stop" and t1 - t0 > self.cfg.idle_after:
                m = t0 + self.cfg.idle_after
                segs = [("wait", t0, m), ("idle", m, t1)]
            for ss, x0, x1 in segs:
                x0, x1 = max(x0, lo), min(x1, now)
                if x1 > x0:
                    out.append([ss, round(x0, 3), round(x1, 3)])
        return out

    def agent_view(self, s: Session, a: Agent, now: float, window: float) -> dict:
        d = {
            "aid": a.aid,
            "type": a.atype,
            "main": a.aid == MAIN,
            "state": a.state,
            "shown": self.shown(a, now),
            "wait": a.wait_kind,
            "since": a.since,
            "iv": self.intervals(a, now, window),
        }
        lo = now - window
        d["long"] = [[max(x, lo), y] for x, y in a.long if y >= lo]
        d["opened"] = sorted(t.started for t in a.tools.values())
        if a.ctx:
            d["ctx"] = {
                "n": a.ctx,
                "limit": self.cfg.ctx_limit or a.ctx_lim or context_limit(a.ctx_model, a.ctx),
                "model": a.ctx_model,
                "reset": a.ctx_reset,
            }
        used: dict[str, float] = {}
        for tl in a.tools.values():
            if tl.box:
                used[tl.box] = min(tl.started, used.get(tl.box, tl.started))
        if used:  # boxes this agent's open calls send work to, and since when
            d["boxes"] = [
                {"box": b, "since": t} for b, t in sorted(used.items(), key=lambda kv: kv[1])
            ]
        if a.tools:
            oldest = min(a.tools.values(), key=lambda x: x.started)
            d["tool"] = {
                "name": oldest.name,
                "detail": oldest.detail,
                "started": oldest.started,
                "n": len(a.tools),
            }
        return d

    def session_view(self, sid: str, now: float, window: float = 1800.0) -> dict | None:
        s = self.sessions.get(sid)
        if s is None:
            return None
        ags = sorted(s.agents.values(), key=lambda a: (a.aid != MAIN, a.created))
        return {
            "sid": s.sid,
            "short": s.sid[:8],
            "label": label_of(s.cwd),
            "host": s.host,
            "src": s.src,
            "created": s.created,
            "last": s.last_ts,
            "agents": [self.agent_view(s, a, now, window) for a in ags],
        }

    def snapshot(self, now: float, window: float = 1800.0) -> dict:
        c = self.cfg
        return {
            "now": now,
            "cfg": {
                "long_tool": c.long_tool,
                "very_long_tool": c.very_long_tool,
                "idle_after": c.idle_after,
                "window": window,
            },
            "sessions": [
                self.session_view(sid, now, window)
                for sid in sorted(self.sessions, key=lambda k: self.sessions[k].created)
            ],
        }
