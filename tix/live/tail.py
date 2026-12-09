"""`tix live tail`: feed the daemon from transcript files, for sessions that were started without
the hooks (hooks are read once, at session start). Stdlib only, light imports.

It follows Claude Code transcripts (`<root>/<project>/<session>.jsonl`, and subagents in
`<session>/subagents/**/agent-*.jsonl`) and Codex rollouts (`rollout-*.jsonl`), turns appended
records into the same reduced events the hook forwarder sends, and posts them in small batches.
Every event is built from a whitelist (ids, cwd, tool name or command label, numbers, model id)
and passed through state.reduce; prompt, tool input, tool output and assistant text are read to
decide what happened and never stored in an event.

What is inferred, not seen: a tool starts when its assistant record was written, ends when its
result record was written; permission prompts leave no trace in a transcript, so a session
waiting on a permission shows as a tool running. Events carry src="tail"; the daemon ignores them
for a session whose hooks have reported recently.

Cost: files active in the last few minutes are polled by stat every POLL_ACTIVE seconds (a read
only when size or mtime changed), older ones every POLL_IDLE; new files are found by a directory
scan every SCAN seconds.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field

from . import hook, sitefile
from .state import CTX_MAX, MODEL_RE, cmd_label, reduce

SITE: sitefile.Site | None = None  # set by run(): derives the `box` of Bash calls from the command
HOST: str | None = None  # this machine's name, sent as `host` on every event
INCLUDE_FOREIGN = False  # --include-foreign: also follow transcripts that were not written here


def is_foreign(cwd: str) -> bool:
    """A transcript whose recorded working directory does not exist on this machine was written
    elsewhere (a synced copy of another machine's transcript directory). The cwd is the one machine
    identity the records carry; a deleted project directory is also treated as foreign, which
    --include-foreign undoes. A synced path that exists on both machines cannot be told apart."""
    if INCLUDE_FOREIGN or not cwd or not os.path.isabs(cwd):
        return False
    return not os.path.isdir(cwd)


def box_of(command) -> str:
    """Site box id a command sends work to ("" when none or no site). The text itself is dropped."""
    return (SITE.match_command(command) if SITE else None) or ""


POLL_ACTIVE = 0.5
POLL_IDLE = 5.0
ACTIVE_FOR = 300.0
SCAN = 15.0
SEED_TAIL = 512 * 1024
CHUNK = 4 * 1024 * 1024
BATCH_BYTES = 12 * 1024
QUEUE_MAX = 20000
PROBE_BUSY = 1.0  # seconds between boot-id probes while there is something to send
PROBE_IDLE = 10.0  # ...and while there is not (a restarted daemon must get state back)
INTERRUPT = "[Request interrupted"
QUIET = 180.0  # inference with no transcript growth this long is not a model call: idle / done
TERMINAL_TOOLS = frozenset({"SubagentHandback"})  # a subagent's last act; its result ends the run
DONE_STATUS = frozenset({"completed", "failed", "killed", "cancelled", "stopped", "error"})
_TASK_ID = re.compile(r"<task-id>([A-Za-z0-9_-]{1,80})</task-id>")
_STATUS = re.compile(r"<status>([a-z_]{1,20})</status>")


def default_roots() -> list[str]:
    h = os.path.expanduser("~")
    return [os.path.join(h, ".claude", "projects"), os.path.join(h, ".codex", "sessions")]


def _ts(v) -> float | None:
    if not isinstance(v, str):
        return None
    try:
        return dt.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _num(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def _model(v) -> str:
    return v if isinstance(v, str) and MODEL_RE.fullmatch(v) else ""


@dataclass
class F:
    path: str
    kind: str  # "claude" | "sub" | "codex"
    off: int = 0
    ino: int = 0
    mtime: float = 0.0
    size: int = -1
    next_poll: float = 0.0
    sid: str = ""
    aid: str = ""
    atype: str = ""
    cwd: str = ""
    model: str = ""
    lim: int = 0
    started: bool = False
    pend: dict = field(default_factory=dict)  # usage waiting for the next event
    last_stop: bool = False  # newest record ended the turn (a finished subagent)
    phase: str = ""  # what the events so far imply: "inference", "tool" or "stop"
    open: set = field(default_factory=set)
    terminal: set = field(default_factory=set)  # ids of open hand-back tool calls
    ended_ts: float = 0.0  # the parent reported this subagent finished at this time
    quiet_done: bool = False
    foreign: bool = False


class Mapper:
    """Records -> reduced events, per file. Pure: no I/O, so tests feed it dicts."""

    def __init__(self, f: F):
        self.f = f
        self.completed: list = []  # (agent id, ts) the parent's transcript says have finished

    def _ev(self, out: list, ev: str, ts, **k):
        f = self.f
        if f.foreign:
            return
        e = {"ev": ev, "sid": f.sid, "src": "tail"}
        if f.kind == "sub":
            e["aid"] = f.aid
            if f.atype:
                e["atype"] = f.atype
        if f.cwd:
            e["cwd"] = f.cwd
        if HOST:
            e["host"] = HOST
        if ts is not None:
            e["ts"] = ts
        for key, val in k.items():
            if val:
                e[key] = val
        if f.pend:
            e.update(f.pend)
            f.pend = {}
        out.append(e)
        if ev == "PreToolUse":
            f.open.add(e.get("tuid") or f"?{len(f.open)}")
            f.phase = "tool"
        elif ev in ("PostToolUse", "PostToolUseFailure"):
            f.open.discard(e.get("tuid"))
            f.phase = "tool" if f.open else "inference"
        elif ev in ("UserPromptSubmit", "SubagentStart"):
            f.phase = "inference"
        elif ev in ("Stop", "SubagentStop"):
            f.open.clear()
            f.phase = "stop"

    def _usage(self, u, model, lim=0):
        if not isinstance(u, dict):
            return
        n = sum(
            _num(u.get(k))
            for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
        )
        if 0 < n <= CTX_MAX:
            self.f.pend = {"ctx": n}
            m = _model(model)
            if m:
                self.f.pend["model"] = m
            if lim:
                self.f.pend["lim"] = lim

    # ---- Claude Code ---------------------------------------------------------------

    def claude(self, rec: dict, out: list) -> None:
        f = self.f
        t = rec.get("type")
        is_sub = f.kind == "sub"
        if t == "attachment" and not is_sub:
            a = rec.get("attachment")
            if (
                isinstance(a, dict)
                and a.get("type") == "task_status"
                and a.get("status") in DONE_STATUS
                and isinstance(a.get("taskId"), str)
            ):
                self.completed.append((a["taskId"][:80], _ts(rec.get("timestamp"))))
            return
        if t not in ("user", "assistant"):
            return
        if rec.get("isSidechain") is True and not is_sub:
            return  # inline subagent records: the subagent files carry them
        sid = rec.get("sessionId")
        if isinstance(sid, str) and sid and not f.sid:
            f.sid = sid[:80]
        if not f.sid:
            f.sid = os.path.basename(f.path)[:-6][:80]
        cwd = rec.get("cwd")
        if isinstance(cwd, str) and cwd:
            f.cwd = cwd[:300]
            f.foreign = is_foreign(f.cwd)
        ts = _ts(rec.get("timestamp"))
        if is_sub and f.ended_ts:
            if ts is not None and ts <= f.ended_ts + 10:
                return  # the tail of a run the parent already reported finished
            f.ended_ts = 0.0  # later records: the agent was resumed
        if is_sub and not f.started:
            f.started = True
            self._ev(out, "SubagentStart", ts)
        msg = rec.get("message")
        if not isinstance(msg, dict):
            return
        content = msg.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if not isinstance(content, list):
            return
        if t == "assistant":
            if msg.get("model") != "<synthetic>":
                self._usage(msg.get("usage"), msg.get("model"))
            f.last_stop = False
            tools = False
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tools = True
                    tuid = _id if isinstance(_id := b.get("id"), str) else None
                    name = _nm if isinstance(_nm := b.get("name"), str) else "tool"
                    inp = b.get("input")
                    if is_sub and name in TERMINAL_TOOLS and tuid:
                        f.terminal.add(tuid)
                    cmd = box = ""
                    if name == "Bash" and isinstance(inp, dict):
                        cmd = cmd_label(inp.get("command"))
                        box = box_of(inp.get("command"))
                    self._ev(out, "PreToolUse", ts, tool=name[:80], tuid=tuid, cmd=cmd, box=box)
            sr = msg.get("stop_reason")
            if not tools and isinstance(sr, str) and sr and sr != "tool_use":
                f.last_stop = True
                self._ev(out, "SubagentStop" if is_sub else "Stop", ts)
            return
        # user record
        results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
        if results:
            f.last_stop = False
            for b in results:
                tuid = b.get("tool_use_id") if isinstance(b.get("tool_use_id"), str) else None
                self._ev(
                    out,
                    "PostToolUseFailure" if b.get("is_error") is True else "PostToolUse",
                    ts,
                    tuid=tuid,
                )
                if is_sub and tuid in f.terminal:
                    f.terminal.discard(tuid)
                    if b.get("is_error") is True:
                        continue  # the hand-back failed: the run goes on (retry or more work)
                    f.last_stop = True
                    f.started = False
                    self._ev(out, "SubagentStop", ts)
            tr = rec.get("toolUseResult")
            if (
                not is_sub
                and isinstance(tr, dict)
                and isinstance(tr.get("agentId"), str)
                and tr.get("status") in DONE_STATUS
            ):
                self.completed.append((tr["agentId"][:80], ts))  # a synchronous Agent call returned
            return
        if rec.get("isMeta") or is_sub:
            return
        origin = rec.get("origin")
        if isinstance(origin, dict) and origin.get("kind") == "task-notification":
            raw = "".join(
                b.get("text", "")
                for b in content
                if isinstance(b, dict) and isinstance(b.get("text"), str)
            )
            tid, st = _TASK_ID.search(raw), _STATUS.search(raw)
            if tid and st and st.group(1) in DONE_STATUS:
                self.completed.append((tid.group(1), ts))
        text = "".join(
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        )
        f.last_stop = False
        if text.startswith(INTERRUPT):
            self._ev(out, "Stop", ts)  # no hook fires on interrupt; the transcript does show it
        else:
            self._ev(out, "UserPromptSubmit", ts)

    # ---- Codex ---------------------------------------------------------------------

    def codex(self, rec: dict, out: list) -> None:
        f = self.f
        t, p = rec.get("type"), rec.get("payload")
        if not isinstance(p, dict):
            return
        ts = _ts(rec.get("timestamp"))
        if t == "session_meta":
            sid = p.get("id") or p.get("session_id")
            if isinstance(sid, str) and sid:
                f.sid = sid[:80]
            if isinstance(p.get("cwd"), str):
                f.cwd = p["cwd"][:300]
                f.foreign = is_foreign(f.cwd)
            if f.sid:
                self._ev(out, "SessionStart", ts)
            return
        if not f.sid:
            return
        pt = p.get("type")
        if t == "turn_context":
            f.model = _model(p.get("model")) or f.model
            if isinstance(p.get("cwd"), str) and p["cwd"]:
                f.cwd = p["cwd"][:300]
                f.foreign = is_foreign(f.cwd)
        elif t == "event_msg":
            if pt == "task_started":
                lim = p.get("model_context_window")
                f.lim = (
                    lim if isinstance(lim, int) and not isinstance(lim, bool) and lim > 0 else f.lim
                )
                self._ev(out, "UserPromptSubmit", ts)
            elif pt in ("task_complete", "turn_aborted"):
                self._ev(out, "Stop", ts)
            elif pt == "token_count":
                info = p.get("info")
                last = info.get("last_token_usage") if isinstance(info, dict) else None
                n = _num(last.get("input_tokens")) if isinstance(last, dict) else 0
                if 0 < n <= CTX_MAX:
                    lim = info.get("model_context_window")
                    lim = (
                        lim
                        if isinstance(lim, int) and not isinstance(lim, bool) and lim > 0
                        else f.lim
                    )
                    f.pend = {"ctx": n}
                    if f.model:
                        f.pend["model"] = f.model
                    if lim:
                        f.pend["lim"] = lim
        elif t == "response_item":
            if pt in ("function_call", "custom_tool_call", "local_shell_call"):
                name = p.get("name") if isinstance(p.get("name"), str) else "shell"
                cmd = box = ""
                if pt == "local_shell_call":
                    act = p.get("action")
                    c = act.get("command") if isinstance(act, dict) else None
                    if isinstance(c, list):
                        joined = " ".join(x for x in c if isinstance(x, str))
                        cmd, box = cmd_label(joined), box_of(joined)
                elif isinstance(p.get("arguments"), str):
                    try:
                        a = json.loads(p["arguments"])
                    except ValueError:
                        a = None
                    if isinstance(a, dict):
                        cmd = cmd_label(a.get("cmd", a.get("command")))
                        box = box_of(a.get("cmd", a.get("command")))
                cid = p.get("call_id") if isinstance(p.get("call_id"), str) else None
                self._ev(out, "PreToolUse", ts, tool=name[:80], tuid=cid, cmd=cmd, box=box)
            elif pt in (
                "function_call_output",
                "custom_tool_call_output",
                "local_shell_call_output",
            ):
                cid = p.get("call_id") if isinstance(p.get("call_id"), str) else None
                self._ev(out, "PostToolUse", ts, tuid=cid)

    def feed(self, rec: dict, out: list) -> None:
        (self.codex if self.f.kind == "codex" else self.claude)(rec, out)

    def flush_usage(self, out: list) -> None:
        if self.f.pend and self.f.sid:
            self._ev(out, "Notification", None, ntype="usage")


def kind_of(path: str) -> str | None:
    base = os.path.basename(path)
    if not base.endswith(".jsonl"):
        return None
    if base.startswith("rollout-"):
        return "codex"
    if base.startswith("agent-") and f"{os.sep}subagents{os.sep}" in path:
        return "sub"
    if f"{os.sep}subagents{os.sep}" in path:
        return None  # journals and other non-transcripts
    return "claude"


def discover(roots, cutoff: float, depth: int = 7):
    """Yield (path, mtime) of transcript files modified since `cutoff`. Directories are walked
    with scandir; only files that pass the name test are stat()ed."""
    stack = [(r, 0) for r in roots]
    while stack:
        d, lvl = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for ent in it:
                try:
                    if ent.is_dir(follow_symlinks=False):
                        if lvl < depth:
                            stack.append((ent.path, lvl + 1))
                    elif kind_of(ent.path) and ent.is_file(follow_symlinks=False):
                        m = ent.stat().st_mtime
                        if m >= cutoff:
                            yield ent.path, m
                except OSError:
                    continue


def _read(path: str, off: int, n: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        os.lseek(fd, off, os.SEEK_SET)
        return os.read(fd, n)
    finally:
        os.close(fd)


class Tailer:
    def __init__(self, url: str, roots, since_min: float = 30.0, post=None):
        self.url, self.roots, self.since = url, list(roots), since_min * 60
        self.files: dict[str, F] = {}
        self.queue: list[dict] = []
        self.post_fn = post or self._post
        self.boot = None
        self.done: dict[tuple, float] = {}  # (session, agent) -> when the parent saw it finish
        self.failed = False
        self.probed = 0.0
        self.warned = 0.0
        self.next_scan = 0.0
        self.stats = {"polls": 0, "reads": 0, "events": 0, "posted": 0, "rejected": 0}
        self.tgt = hook.target(url)

    # ---- files ---------------------------------------------------------------------

    def scan(self, now: float) -> None:
        self.next_scan = now + SCAN
        found = [p for p, _m in discover(self.roots, now - self.since) if p not in self.files]
        found.sort(
            key=lambda p: kind_of(p) == "sub"
        )  # parents first: they say which agents are done
        for path in found:
            self.add(path, seed=True)
        cut = now - self.since
        for k in [k for k, v in self.done.items() if v < cut]:
            del self.done[k]

    def add(self, path: str, seed: bool) -> None:
        kind = kind_of(path)
        if not kind:
            return
        f = F(path, kind)
        if kind == "sub":
            f.aid = os.path.basename(path)[len("agent-") : -6][:80]
            parent = path.split(f"{os.sep}subagents{os.sep}")[0]
            f.sid = os.path.basename(parent)[:80]
            try:
                with open(path[:-6] + ".meta.json", "rb") as mf:
                    at = json.loads(mf.read(65536)).get("agentType")
                f.atype = at[:60] if isinstance(at, str) else ""
            except OSError, ValueError, AttributeError:
                pass
        if kind == "codex":
            m = re.search(r"([0-9a-f]{8}-[0-9a-f-]{27})", os.path.basename(path))
            f.sid = m.group(1) if m else ""
        self.files[path] = f
        self.seed(f)

    def seed(self, f: F, now: float | None = None) -> None:
        """Read the tail to establish current state and context; follow from the end."""
        try:
            st = os.stat(f.path)
        except OSError:
            self.files.pop(f.path, None)
            return
        f.ino, f.mtime, f.size = st.st_ino, st.st_mtime, st.st_size
        f.off = max(0, st.st_size - SEED_TAIL)
        f.started = f.last_stop = f.quiet_done = False
        f.phase, f.open, f.terminal = "", set(), set()
        out: list = []
        done_at = self.done.get((f.sid, f.aid)) if f.kind == "sub" else None
        f.ended_ts = done_at or 0.0
        if f.kind == "codex" and f.off > 0:  # the header (cwd, id) is not in a bounded suffix
            try:
                first = _read(f.path, 0, 65536).split(b"\n", 1)[0]
                rec = json.loads(first)
                if isinstance(rec, dict) and rec.get("type") == "session_meta":
                    Mapper(f).feed(rec, out)
            except OSError, ValueError:
                pass
        self._consume(f, out, drop_first=f.off > 0)
        self._quiet(f, out, time.time() if now is None else now)
        if f.kind == "sub" and (f.last_stop or f.ended_ts):  # ended_ts is cleared by a resumed run
            out = []  # a finished subagent is not worth a lane
            f.started = False
        self.queue.extend(out)
        self.stats["events"] += len(out)

    def _quiet(self, f: F, out: list, now: float) -> None:
        """No growth for QUIET seconds while the last event left the agent in inference: a model
        call does not take that long, so the run is over (subagent) or the session is idle (main).
        A quiet tool or a quiet wait is believable and is left alone."""
        if f.phase != "inference" or f.quiet_done or not f.sid or now - f.mtime < QUIET:
            return
        f.quiet_done = True
        m = Mapper(f)
        if f.kind == "sub":
            if f.started:
                m._ev(out, "SubagentStop", f.mtime)
                f.started = False
                f.last_stop = True
            f.phase = "stop"
        else:
            m._ev(out, "Stop", f.mtime)
            m._ev(out, "Notification", f.mtime, ntype="idle_prompt")

    def _completions(self, sid: str, comps: list, out: list) -> None:
        """The parent's transcript says these agents finished: stop their lanes now."""
        for aid, ts in comps:
            ts = ts or time.time()
            self.done[(sid, aid)] = ts
            for f in self.files.values():
                if f.kind == "sub" and f.aid == aid and f.sid == sid:
                    f.ended_ts = ts
                    if f.started:
                        Mapper(f)._ev(out, "SubagentStop", ts)
                        f.started, f.last_stop = False, True

    def reseed_all(self) -> None:
        for f in list(self.files.values()):
            f.pend = {}
            if f.kind == "claude":
                f.sid = ""
            self.seed(f)

    def _consume(self, f: F, out: list, drop_first: bool = False) -> bool:
        """Read from f.off to the last complete line; map records into `out`. True when a full
        chunk was read, so more complete data may still be waiting."""
        try:
            data = _read(f.path, f.off, CHUNK)
        except OSError:
            return False
        self.stats["reads"] += 1
        more = len(data) >= CHUNK
        end = data.rfind(b"\n")
        if end < 0:
            if more:
                f.off += len(data)  # a single enormous line: skip it
            return more
        body = data[: end + 1]
        f.off += len(body)
        lines = body.split(b"\n")
        if drop_first:
            lines = lines[1:]
        m = Mapper(f)
        for line in lines:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                m.feed(rec, out)
        m.flush_usage(out)
        if m.completed:
            self._completions(f.sid, m.completed, out)
        return more

    def poll(self, now: float) -> None:
        for f in list(self.files.values()):
            if now < f.next_poll:
                continue
            self.stats["polls"] += 1
            try:
                st = os.stat(f.path)
            except OSError:
                self.files.pop(f.path, None)  # vanished
                continue
            f.next_poll = now + (POLL_ACTIVE if now - st.st_mtime < ACTIVE_FOR else POLL_IDLE)
            if now - st.st_mtime > self.since:
                self.files.pop(f.path, None)  # quiet for the whole window; a scan re-adds it
                continue
            if st.st_ino != f.ino or st.st_size < f.off:  # rotated or truncated
                f.ino = st.st_ino
                if f.kind == "claude":
                    f.sid = ""
                self.seed(f, now)
                continue
            out: list = []
            if st.st_size == f.size and st.st_mtime == f.mtime:
                self._quiet(f, out, now)
                self.queue.extend(out)
                self.stats["events"] += len(out)
                continue
            f.size, f.mtime = st.st_size, st.st_mtime
            f.quiet_done = False
            if self._consume(f, out):
                f.size = -1  # unread data is left: do not take the next poll for "unchanged"
                f.next_poll = 0.0
            self.queue.extend(out)
            self.stats["events"] += len(out)

    # ---- posting -------------------------------------------------------------------

    def _post(self, body: bytes):
        if self.tgt is None:
            return None
        scheme, host, port, path = self.tgt
        if scheme == "https":
            from http.client import HTTPSConnection

            c = HTTPSConnection(host, port, timeout=2)
        else:
            from http.client import HTTPConnection

            c = HTTPConnection(host, port, timeout=2)
        try:
            c.request("POST", path, body, {"Content-Type": "application/json"})
            r = c.getresponse()
            r.read()
            return r.status, r.getheader("X-Tix-Boot")
        finally:
            c.close()

    def _probe(self, now: float) -> bool:
        """Ask the daemon for its boot id with an empty batch; on a new one, drop the stale queue
        and reseed, so deltas are never applied to a restarted daemon before its state is back.
        False when the daemon cannot be reached."""
        self.probed = now
        try:
            res = self.post_fn(b"[]")
        except OSError:
            self.failed = True
            return False
        boot = res[1] if res else None
        if boot and ((self.boot and boot != self.boot) or self.failed):
            self.boot, self.failed = boot, False
            self.queue.clear()  # the reseed below re-derives current state from the files
            self.reseed_all()
        elif boot:
            self.boot = boot
        return True

    def flush(self) -> None:
        now = time.time()
        if now - self.probed >= (PROBE_BUSY if self.queue else PROBE_IDLE) and self.tgt is not None:  # noqa: SIM102
            if not self._probe(now):
                return
        if len(self.queue) > QUEUE_MAX:
            del self.queue[: len(self.queue) - QUEUE_MAX]
        while self.queue:
            batch, size = [], 2
            for e in self.queue:
                r = reduce(e)  # the whitelist, once more, on the way out
                if r is None:
                    batch.append(None)
                    continue
                n = len(json.dumps(r, separators=(",", ":"))) + 1
                if batch and (size + n > BATCH_BYTES or len(batch) >= 150):
                    break
                batch.append(r)
                size += n
            take = len(batch)
            body = json.dumps([x for x in batch if x], separators=(",", ":")).encode()
            try:
                res = self.post_fn(body) if len(body) > 2 else (204, self.boot)
            except OSError:
                self.failed = True
                return  # keep the queue; try again next tick
            status = res[0] if res else 204
            if status == 429 or status == 408 or status >= 500:
                return  # transient (proxy, overload): keep the batch and retry next tick
            del self.queue[:take]
            if status >= 300:  # permanent: wrong URL or a refused batch; say so, once in a while
                self.stats["rejected"] += take
                if time.time() - self.warned > 60:
                    self.warned = time.time()
                    print(
                        f"tix live tail: daemon answered {status}; dropped {take} events",
                        file=sys.stderr,
                    )
                continue
            self.stats["posted"] += take
            if res is None:
                continue
            boot = res[1]
            if boot and self.boot and boot != self.boot or self.failed:
                self.boot, self.failed = boot or self.boot, False
                self.queue.clear()
                self.reseed_all()  # the daemon restarted (or was away): send current state again
                continue
            self.boot = boot or self.boot

    # ---- loop ----------------------------------------------------------------------

    def tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        if now >= self.next_scan:
            self.scan(now)
        self.poll(now)
        self.flush()

    def sleep_for(self, now: float) -> float:
        due = [f.next_poll for f in self.files.values()] + [self.next_scan]
        return min(1.0, max(0.1, min(due) - now))


def run(
    url: str | None,
    roots,
    since: float,
    site_path: str | None = None,
    machine: str | None = None,
    include_foreign: bool = False,
) -> int:
    global SITE, HOST, INCLUDE_FOREIGN
    INCLUDE_FOREIGN = include_foreign
    site_path = site_path or os.environ.get("TIX_LIVE_SITE")
    if site_path:
        try:
            SITE = sitefile.load(site_path)
        except sitefile.SiteError as e:
            print(f"tix live tail: {e}", file=sys.stderr)
            return 2
    HOST = machine or hook.host_name()
    url = url or os.environ.get("TIX_LIVE_URL", "http://127.0.0.1:8766/hook")
    if hook.target(url) is None:
        print("tix live tail: --url must be http or https", file=sys.stderr)
        return 2
    t = Tailer(url, roots or default_roots(), since)
    print(
        f"tix live tail: following transcripts modified in the last {since:g} min -> {url}",
        flush=True,
    )
    try:
        while True:
            t.tick()
            time.sleep(t.sleep_for(time.time()))
    except KeyboardInterrupt:
        return 0
