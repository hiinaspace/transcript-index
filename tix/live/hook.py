#!/usr/bin/env python3
"""Claude Code hook forwarder for `tix live`. Standalone on purpose: stdlib only, imports nothing
from tix, so `python3 hook.py` starts in a few ms. Reads one hook payload on stdin, sends a
reduced event to the daemon, prints nothing, and exits 0 in every case (daemon down or slow,
bad input, anything). It never blocks a session for more than TIMEOUT seconds.

Only what the state machine needs is sent: event name, session id, agent id/type, tool name,
tool_use_id, cwd, notification type, a two-word Bash prefix, duration, interrupt flag, and a
count of background tasks. Prompts, tool inputs and outputs, and assistant messages are never
forwarded. Keep reduce() in sync with tix/live/state.py (a test compares them).

Env: TIX_LIVE_URL (default http://127.0.0.1:8766/hook).
"""

import json
import os
import sys
import time

TIMEOUT = 0.3
MAX_STDIN = 8 * 1024 * 1024
URL = os.environ.get("TIX_LIVE_URL", "http://127.0.0.1:8766/hook")
WORDS, CHARS = 2, 24


def _prefix(command):
    if not isinstance(command, str):
        return ""
    words = [w for w in command.split() if w]
    while words and "=" in words[0] and not words[0].startswith(("-", "=")):
        words.pop(0)
    return " ".join(w[:CHARS] for w in words[:WORDS])[: CHARS * 2]


def _s(v, n):
    return v[:n] if isinstance(v, str) and v else None


def reduce(p, ts):
    if not isinstance(p, dict):
        return None
    ev, sid = _s(p.get("hook_event_name"), 40), _s(p.get("session_id"), 80)
    if not ev or not sid:
        return None
    tool = _s(p.get("tool_name"), 80)
    out = {"ev": ev, "sid": sid}
    for key, val in (
        ("aid", _s(p.get("agent_id"), 80)),
        ("atype", _s(p.get("agent_type"), 60)),
        ("tool", tool),
        ("tuid", _s(p.get("tool_use_id"), 80)),
        ("cwd", _s(p.get("cwd"), 300)),
        ("ntype", _s(p.get("notification_type"), 40)),
    ):
        if val:
            out[key] = val
    if tool == "Bash":
        ti = p.get("tool_input")
        cmd = _prefix(ti.get("command")) if isinstance(ti, dict) else ""
        if cmd:
            out["cmd"] = cmd
    d = p.get("duration_ms")
    if isinstance(d, (int, float)) and not isinstance(d, bool):
        out["dur"] = int(d)
    if p.get("is_interrupt") is True:
        out["intr"] = True
    bt = p.get("background_tasks")
    if isinstance(bt, list) and bt:
        out["bg"] = len(bt)
    out["ts"] = ts
    return out


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_STDIN)
        ev = reduce(json.loads(raw), time.time())
        if ev is None:
            return
        body = json.dumps(ev, separators=(",", ":")).encode()
        from http.client import HTTPConnection
        from urllib.parse import urlsplit

        u = urlsplit(URL)
        c = HTTPConnection(u.hostname, u.port or 80, timeout=TIMEOUT)
        c.request("POST", u.path or "/hook", body, {"Content-Type": "application/json"})
        c.close()  # fire and forget: the daemon reads the body without us waiting for a reply
    except BaseException:  # noqa: BLE001 - nothing may ever escape into the session
        pass


if __name__ == "__main__":
    main()
    sys.exit(0)
