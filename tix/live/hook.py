#!/usr/bin/env python3
"""Claude Code hook forwarder for `tix live`. Standalone on purpose: stdlib only, imports nothing
from tix, so `python3 hook.py` starts in a few ms. Reads one hook payload on stdin, sends a
reduced event to the daemon, prints nothing, and exits 0 in every case (daemon down or slow,
bad input, anything). It never blocks a session for more than TIMEOUT seconds.

Only what the state machine needs is sent: event name, session id, agent id/type, tool name,
tool_use_id, cwd, notification type, a Bash command label (program name, plus a subcommand for a few tools), duration, interrupt flag, and a
count of background tasks. Prompts, tool inputs and outputs, and assistant messages are never
forwarded. Keep reduce() in sync with tix/live/state.py (a test compares them).

Env: TIX_LIVE_URL (default http://127.0.0.1:8766/hook).
"""

import json
import math
import os
import re
import shlex
import sys
import time

TIMEOUT = 0.3
MAX_STDIN = 8 * 1024 * 1024
URL = os.environ.get("TIX_LIVE_URL", "http://127.0.0.1:8766/hook")
LABEL_CHARS = 24
SUBCMD_TOOLS = frozenset("git uv cargo npm pnpm kubectl docker nix systemctl gh tix".split())
_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_PROG = re.compile(r"[A-Za-z0-9._+-]{1,%d}" % LABEL_CHARS)
_SUB = re.compile(r"[a-z][a-z0-9-]{0,%d}" % (LABEL_CHARS - 1))
_ENV_ARG_FLAGS = frozenset({"-u", "-C", "-S", "--unset", "--chdir", "--split-string"})


def cmd_label(command):
    """Program basename, plus the next word only for a few subcommand tools; nothing else from
    the command line. See tix/live/state.py cmd_label (same policy, a test compares them)."""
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
    prog = os.path.basename(words[i])
    if not _PROG.fullmatch(prog):
        return "?"
    if prog in SUBCMD_TOOLS and i + 1 < len(words) and _SUB.fullmatch(words[i + 1]):
        return f"{prog} {words[i + 1]}"
    return prog


def target(url):
    """(scheme, host, port, path) for http or https URLs; None for anything else (send nothing)."""
    try:
        from urllib.parse import urlsplit

        u = urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            return None
        return (u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80), u.path or "/hook")
    except ValueError:
        return None


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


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
        cmd = cmd_label(ti.get("command")) if isinstance(ti, dict) else ""
        if cmd:
            out["cmd"] = cmd
    d = p.get("duration_ms")
    if _finite(d):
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
        t = target(URL)
        if t is None:  # unsupported scheme: send nothing
            return
        scheme, host, port, path = t
        if scheme == "https":
            from http.client import HTTPSConnection

            c = HTTPSConnection(host, port, timeout=TIMEOUT)
        else:
            from http.client import HTTPConnection

            c = HTTPConnection(host, port, timeout=TIMEOUT)
        c.request("POST", path, body, {"Content-Type": "application/json"})
        c.close()  # fire and forget: the daemon reads the body without us waiting for a reply
    except BaseException:  # noqa: BLE001 - nothing may ever escape into the session
        pass


if __name__ == "__main__":
    main()
    sys.exit(0)
