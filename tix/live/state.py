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

import time
from collections import deque
from dataclasses import dataclass, field

MAIN = "main"

# The only keys a reduced event may carry. Anything else is dropped by reduce().
REDUCED_KEYS = (
    "ev", "sid", "aid", "atype", "tool", "tuid", "cwd", "ts", "ntype", "cmd", "dur", "intr", "bg",
)

BASH_PREFIX_WORDS = 2
BASH_PREFIX_CHARS = 24


def cmd_prefix(command) -> str:
    """Short, low-risk prefix of a shell command: first two words, env assignments skipped."""
    if not isinstance(command, str):
        return ""
    words = [w for w in command.split() if w]
    while words and "=" in words[0] and not words[0].startswith(("-", "=")):
        words.pop(0)
    out = " ".join(w[:BASH_PREFIX_CHARS] for w in words[:BASH_PREFIX_WORDS])
    return out[:BASH_PREFIX_CHARS * 2]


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
    if cmd is None and tool == "Bash":
        ti = payload.get("tool_input")
        cmd = cmd_prefix(ti.get("command")) if isinstance(ti, dict) else ""
    if isinstance(cmd, str) and cmd:
        out["cmd"] = cmd[: BASH_PREFIX_CHARS * 2]
    dur = payload.get("duration_ms", payload.get("dur"))
    if isinstance(dur, (int, float)) and not isinstance(dur, bool):
        out["dur"] = int(dur)
    intr = payload.get("is_interrupt", payload.get("intr"))
    if intr is True:
        out["intr"] = True
    bg = payload.get("bg")
    if bg is None and isinstance(payload.get("background_tasks"), list):
        bg = len(payload["background_tasks"])
    if isinstance(bg, int) and not isinstance(bg, bool) and bg:
        out["bg"] = bg
    t = ts if ts is not None else payload.get("ts")
    if isinstance(t, (int, float)) and not isinstance(t, bool):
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


@dataclass
class OpenTool:
    name: str
    detail: str
    started: float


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


@dataclass
class Session:
    sid: str
    cwd: str = ""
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
        cut = t - self.cfg.history
        while a.hist and a.hist[0][2] < cut:
            a.hist.pop(0)
        return True

    def _after_tool_closed(self, a: Agent, t: float) -> None:
        if a.state == "ended":
            return
        if a.tools:
            if a.state == "inference":  # a stray late Pre re-opened work; show it
                self._set(a, "tool", t)
            return  # still tool, or waiting on a permission for a sibling
        if a.state in ("tool", "inference") or (a.state == "wait" and a.wait_kind == "permission"):
            self._set(a, "inference", t)

    def apply(self, e: dict, now: float | None = None) -> str | None:
        """Apply one reduced event. Returns the session id when anything visible changed."""
        now = time.time() if now is None else now
        ev, sid = e.get("ev"), e.get("sid")
        if not ev or not sid:
            return None
        t = e.get("ts")
        if not isinstance(t, (int, float)) or abs(t - now) > 86400:
            t = now
        s = self.sessions.get(sid)
        if s is None:
            if ev == "SessionEnd":
                return None
            s = self.sessions[sid] = Session(sid=sid, created=t, last_ts=t)
        s.last_ts = max(s.last_ts, t)
        if e.get("cwd"):
            s.cwd = e["cwd"]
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
            a.tools.clear()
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

        if ev == "SessionStart":
            if not a.tools and a.state == "inference" and a.since == a.created:
                changed |= self._set(a, "idle", t)
        elif ev == "UserPromptSubmit":
            a.tools.clear()
            changed |= self._set(a, "inference", t)
        elif ev == "PreToolUse":
            tuid = e.get("tuid") or f"anon-{len(a.tools)}-{t}"
            if tuid in a.tomb:  # its Post arrived first (out of order)
                return sid if changed else None
            if tuid not in a.tools:
                name = e.get("tool") or "tool"
                a.tools[tuid] = OpenTool(name, e.get("cmd", ""), t)
            changed |= self._set(a, "tool", t)
        elif ev in ("PostToolUse", "PostToolUseFailure", "PermissionDenied"):
            tuid = e.get("tuid")
            if tuid:
                if tuid in a.tools:
                    del a.tools[tuid]
                    changed = True
                else:
                    a.tomb.append(tuid)
            elif a.tools and ev != "PermissionDenied":
                # no id: close the oldest open call of the same tool name, if any
                for k, v in list(a.tools.items()):
                    if v.name == e.get("tool"):
                        del a.tools[k]
                        changed = True
                        break
            self._after_tool_closed(a, t)
            changed = True
        elif ev == "PostToolBatch":
            if not a.tools and a.state == "tool":
                changed |= self._set(a, "inference", t)
        elif ev == "PermissionRequest":
            changed |= self._set(a, "wait", t, "permission")
        elif ev == "Notification":
            nt = e.get("ntype", "")
            if nt == "permission_prompt":
                changed |= self._set(a, "wait", t, "permission")
            elif nt in ("elicitation_dialog", "elicitation_url_dialog", "agent_needs_input"):
                changed |= self._set(a, "wait", t, "notification")
            elif nt == "idle_prompt" and a.state == "wait" and a.wait_kind == "stop":
                changed |= self._set(a, "idle", t)
        elif ev in ("Stop", "StopFailure"):
            a.tools.clear()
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
