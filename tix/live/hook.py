#!/usr/bin/env python3
"""Claude Code hook forwarder for `tix live`. Standalone on purpose: stdlib only, imports nothing
from tix, so `python3 hook.py` starts in a few ms. Reads one hook payload on stdin, sends a
reduced event to the daemon, prints nothing, and exits 0 in every case (daemon down or slow,
bad input, anything). It never blocks a session for more than TIMEOUT seconds.

Only what the state machine needs is sent: event name, session id, agent id/type, tool name,
tool_use_id, cwd, notification type, a Bash command label (program name, plus a subcommand for a few tools), duration, interrupt flag, and a
count of background tasks. On Stop, SubagentStop and PostToolUse only, the tail of the transcript is
read for the newest assistant message's token usage; two things come out of it, a token count (input
+ cache read + cache creation) and a model id that matches a strict pattern. No transcript text is
ever forwarded. Prompts, tool inputs and outputs, and assistant messages are never forwarded. Keep reduce() in sync with tix/live/state.py (a test compares them).

Also sent: `host` (this machine's name; TIX_LIVE_HOST overrides it) and, when TIX_LIVE_SITE names a
site file, `box`: the id of the site box a Bash command sends work to (ssh to an alias, a job
submitter pattern). Only that id leaves; the command text is matched here and dropped.

Env: TIX_LIVE_URL (default http://127.0.0.1:8766/hook), TIX_LIVE_HOST, TIX_LIVE_SITE.
"""

import json
import math
import os
import re
import shlex
import socket
import stat
import sys
import time

TIMEOUT = 0.3
MAX_STDIN = 8 * 1024 * 1024
URL = os.environ.get("TIX_LIVE_URL", "http://127.0.0.1:8766/hook")
LABEL_CHARS = 24
SUBCMD_TOOLS = frozenset(
    ["git", "uv", "cargo", "npm", "pnpm", "kubectl", "docker", "nix", "systemctl", "gh", "tix"]
)
_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_WORD = re.compile(r"[A-Za-z0-9._+/-]+")
_PROG = re.compile(r"[A-Za-z0-9._+-]{1,%d}" % LABEL_CHARS)  # noqa: UP031
_SUB = re.compile(r"[a-z][a-z0-9-]{0,%d}" % (LABEL_CHARS - 1))  # noqa: UP031
TAIL_BYTES = 256 * 1024
CTX_EVENTS = frozenset(("Stop", "SubagentStop", "PostToolUse"))
CTX_MAX = 10**9
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,63}")
_ENV_ARG_FLAGS = frozenset({"-u", "-C", "-S", "--unset", "--chdir", "--split-string"})
_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
_BOX = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")


def host_name():
    h = os.environ.get("TIX_LIVE_HOST") or socket.gethostname().split(".")[0]
    return h if isinstance(h, str) and _HOST.fullmatch(h) else None


def box_for(p):
    """Site box id for a Bash tool payload, or None. The site file is only loaded when asked for."""
    path = os.environ.get("TIX_LIVE_SITE")
    if not path or p.get("tool_name") != "Bash":
        return None
    ti = p.get("tool_input")
    cmd = ti.get("command") if isinstance(ti, dict) else None
    if not isinstance(cmd, str):
        return None
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import sitefile  # ty: ignore[unresolved-import]  # sibling module found via sys.path insert above

        return sitefile.load(path).match_command(cmd)
    except BaseException:  # noqa: BLE001
        return None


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
    if not _WORD.fullmatch(words[i]):  # redirections (`</x tool`), expansions, globs: fail closed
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
        return (
            u.scheme,
            u.hostname,
            u.port or (443 if u.scheme == "https" else 80),
            u.path or "/hook",
        )
    except ValueError:
        return None


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _s(v, n):
    return v[:n] if isinstance(v, str) and v else None


def _count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= CTX_MAX else None


def usage_tail(path, main_only=False, tail=TAIL_BYTES):
    """(context_tokens, model) from the newest assistant record in the last `tail` bytes of a
    transcript, or None. Only two numbers' worth of facts leave this function: the sum of
    input_tokens, cache_read_input_tokens and cache_creation_input_tokens, and the model id when
    it matches _MODEL. A cut first line, a half-written last line, junk lines and files without
    usage are all skipped. `main_only` ignores sidechain (subagent) records."""
    try:
        if not isinstance(path, str) or not path:
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            size = os.fstat(fd).st_size
            off = max(0, size - tail)
            os.lseek(fd, off, os.SEEK_SET)
            data = os.read(fd, tail)
        finally:
            os.close(fd)
        lines = data.split(b"\n")
        if off > 0:
            lines = lines[1:]  # the first line is cut in the middle
        for line in reversed(lines):
            if b'"usage"' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue  # truncated or damaged line
            if not isinstance(rec, dict) or rec.get("type") != "assistant":
                continue
            if main_only and rec.get("isSidechain") is True:
                continue
            msg = rec.get("message")
            use = msg.get("usage") if isinstance(msg, dict) else None
            if not isinstance(use, dict):
                continue
            parts = [
                _count(use.get(k))
                for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
            ]
            parts = [x or 0 for x in parts if x is not None]
            total = sum(parts)
            if total <= 0 or total > CTX_MAX:
                continue
            model = msg.get("model")
            return total, (model if isinstance(model, str) and _MODEL.fullmatch(model) else "")
    except BaseException:  # noqa: BLE001
        pass
    return None


def ctx_for(p):
    """Usage for a hook payload, only on the events that carry it. A subagent's own events use
    its own transcript (agent_transcript_path) or nothing; they never borrow the main one."""
    if not isinstance(p, dict) or p.get("hook_event_name") not in CTX_EVENTS:
        return None
    if p.get("agent_id"):
        return usage_tail(p.get("agent_transcript_path"))
    return usage_tail(p.get("transcript_path"), main_only=True)


def reduce(p, ts, ctx=None, host=None, box=None):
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
    if isinstance(ctx, tuple) and len(ctx) == 2 and _count(ctx[0]):
        out["ctx"] = ctx[0]
        if isinstance(ctx[1], str) and _MODEL.fullmatch(ctx[1]):
            out["model"] = ctx[1]
    if isinstance(host, str) and _HOST.fullmatch(host):
        out["host"] = host
    if isinstance(box, str) and _BOX.fullmatch(box):
        out["box"] = box
    out["ts"] = ts
    return out


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_STDIN)
        p = json.loads(raw)
        ev = reduce(p, time.time(), ctx_for(p), host_name(), box_for(p))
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
