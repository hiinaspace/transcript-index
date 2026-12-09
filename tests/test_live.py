"""tix live: reducer, state machine, forwarder, daemon. Synthetic ids only."""

import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from tix.live import hook, replay
from tix.live.state import Config, Machine, reduce


def red(payload, ts=None) -> dict:
    """reduce() for payloads that must reduce to an event (never None)."""
    out = reduce(payload, ts)
    assert out is not None
    return out


def need(out: dict | None) -> dict:
    assert out is not None
    return out


ROOT = Path(__file__).resolve().parent
HOOK = ROOT.parent / "tix" / "live" / "hook.py"
SID = "sess-test-0001"
T0 = 1_000_000.0


def mk(**kw):
    return Machine(Config(long_tool=60, very_long_tool=600, idle_after=90, **kw))


def ev(m, t, name, **k):
    return m.apply({"ev": name, "sid": SID, "ts": T0 + t, **k}, now=T0 + t)


def ag(m, aid="main"):
    return m.sessions[SID].agents[aid]


def shown(m, t, aid="main"):
    return m.shown(ag(m, aid), T0 + t)


# ---------------------------------------------------------------- state machine


def test_main_cycle_inference_tool_inference_wait():
    m = mk()
    ev(m, 0, "SessionStart", cwd="/work/demo-proj")
    assert shown(m, 0) == "idle"
    ev(m, 1, "UserPromptSubmit")
    assert shown(m, 1) == "inference"
    ev(m, 3, "PreToolUse", tool="Read", tuid="t1")
    assert shown(m, 3) == "tool"
    ev(m, 4, "PostToolUse", tool="Read", tuid="t1")
    assert shown(m, 4) == "inference"
    ev(m, 6, "Stop")
    assert shown(m, 6) == "waiting_on_s" and ag(m).wait_kind == "stop"
    ev(m, 7, "UserPromptSubmit")
    assert shown(m, 7) == "inference"
    assert m.sessions[SID].cwd == "/work/demo-proj"
    states = [h[0] for h in ag(m).hist]
    assert states == ["idle", "inference", "tool", "inference", "wait"]


def test_long_and_very_long_tool_are_derived():
    m = mk()
    ev(m, 0, "PreToolUse", tool="Bash", tuid="t1", cmd="sleep 99")
    assert shown(m, 59) == "tool"
    assert shown(m, 60) == "long_tool"
    assert shown(m, 599) == "long_tool"
    assert shown(m, 601) == "very_long_tool"
    assert ag(m).state == "tool"  # derived only, stored state unchanged
    ev(m, 700, "PostToolUseFailure", tool="Bash", tuid="t1", dur=700000)
    assert shown(m, 700) == "inference"


def test_parallel_tools_stay_tool_until_last_closes():
    m = mk()
    ev(m, 0, "PreToolUse", tool="Grep", tuid="a")
    ev(m, 1, "PreToolUse", tool="Read", tuid="b")
    v = m.agent_view(m.sessions[SID], ag(m), T0 + 2, 100)
    assert v["tool"]["n"] == 2 and v["tool"]["name"] == "Grep"  # oldest is the one shown
    ev(m, 2, "PostToolUse", tool="Grep", tuid="a")
    assert shown(m, 2) == "tool"
    assert m.agent_view(m.sessions[SID], ag(m), T0 + 2, 100)["tool"]["name"] == "Read"
    ev(m, 3, "PostToolUse", tool="Read", tuid="b")
    assert shown(m, 3) == "inference"


def test_long_tool_clock_follows_oldest_open_call():
    m = mk()
    ev(m, 0, "PreToolUse", tool="Bash", tuid="a")
    ev(m, 50, "PreToolUse", tool="Read", tuid="b")
    ev(m, 55, "PostToolUse", tool="Read", tuid="b")
    assert shown(m, 61) == "long_tool"


def test_waiting_kinds():
    m = mk()
    ev(m, 0, "PreToolUse", tool="Edit", tuid="t1")
    ev(m, 1, "PermissionRequest", tool="Edit")
    assert shown(m, 1) == "waiting_on_s" and ag(m).wait_kind == "permission"
    assert len(ag(m).tools) == 1  # the call is still open behind the prompt
    ev(m, 9, "PostToolUse", tool="Edit", tuid="t1")
    assert shown(m, 9) == "inference"
    ev(m, 10, "Notification", ntype="elicitation_dialog")
    assert ag(m).wait_kind == "notification"
    ev(m, 11, "Notification", ntype="permission_prompt")
    assert ag(m).wait_kind == "permission"
    ev(m, 12, "Stop")
    assert ag(m).wait_kind == "stop"
    ev(m, 13, "Notification", ntype="idle_prompt")
    assert ag(m).state == "idle" and shown(m, 13) == "idle"
    ev(m, 14, "UserPromptSubmit")
    ev(m, 15, "PermissionRequest", tool="Bash")
    ev(m, 16, "PermissionDenied", tool="Bash", tuid="never-opened")
    assert shown(m, 16) == "inference"


def test_unrelated_notifications_do_not_change_state():
    m = mk()
    ev(m, 0, "UserPromptSubmit")
    assert ev(m, 1, "Notification", ntype="auth_success") is None
    assert shown(m, 1) == "inference"


def test_stop_wait_becomes_idle_after_idle_after():
    m = mk()
    ev(m, 0, "Stop")
    assert shown(m, 89) == "waiting_on_s"
    assert shown(m, 91) == "idle"
    ivs = m.intervals(ag(m), T0 + 200, 1800)
    assert [i[0] for i in ivs] == ["wait", "idle"]
    assert ivs[0][2] == ivs[1][1] == T0 + 90


def test_subagents_are_children_with_own_state():
    m = mk()
    ev(m, 0, "UserPromptSubmit")
    ev(m, 1, "PreToolUse", tool="Agent", tuid="p1")
    ev(m, 2, "SubagentStart", aid="ag-1", atype="Explore")
    ev(m, 2.1, "SubagentStart", aid="ag-2", atype="general-purpose")
    assert shown(m, 3, "ag-1") == "inference" and shown(m, 3, "ag-2") == "inference"
    ev(m, 4, "PreToolUse", aid="ag-1", tool="Grep", tuid="s1")
    ev(m, 4, "PreToolUse", aid="ag-2", tool="Bash", tuid="s2", cmd="sleep 5")
    assert shown(m, 5) == "tool" and ag(m).tools.keys() == {"p1"}  # main still in Agent
    assert shown(m, 5, "ag-1") == "tool" and shown(m, 5, "ag-2") == "tool"
    ev(m, 6, "PostToolUse", aid="ag-1", tool="Grep", tuid="s1")
    assert shown(m, 6, "ag-1") == "inference" and shown(m, 6, "ag-2") == "tool"
    ev(m, 7, "PermissionRequest", aid="ag-2", tool="Bash")
    assert shown(m, 7, "ag-2") == "waiting_on_s" and shown(m, 7) == "tool"
    ev(m, 8, "SubagentStop", aid="ag-1", atype="Explore")
    assert shown(m, 8, "ag-1") == "ended"
    view = m.session_view(SID, T0 + 8)
    assert [a["aid"] for a in view["agents"]] == ["main", "ag-1", "ag-2"]
    assert view["agents"][1]["type"] == "Explore" and not view["agents"][1]["main"]
    ev(m, 9, "PostToolUse", aid="ag-1", tool="Grep", tuid="late")  # late event for a finished agent
    assert shown(m, 9, "ag-1") == "ended"
    assert m.expire(T0 + 8 + 31) == [SID]  # lingering finished agent removed
    assert "ag-1" not in m.sessions[SID].agents and "ag-2" in m.sessions[SID].agents


def test_subagent_stop_clears_its_open_tools_and_resume_works():
    m = mk()
    ev(m, 0, "SubagentStart", aid="ag-1", atype="Plan")
    ev(m, 1, "PreToolUse", aid="ag-1", tool="Bash", tuid="x")
    ev(m, 2, "SubagentStop", aid="ag-1")
    assert not ag(m, "ag-1").tools
    ev(m, 3, "SubagentStart", aid="ag-1", atype="Plan")
    assert shown(m, 3, "ag-1") == "inference"


def test_duplicate_events_are_harmless():
    m = mk()
    ev(m, 0, "PreToolUse", tool="Bash", tuid="t1")
    ev(m, 5, "PreToolUse", tool="Bash", tuid="t1")  # duplicate Pre keeps the original start
    assert ag(m).tools["t1"].started == T0
    ev(m, 6, "PostToolUse", tool="Bash", tuid="t1")
    ev(m, 6, "PostToolUse", tool="Bash", tuid="t1")  # duplicate Post
    assert shown(m, 6) == "inference"
    n = len(ag(m).hist)
    ev(m, 7, "Stop")
    ev(m, 8, "Stop")
    assert len(ag(m).hist) == n + 1 and ag(m).since == T0 + 7


def test_post_before_pre_does_not_reopen_the_tool():
    m = mk()
    ev(m, 0, "UserPromptSubmit")
    ev(m, 1, "PostToolUse", tool="Read", tuid="t9")  # no matching pre at all
    assert shown(m, 1) == "inference" and not ag(m).tools
    ev(m, 1.5, "PreToolUse", tool="Read", tuid="t9")  # the Pre arrives late
    assert not ag(m).tools and shown(m, 2) == "inference"


def test_post_with_no_matching_pre_on_unknown_session_creates_it_quietly():
    m = mk()
    assert ev(m, 0, "PostToolUse", tool="Read", tuid="zz") == SID
    assert shown(m, 0) == "inference"


def test_post_without_id_closes_oldest_same_name():
    m = mk()
    ev(m, 0, "PreToolUse", tool="Bash", tuid="a")
    ev(m, 1, "PreToolUse", tool="Bash", tuid="b")
    ev(m, 2, "PostToolUse", tool="Bash")
    assert list(ag(m).tools) == ["b"]


def test_post_tool_batch_returns_to_inference_only_when_no_tools_open():
    m = mk()
    ev(m, 0, "PreToolUse", tool="Read", tuid="a")
    ev(m, 1, "PostToolBatch")
    assert shown(m, 1) == "tool"
    ev(m, 2, "PostToolUse", tool="Read", tuid="a")
    ev(m, 3, "PostToolBatch")
    assert shown(m, 3) == "inference"


def test_stop_clears_orphan_tools_and_user_prompt_resets():
    m = mk()
    ev(m, 0, "PreToolUse", tool="Bash", tuid="a")
    ev(m, 5, "Stop")
    assert not ag(m).tools and shown(m, 5) == "waiting_on_s"
    ev(m, 6, "PreToolUse", tool="Bash", tuid="b")
    ev(m, 7, "UserPromptSubmit")
    assert not ag(m).tools and shown(m, 7) == "inference"


def test_unknown_event_is_ignored_but_session_seen():
    m = mk()
    ev(m, 0, "UserPromptSubmit")
    assert ev(m, 1, "SomethingNew") is None
    assert shown(m, 1) == "inference"


def test_session_expiry_after_silence_and_session_end():
    m = mk(expire_after=1800)
    ev(m, 0, "UserPromptSubmit")
    assert m.expire(T0 + 1799) == []
    assert m.expire(T0 + 1801) == [SID] and SID not in m.sessions
    ev(m, 2000, "UserPromptSubmit")
    assert ev(m, 2001, "SessionEnd") == SID and SID not in m.sessions
    assert m.apply({"ev": "SessionEnd", "sid": "never-seen"}, now=T0) is None


def test_history_is_trimmed_to_two_hours_and_window_clips():
    m = mk()
    t = 0.0
    for i in range(400):  # 400 inference/tool cycles of 30 s: 3.3 h
        ev(m, t, "PreToolUse", tool="Read", tuid=f"t{i}")
        ev(m, t + 15, "PostToolUse", tool="Read", tuid=f"t{i}")
        t += 30
    a = ag(m)
    assert a.hist[0][2] >= T0 + t - 7200 - 30
    ivs = m.intervals(a, T0 + t, 1800)
    assert ivs[0][1] >= T0 + t - 1800 - 1e-6 and all(x[2] <= T0 + t for x in ivs)


def test_intervals_open_interval_grows_to_now():
    m = mk()
    ev(m, 0, "PreToolUse", tool="Bash", tuid="a")
    ivs = m.intervals(ag(m), T0 + 25, 1800)
    assert ivs == [["tool", T0, T0 + 25]]


def test_out_of_order_timestamp_never_makes_negative_intervals():
    m = mk()
    ev(m, 10, "UserPromptSubmit")
    m.apply(
        {"ev": "PreToolUse", "sid": SID, "tuid": "x", "tool": "Read", "ts": T0 + 5}, now=T0 + 11
    )
    for h in ag(m).hist:
        assert h[2] >= h[1]


# ---------------------------------------------------------------- reducer / privacy

FORBIDDEN = (
    "prompt",
    "tool_input",
    "tool_response",
    "tool_calls",
    "last_assistant_message",
    "message",
    "transcript_path",
    "error",
    "SECRET",
    "scratchpad",
)


def fat_payload():
    return {
        "hook_event_name": "PostToolUse",
        "session_id": SID,
        "cwd": "/work/demo-proj",
        "transcript_path": "/home/x/.claude/projects/SECRET/t.jsonl",
        "scratchpad_dir": "/tmp/SECRET",
        "prompt": "SECRET prompt text",
        "message": "SECRET message",
        "tool_name": "Bash",
        "tool_use_id": "t1",
        "tool_input": {
            "command": "TOKEN=SECRET curl --header SECRET https://example.invalid",
            "description": "SECRET",
        },
        "tool_response": "SECRET output",
        "tool_calls": [{"tool_response": "SECRET"}],
        "last_assistant_message": "SECRET",
        "error": "SECRET failure text",
        "background_tasks": [{"command": "SECRET"}],
        "duration_ms": 12,
        "agent_id": "ag-1",
    }


def test_reduced_event_has_no_prompt_or_output_fields():
    for fn in (lambda p: red(p, 5.0), lambda p: need(hook.reduce(p, 5.0))):
        out = fn(fat_payload())
        blob = json.dumps(out)
        for bad in FORBIDDEN:
            assert bad not in blob, bad
        assert set(out) <= {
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
        }
        assert out["cmd"] == "curl"  # label only: program word, no arguments
        assert out["bg"] == 1 and out["dur"] == 12


def test_forwarder_and_daemon_reducers_agree():
    for p in (
        fat_payload(),
        {"hook_event_name": "Stop", "session_id": "s", "background_tasks": []},
        {"hook_event_name": "Notification", "session_id": "s", "notification_type": "idle_prompt"},
        {
            "hook_event_name": "PostToolUseFailure",
            "session_id": "s",
            "is_interrupt": True,
            "duration_ms": 3.0,
        },
    ):
        assert hook.reduce(p, 1.0) == reduce(p, 1.0)


def test_reduce_rejects_junk():
    assert reduce("x") is None and reduce({}) is None  # ty: ignore[invalid-argument-type]  # junk input
    assert reduce({"hook_event_name": "Stop"}) is None
    assert hook.reduce([1], 0) is None


# ---------------------------------------------------------------- forwarder process


def run_hook(stdin: bytes, url: str):
    t = time.monotonic()
    p = subprocess.run(
        [sys.executable, str(HOOK)],
        input=stdin,
        capture_output=True,
        env={"TIX_LIVE_URL": url, "PATH": "/usr/bin:/bin"},
        timeout=10,
    )
    return p, time.monotonic() - t


def free_port():
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_forwarder_exits_zero_fast_and_silent_with_daemon_down():
    url = f"http://127.0.0.1:{free_port()}/hook"
    for stdin in (json.dumps(fat_payload()).encode(), b"not json", b"", b"\xff\xfe", b"[]"):
        p, dt = run_hook(stdin, url)
        assert p.returncode == 0 and p.stdout == b"" and p.stderr == b""
        assert dt < 1.0


def test_forwarder_does_not_hang_on_a_daemon_that_never_answers():
    import socket

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)  # accepts at the kernel level, never reads or replies
    url = f"http://127.0.0.1:{srv.getsockname()[1]}/hook"
    p, dt = run_hook(json.dumps(fat_payload()).encode(), url)
    srv.close()
    assert p.returncode == 0 and p.stdout == b"" and dt < 1.0


def test_forwarder_sends_only_reduced_fields():
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(204)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.handle_request)
    th.start()
    p, _ = run_hook(json.dumps(fat_payload()).encode(), f"http://127.0.0.1:{srv.server_port}/hook")
    th.join(5)
    srv.server_close()
    assert p.returncode == 0 and len(got) == 1
    for bad in FORBIDDEN:
        assert bad.encode() not in got[0]
    assert json.loads(got[0])["tuid"] == "t1"


# ---------------------------------------------------------------- daemon + replay


def test_daemon_end_to_end_with_sample_replay(tmp_path):
    import urllib.error
    import urllib.request

    from tix.live import daemon

    port = free_port()
    rec = tmp_path / "rec.jsonl"
    hub = daemon.Hub(Config(long_tool=8, very_long_tool=25, idle_after=20), str(rec))
    from http.server import ThreadingHTTPServer

    srv = ThreadingHTTPServer(("127.0.0.1", port), daemon.make_handler(hub))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=hub.pump, daemon=True).start()
    try:
        # SSE client sees a snapshot, then a session update
        import http.client

        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/events")
        r = c.getresponse()
        assert r.status == 200 and r.getheader("Content-Type") == "text/event-stream"
        head = b"".join(r.fp.readline() for _ in range(3))
        assert b"event: snap" in head
        evs = replay.load(str(ROOT / "live_sample.jsonl"))
        assert len(evs) > 30
        for e in evs[:6]:
            replay.post(f"http://127.0.0.1:{port}/hook", e)
        got = b""
        t = time.time()
        while b"event: session" not in got and time.time() - t < 5:
            got += r.fp.readline()
        assert b"event: session" in got
        # form guard: a text/plain POST (browser simple request) is refused
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/hook", b"{}", {"Content-Type": "text/plain"}
        )
        try:
            urllib.request.urlopen(req)
            assert False  # noqa: B011
        except urllib.error.HTTPError as ex:
            assert ex.code == 415
        snap = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/state").read())
        assert snap["sessions"] and snap["sessions"][0]["agents"]
        assert "cwd" not in json.dumps(snap)
        assert (
            "<title>tix live</title>"
            in urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
        )
    finally:
        hub.stop.set()
        srv.shutdown()
    lines = [json.loads(x) for x in rec.read_text().splitlines()]
    assert lines and all(
        set(x)
        <= {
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
        }
        for x in lines
    )


def test_sample_walks_every_state():
    """Drive the machine straight from the synthetic file with virtual time."""
    evs = replay.load(str(ROOT / "live_sample.jsonl"))
    m = Machine(Config(long_tool=8, very_long_tool=25, idle_after=20))
    seen, subs, parallel = set(), set(), False
    base = 2_000_000.0
    for i, e in enumerate(evs):
        m.apply({**e, "ts": base + e["t"]}, now=base + e["t"])
        nxt = evs[i + 1]["t"] if i + 1 < len(evs) else e["t"] + 1
        for tt in (e["t"], (e["t"] + nxt) / 2, nxt - 1e-3):
            now = base + tt
            for s in m.sessions.values():
                for a in s.agents.values():
                    seen.add(m.shown(a, now))
                    if a.aid != "main":
                        subs.add(a.aid)
                    parallel |= len(a.tools) > 1
    assert {
        "inference",
        "tool",
        "long_tool",
        "very_long_tool",
        "waiting_on_s",
        "idle",
        "ended",
    } <= seen
    assert len(subs) == 2 and parallel


# ================================================================ review round 2

import math  # noqa: E402
import shlex  # noqa: E402
import socket  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

from tix.live import cli as live_cli  # noqa: E402
from tix.live import daemon, state  # noqa: E402


def start_daemon(cfg=None, record=None, bind="127.0.0.1", allow_hosts=()):
    hub = daemon.Hub(cfg or Config(), record, bind_host=bind, allow_hosts=tuple(allow_hosts))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), daemon.make_handler(hub))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=hub.pump, daemon=True).start()
    return hub, srv


def stop_daemon(hub, srv):
    hub.stop.set()
    srv.shutdown()
    srv.server_close()


def raw_http(port, method, path, headers, body=b""):
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    h = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    s.sendall(f"{method} {path} HTTP/1.0\r\n{h}\r\n".encode() + body)
    out = b""
    try:
        while chunk := s.recv(4096):
            out += chunk
    except OSError:
        pass
    s.close()
    return out


# ---- P1: command label (shlex, allowlist) -------------------------------------------

LABELS = [
    ("sleep 3", "sleep"),
    ("git push origin main", "git push"),
    ("uv run pytest -q", "uv run"),
    ("/usr/bin/git status", "git status"),
    ("npm test", "npm test"),
    ("ls -la /home/x", "ls"),
    ('FOO="a b SECRETVAL" make all', "make"),
    ("A=1 B='x y SECRETVAL' git commit -m SECRETVAL", "git commit"),
    ("env A=b cmd --flag", "cmd"),
    ('env -u HOME A="p SECRETVAL" /opt/bin/tool arg', "tool"),
    ("env -i -C /tmp A=b cargo build", "cargo build"),
    ("git --no-pager log", "git"),  # next word is a flag: no subcommand
    ("docker run --rm img", "docker run"),
    ('echo "unterminated', "?"),
    ("--token=SECRETVAL cmd", "?"),
    ("$(cat SECRETVAL) x", "?"),
    ("curl --data 'k SECRETVAL' https://example.invalid", "curl"),
    ("</tmp/private-filename tool", "?"),
    ("< /tmp/input tool", "?"),
    ("2>/tmp/errfile-SECRETVAL tool", "?"),
    (">out-SECRETVAL tool", "?"),
    ("", ""),
]


def test_command_label_policy():
    for command, want in LABELS:
        assert hook.cmd_label(command) == want, command
        assert state.cmd_label(command) == want, command
        assert "SECRETVAL" not in hook.cmd_label(command)


def test_label_is_idempotent_for_replayed_labels():
    for command, _ in LABELS:
        lab = state.cmd_label(command)
        assert state.cmd_label(lab) == lab


def test_assignment_secrets_never_reach_event_or_record_file(tmp_path):
    rec = tmp_path / "rec.jsonl"
    hub = daemon.Hub(Config(), str(rec))
    for command in (
        'API_KEY="sk SECRETVAL" make',
        "env TOKEN=SECRETVAL tool",
        "S=SECRETVAL git push",
    ):
        p = {
            "hook_event_name": "PreToolUse",
            "session_id": SID,
            "tool_name": "Bash",
            "tool_use_id": "t" + command[:3],
            "tool_input": {"command": command},
            "cmd": command,
        }
        assert "SECRETVAL" not in json.dumps(hook.reduce(p, 1.0))
        assert "SECRETVAL" not in json.dumps(reduce(p, 1.0))
        assert hub.ingest(p)
    assert hub.rec is not None
    hub.rec.close()
    assert "SECRETVAL" not in rec.read_text()
    assert "SECRETVAL" not in json.dumps(hub.snapshot())


# ---- P1: TIX_LIVE_URL scheme --------------------------------------------------------


def test_forwarder_connection_selection_by_scheme():
    assert hook.target("http://127.0.0.1:9/hook") == ("http", "127.0.0.1", 9, "/hook")
    assert hook.target("http://example.invalid/x") == ("http", "example.invalid", 80, "/x")
    assert hook.target("https://example.invalid/x") == ("https", "example.invalid", 443, "/x")
    for bad in (
        "ftp://h/x",
        "file:///etc/passwd",
        "gopher://h",
        "//h/x",
        "",
        "http:///x",
        "javascript:1",
    ):
        assert hook.target(bad) is None


def test_forwarder_https_url_never_sends_plaintext():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    srv.settimeout(3)
    port = srv.getsockname()[1]
    p, _ = run_hook(json.dumps(fat_payload()).encode(), f"https://127.0.0.1:{port}/hook")
    data = b""
    try:
        c, _ = srv.accept()
        c.settimeout(1)
        try:  # noqa: SIM105
            data = c.recv(4096)
        except OSError:
            pass
        c.close()
    except OSError:
        pass
    srv.close()
    assert p.returncode == 0
    assert data[:1] == b"\x16"  # a TLS ClientHello, not "POST ..."
    assert b"POST" not in data and SID.encode() not in data


def test_forwarder_unsupported_scheme_sends_nothing():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    srv.settimeout(1)
    port = srv.getsockname()[1]
    for url in (f"ftp://127.0.0.1:{port}/hook", f"file://127.0.0.1:{port}/hook"):
        p, _ = run_hook(json.dumps(fat_payload()).encode(), url)
        assert p.returncode == 0 and p.stdout == b""
    try:
        srv.accept()
        got = True
    except OSError:
        got = False
    srv.close()
    assert not got


# ---- P2: media type, body length, host policy ---------------------------------------


def test_media_type_is_parsed_not_substring_matched():
    hub, srv = start_daemon()
    port = srv.server_port
    body = json.dumps({"hook_event_name": "Stop", "session_id": SID}).encode()
    try:
        for ct, want in (
            ("text/plain; x=application/json", b" 415 "),
            ("text/plain;application/json", b" 415 "),
            ("application/jsonx", b" 415 "),
            ("application/json", b" 204 "),
            ("Application/JSON; charset=utf-8", b" 204 "),
        ):
            out = raw_http(
                port,
                "POST",
                "/hook",
                {"Host": f"127.0.0.1:{port}", "Content-Type": ct, "Content-Length": len(body)},
                body,
            )
            assert want in out.split(b"\r\n")[0] + b" ", (ct, out[:40])
    finally:
        stop_daemon(hub, srv)


def test_negative_or_bad_content_length_rejected_without_reading():
    hub, srv = start_daemon()
    port = srv.server_port
    try:
        for cl in ("-1", "-100000", "abc", "1e3"):
            out = raw_http(
                port,
                "POST",
                "/hook",
                {
                    "Host": f"127.0.0.1:{port}",
                    "Content-Type": "application/json",
                    "Content-Length": cl,
                },
                b'{"a":1}',
            )
            assert b" 400 " in out.split(b"\r\n")[0] + b" ", (cl, out[:40])
        out = raw_http(
            port,
            "POST",
            "/hook",
            {
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/json",
                "Content-Length": "99999",
            },
            b"{}",
        )
        assert b" 413 " in out.split(b"\r\n")[0] + b" "
    finally:
        stop_daemon(hub, srv)


def test_host_policy_loopback_lan_literal_and_allow_host():
    ok = daemon.host_allowed
    assert ok("127.0.0.1:8766", "127.0.0.1", ()) and ok("localhost", "127.0.0.1", ())
    assert ok("[::1]:8766", "127.0.0.1", ())
    assert not ok("198.51.100.7:8766", "127.0.0.1", ())
    assert not ok("evil.example:8766", "127.0.0.1", ())
    assert ok("198.51.100.7:8766", "198.51.100.7", ())
    assert not ok("evil.example", "198.51.100.7", ())  # rebinding check stays
    assert ok("viewer.example:8766", "198.51.100.7", ("viewer.example",))
    assert ok("VIEWER.example", "198.51.100.7", ("viewer.example",))
    # wildcard bind: any IP literal (rebinding needs a hostname), names only if allowed
    assert ok("10.0.0.7:1", "0.0.0.0", ()) and not ok("evil.example", "0.0.0.0", ())
    assert ok("viewer.example", "0.0.0.0", ("viewer.example",))
    assert not ok("", "127.0.0.1", ())


def test_daemon_serves_lan_literal_host_and_refuses_unknown_host():
    hub, srv = start_daemon(bind="198.51.100.7", allow_hosts=("viewer.example",))
    port = srv.server_port
    try:
        for host, want in (
            ("198.51.100.7:8766", b" 200 "),
            ("viewer.example", b" 200 "),
            ("evil.example", b" 403 "),
        ):
            out = raw_http(port, "GET", "/healthz", {"Host": host})
            assert want in out.split(b"\r\n")[0] + b" ", (host, out[:40])
        out = raw_http(
            port,
            "POST",
            "/hook",
            {"Host": "evil.example", "Content-Type": "application/json", "Content-Length": "2"},
            b"{}",
        )
        assert b" 404 " in out.split(b"\r\n")[0] + b" " or b" 403 " in out.split(b"\r\n")[0] + b" "
    finally:
        stop_daemon(hub, srv)


# ---- P2: state machine --------------------------------------------------------------


def test_second_parallel_tool_is_a_visible_change():
    m = mk()
    assert ev(m, 0, "PreToolUse", tool="Grep", tuid="a") == SID
    assert ev(m, 1, "PreToolUse", tool="Read", tuid="b") == SID  # count went 1 -> 2
    assert ev(m, 1.5, "PreToolUse", tool="Read", tuid="b") is None  # true duplicate: nothing new


def test_permission_wait_resolves_when_its_own_tool_finishes():
    m = mk()
    ev(m, 0, "PreToolUse", tool="Edit", tuid="e")
    ev(m, 0, "PreToolUse", tool="Bash", tuid="b")
    ev(m, 1, "PermissionRequest", tool="Edit")
    assert shown(m, 1) == "waiting_on_s"
    ev(m, 5, "PostToolUse", tool="Bash", tuid="b")  # unrelated sibling finishing: still asking
    assert shown(m, 5) == "waiting_on_s"
    ev(m, 6, "PostToolUse", tool="Edit", tuid="e")
    assert shown(m, 6) == "inference"


def test_permission_for_first_tool_finishing_first_restores_tool():
    m = mk()
    ev(m, 0, "PreToolUse", tool="Edit", tuid="e")
    ev(m, 0, "PreToolUse", tool="Bash", tuid="b")
    ev(m, 1, "PermissionRequest", tool="Edit")
    ev(m, 5, "PostToolUse", tool="Edit", tuid="e")  # approved and finished; Bash still runs
    assert shown(m, 5) == "tool" and ag(m).tools.keys() == {"b"}


def test_ambiguous_permission_keeps_waiting_until_all_candidates_finish():
    m = mk()
    ev(m, 0, "PreToolUse", tool="Edit", tuid="e1")
    ev(m, 0, "PreToolUse", tool="Edit", tuid="e2")
    ev(m, 1, "PermissionRequest", tool="Edit")
    ev(m, 4, "PostToolUse", tool="Edit", tuid="e1")
    assert shown(m, 4) == "waiting_on_s"  # the genuine sibling prompt may be e2's
    ev(m, 5, "PostToolUse", tool="Edit", tuid="e2")
    assert shown(m, 5) == "inference"


def test_new_pre_does_not_dismiss_a_pending_permission():
    m = mk()
    ev(m, 0, "PreToolUse", tool="Edit", tuid="e")
    ev(m, 1, "PermissionRequest", tool="Edit")
    ev(m, 2, "PreToolUse", tool="Read", tuid="r")  # staggered sibling of a parallel batch
    assert shown(m, 2) == "waiting_on_s"
    ev(m, 3, "PostToolUse", tool="Read", tuid="r")
    assert shown(m, 3) == "waiting_on_s"
    ev(m, 4, "PostToolUse", tool="Edit", tuid="e")
    assert shown(m, 4) == "inference"


def test_elicitation_wait_clears_when_the_tool_completes():
    m = mk()
    ev(m, 0, "PreToolUse", tool="mcp__demo__ask", tuid="q")
    ev(m, 1, "Notification", ntype="elicitation_dialog")
    assert ag(m).wait_kind == "notification" and shown(m, 1) == "waiting_on_s"
    ev(m, 6, "PostToolUse", tool="mcp__demo__ask", tuid="q")
    assert shown(m, 6) == "inference"


def test_permission_request_without_any_open_tool_clears_on_next_activity():
    m = mk()
    ev(m, 0, "UserPromptSubmit")
    ev(m, 1, "PermissionRequest", tool="Bash")
    assert shown(m, 1) == "waiting_on_s"
    ev(m, 2, "PreToolUse", tool="Bash", tuid="x")
    assert shown(m, 2) == "tool"  # nothing open was bound, so activity means it was answered


def test_matched_completion_remembers_the_tool_id():
    m = mk()
    ev(m, 0, "PreToolUse", tool="Bash", tuid="t1")
    ev(m, 5, "PostToolUse", tool="Bash", tuid="t1")
    assert shown(m, 5) == "inference"
    assert ev(m, 700, "PreToolUse", tool="Bash", tuid="t1") is None  # delayed duplicate Pre
    assert not ag(m).tools and shown(m, 800) == "inference"


def test_nonfinite_timestamps_are_replaced_by_receipt_time():
    m = mk()
    for bad in (float("nan"), float("inf"), float("-inf")):
        sid = f"s-{bad}"
        m.apply({"ev": "UserPromptSubmit", "sid": sid, "ts": bad}, now=T0)
        s = m.sessions[sid]
        assert math.isfinite(s.created) and s.created == T0
        json.dumps(m.session_view(sid, T0 + 1), allow_nan=False)
        assert m.expire(T0 + 10) == []
    assert "ts" not in red({"hook_event_name": "Stop", "session_id": "s", "ts": float("nan")})
    assert "dur" not in red(
        {"hook_event_name": "PostToolUse", "session_id": "s", "duration_ms": float("inf")}
    )
    assert "dur" not in hook.reduce(
        {"hook_event_name": "PostToolUse", "session_id": "s", "duration_ms": float("nan")}, 1.0
    )


def test_long_call_spans_come_from_individual_calls():
    m = mk()  # long_tool = 60
    # five overlapping 20 s calls make a 100 s continuous tool state but no long call
    for i in range(5):
        ev(m, i * 20, "PreToolUse", tool="Read", tuid=f"s{i}")
        ev(m, i * 20 + 40, "PostToolUse", tool="Read", tuid=f"s{i}")
    ev(m, 140, "PostToolBatch")
    v = m.agent_view(m.sessions[SID], ag(m), T0 + 150, 1800)
    assert v["long"] == []
    # one real 100 s call: hatch starts at +60 s of that call, even when clipped by the window
    ev(m, 200, "PreToolUse", tool="Bash", tuid="big")
    ev(m, 300, "PostToolUse", tool="Bash", tuid="big")
    v = m.agent_view(m.sessions[SID], ag(m), T0 + 310, 1800)
    assert v["long"] == [[T0 + 260, T0 + 300]]
    v = m.agent_view(m.sessions[SID], ag(m), T0 + 310, 30)  # window starts at +280: clipped
    assert v["long"] == [[T0 + 280, T0 + 300]]
    # open call: its start is reported so the page can extend the hatch to now
    ev(m, 400, "PreToolUse", tool="Bash", tuid="open")
    v = m.agent_view(m.sessions[SID], ag(m), T0 + 500, 1800)
    assert v["opened"] == [T0 + 400] and v["long"][-1] == [T0 + 260, T0 + 300]


def test_orphaned_long_call_closed_by_stop_still_counts_as_long():
    m = mk()
    ev(m, 0, "PreToolUse", tool="Bash", tuid="x")
    ev(m, 100, "Stop")
    v = m.agent_view(m.sessions[SID], ag(m), T0 + 110, 1800)
    assert v["long"] == [[T0 + 60, T0 + 100]] and v["opened"] == []


# ---- P2: daemon ---------------------------------------------------------------------


def test_record_carries_the_effective_timestamp_and_replays_in_order(tmp_path):
    rec = tmp_path / "rec.jsonl"
    hub = daemon.Hub(Config(), str(rec))
    assert hub.ingest({"hook_event_name": "UserPromptSubmit", "session_id": SID})  # no ts
    assert hub.ingest({"hook_event_name": "Stop", "session_id": SID, "ts": time.time() + 3})
    assert hub.ingest({"hook_event_name": "Stop", "session_id": SID, "ts": float("nan")})
    assert hub.rec is not None
    hub.rec.close()
    lines = [json.loads(x) for x in rec.read_text().splitlines()]
    assert all(math.isfinite(x["ts"]) for x in lines)
    evs = replay.load(str(rec))
    assert max(e["t"] for e in evs) < 60


def test_pump_flushes_final_membership_only():
    hub = daemon.Hub(Config())
    got = []
    hub._publish = lambda kind, data: got.append((kind, data.get("sid") or data["session"]["sid"]))  # ty: ignore[invalid-assignment]  # test double replaces the method
    hub.ingest({"hook_event_name": "UserPromptSubmit", "session_id": SID})
    hub.ingest({"hook_event_name": "SessionEnd", "session_id": SID})
    hub.ingest({"hook_event_name": "UserPromptSubmit", "session_id": SID})  # recreated, same batch
    hub.flush(time.time())
    assert got == [("session", SID)]  # no trailing "gone" for a live session
    got.clear()
    hub.ingest({"hook_event_name": "SessionEnd", "session_id": SID})
    hub.ingest({"hook_event_name": "UserPromptSubmit", "session_id": "other"})
    hub.ingest({"hook_event_name": "SessionEnd", "session_id": "other"})
    hub.flush(time.time())
    assert sorted(got) == [("gone", "other"), ("gone", SID)]


def test_evicted_sse_stream_is_closed_so_the_browser_reconnects(monkeypatch):
    monkeypatch.setattr(daemon, "SUB_MAX", 3)
    hub, srv = start_daemon()
    port = srv.server_port
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        s.sendall(f"GET /events HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
        time.sleep(0.3)
        assert len(hub.subs) == 1
        for i in range(10):  # reader sleeps while a burst overflows its queue
            hub._publish("session", {"now": 1, "session": {"sid": f"x{i}"}})
        assert len(hub.subs) == 0
        s.settimeout(5)
        t0 = time.time()
        while True:  # the server must hang up; keepalives forever would fail this
            chunk = s.recv(65536)
            if not chunk:
                break
            assert time.time() - t0 < 5
        s.close()
    finally:
        stop_daemon(hub, srv)


# ---- P2: hook command ---------------------------------------------------------------


def test_settings_fragment_quotes_paths_and_uses_the_generating_interpreter(tmp_path):
    odd = tmp_path / "dir with space" / "it's"
    odd.mkdir(parents=True)
    hp = odd / "hook.py"
    hp.write_text(HOOK.read_text())
    frag = live_cli.settings_fragment(str(hp))
    cmd = frag["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert shlex.split(cmd) == [sys.executable, str(hp)]
    p = subprocess.run(
        cmd,
        shell=True,
        input=json.dumps(fat_payload()).encode(),
        capture_output=True,
        env={"TIX_LIVE_URL": f"http://127.0.0.1:{free_port()}/hook", "PATH": "/nonexistent"},
        timeout=10,
    )
    assert p.returncode == 0 and p.stdout == b"" and p.stderr == b""


# ---- P3: replay speed ---------------------------------------------------------------


def test_replay_speed_must_be_finite_and_positive():
    import pytest

    from tix import cli

    for bad in ("0", "-1", "nan", "inf", "abc"):
        with pytest.raises(SystemExit) as e:
            cli.main(["live", "replay", str(ROOT / "live_sample.jsonl"), "--speed", bad])
        assert e.value.code == 2
    with pytest.raises(ValueError):
        replay.run(str(ROOT / "live_sample.jsonl"), "http://127.0.0.1:1/hook", 0.0)


# ================================================================ context window

SENTINEL = "SENTINEL-transcript-text-9f3a"


def asst(inp, cr, cc, model="example-model-a", text=SENTINEL, **extra):
    return json.dumps(
        {
            "type": "assistant",
            "message": {
                "model": model,
                "content": [{"type": "text", "text": text}],
                "usage": {
                    "input_tokens": inp,
                    "cache_read_input_tokens": cr,
                    "cache_creation_input_tokens": cc,
                    "output_tokens": 7,
                },
            },
            **extra,
        }
    )


def test_tail_reader_sums_the_three_input_counts_of_the_newest_record(tmp_path):
    f = tmp_path / "t.jsonl"
    f.write_text(
        "\n".join(
            [
                asst(1, 2, 3),
                json.dumps({"type": "user", "message": SENTINEL}),
                asst(10, 2000, 300, model="example-model-b[1m]"),
                json.dumps({"type": "user", "message": SENTINEL}),
            ]
        )
        + "\n"
    )
    assert hook.usage_tail(str(f)) == (2310, "example-model-b[1m]")


def test_tail_reader_large_file_reads_only_the_tail(tmp_path):
    f = tmp_path / "big.jsonl"
    with open(f, "w") as o:
        o.write(asst(1, 1, 1) + "\n")
        for _ in range(3000):
            o.write(json.dumps({"type": "user", "message": "x" * 200}) + "\n")
        o.write(asst(5, 500, 50) + "\n")
    assert f.stat().st_size > hook.TAIL_BYTES
    assert hook.usage_tail(str(f)) == (555, "example-model-a")
    # the only usage record is far outside the window: nothing found, no error
    g = tmp_path / "far.jsonl"
    with open(g, "w") as o:
        o.write(asst(1, 1, 1) + "\n")
        for _ in range(3000):
            o.write(json.dumps({"type": "user", "message": "x" * 200}) + "\n")
    assert hook.usage_tail(str(g)) is None


def test_tail_reader_tolerates_truncated_last_line_and_cut_first_line(tmp_path):
    f = tmp_path / "t.jsonl"
    f.write_text(asst(7, 70, 700) + "\n" + asst(9, 9, 9)[:60])  # last record half written
    assert hook.usage_tail(str(f)) == (777, "example-model-a")
    h = tmp_path / "cut.jsonl"
    h.write_text("x" * 5000 + "\n" + asst(1, 2, 3) + "\n")
    assert hook.usage_tail(str(h), tail=len(asst(1, 2, 3)) + 3) == (6, "example-model-a")


def test_tail_reader_no_usage_missing_unreadable_and_junk(tmp_path):
    f = tmp_path / "t.jsonl"
    f.write_text(json.dumps({"type": "user", "message": SENTINEL}) + "\nnot json {usage\n")
    for p in (str(f), str(tmp_path / "missing"), str(tmp_path), "", None, 5):
        assert hook.usage_tail(p) is None
    f.write_text(asst(0, 0, 0) + "\n" + asst("9", None, True) + "\n")
    assert hook.usage_tail(str(f)) is None
    f.write_text(asst(1, 1, 1, model="bad model " + SENTINEL) + "\n")
    assert hook.usage_tail(str(f)) == (3, "")  # an odd model id is dropped, never forwarded


def test_tail_reader_main_ignores_sidechain_records(tmp_path):
    f = tmp_path / "t.jsonl"
    f.write_text(asst(100, 0, 0) + "\n" + asst(5, 0, 0, isSidechain=True) + "\n")
    assert hook.usage_tail(str(f), main_only=True) == (100, "example-model-a")
    assert hook.usage_tail(str(f)) == (5, "example-model-a")


def test_ctx_only_on_the_three_events_and_subagents_use_their_own_transcript(tmp_path):
    main, sub = tmp_path / "main.jsonl", tmp_path / "sub.jsonl"
    main.write_text(asst(1000, 0, 0) + "\n")
    sub.write_text(asst(50, 0, 0) + "\n")
    base = {"session_id": SID, "transcript_path": str(main)}
    for name in ("Stop", "SubagentStop", "PostToolUse"):
        assert hook.ctx_for({**base, "hook_event_name": name}) == (1000, "example-model-a")
    for name in ("PreToolUse", "UserPromptSubmit", "Notification", "SessionStart"):
        assert hook.ctx_for({**base, "hook_event_name": name}) is None
    sp = {**base, "hook_event_name": "PostToolUse", "agent_id": "a1"}
    assert hook.ctx_for(sp) is None  # no agent transcript offered: no clutter, not the main one
    assert hook.ctx_for({**sp, "agent_transcript_path": str(sub)}) == (50, "example-model-a")


def test_reducers_agree_on_ctx_and_reject_bad_values():
    p = {"hook_event_name": "Stop", "session_id": "s"}
    assert hook.reduce(p, 1.0, (123, "m-1")) == reduce({**p, "ctx": 123, "model": "m-1"}, 1.0)
    for bad in (0, -5, True, 1.5, "9", 10**12):
        assert "ctx" not in red({**p, "ctx": bad}, 1.0)
    assert "model" not in red({**p, "ctx": 5, "model": "no spaces allowed"}, 1.0)
    assert "ctx" not in hook.reduce(p, 1.0, (True, "m"))


def test_forwarder_sends_numbers_never_transcript_text(tmp_path):
    f = tmp_path / "t.jsonl"
    f.write_text(asst(100, 20000, 300, text=SENTINEL) + "\n")
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(204)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.handle_request)
    th.start()
    payload = {k: v for k, v in fat_payload().items() if k != "agent_id"}
    payload["transcript_path"] = str(f)
    p, _ = run_hook(json.dumps(payload).encode(), f"http://127.0.0.1:{srv.server_port}/hook")
    th.join(5)
    srv.server_close()
    assert p.returncode == 0 and p.stdout == b"" and p.stderr == b"" and len(got) == 1
    assert SENTINEL.encode() not in got[0] and str(f).encode() not in got[0]
    e = json.loads(got[0])
    assert e["ctx"] == 20400 and e["model"] == "example-model-a"
    assert set(e) <= set(__import__("tix.live.state", fromlist=["x"]).REDUCED_KEYS)


def test_forwarder_stays_quiet_with_unreadable_transcript(tmp_path):
    url = f"http://127.0.0.1:{free_port()}/hook"
    payload = {**fat_payload(), "transcript_path": str(tmp_path / "nope.jsonl")}
    p, dt = run_hook(json.dumps(payload).encode(), url)
    assert p.returncode == 0 and p.stdout == b"" and p.stderr == b"" and dt < 1.0


def test_context_limit_table():
    from tix.live.state import context_limit as cl

    assert cl("example-model-a", 1000) == 200_000
    assert cl("", 1000) == 200_000
    assert cl("example-model-b[1m]", 1000) == 1_000_000
    assert cl("example-model-b-1m", 5) == 1_000_000
    assert cl("example-model-a", 250_000) == 1_000_000  # plain id but past 200k: a 1M window
    assert cl("example-model-a", 5_000_000) == 5_000_000
    assert cl("example-model-a", 1000, override=64_000) == 64_000


def test_reducer_tracks_context_and_compaction():
    m = mk()
    ev(m, 0, "UserPromptSubmit")
    ev(m, 1, "PostToolUse", tuid="a", tool="Read", ctx=150_000, model="example-model-a")
    a = ag(m)
    assert a.ctx == 150_000 and a.ctx_reset == 0
    v = m.agent_view(m.sessions[SID], a, T0 + 2, 1800)
    assert v["ctx"] == {"n": 150_000, "limit": 200_000, "model": "example-model-a", "reset": 0.0}
    ev(m, 2, "PostToolUse", tuid="b", tool="Read", ctx=160_000)
    assert a.ctx_reset == 0 and a.ctx_model == "example-model-a"
    ev(m, 3, "Stop", ctx=40_000)  # compaction: fell under 60% of the old count
    assert a.ctx == 40_000 and a.ctx_reset == T0 + 3
    ev(m, 4, "PostToolUse", tuid="c", tool="Read", ctx=30_000)  # small old count: no reset
    assert a.ctx_reset == T0 + 3
    ev(m, 5, "PostToolUse", tuid="d", tool="Read")  # events without usage keep the last count
    assert a.ctx == 30_000


def test_visible_change_when_only_context_changes():
    m = mk()
    ev(m, 0, "UserPromptSubmit")
    assert ev(m, 1, "PostToolUse", tool="Read", ctx=1000) == SID
    assert ev(m, 2, "PostToolUse", tool="Read", ctx=1000) is None
    assert ev(m, 3, "PostToolUse", tool="Read", ctx=2000) == SID


def test_subagent_context_is_its_own_and_survives_stop():
    m = mk()
    ev(m, 0, "UserPromptSubmit", ctx=100_000)
    ev(m, 1, "SubagentStart", aid="s1", atype="Explore")
    ev(m, 2, "SubagentStop", aid="s1", ctx=30_000, model="example-model-a")
    assert ag(m, "s1").ctx == 30_000 and ag(m).ctx == 100_000


def test_agents_without_usage_have_no_ctx_in_the_view():
    m = mk()
    ev(m, 0, "UserPromptSubmit")
    assert "ctx" not in m.agent_view(m.sessions[SID], ag(m), T0 + 1, 1800)


def test_daemon_context_limit_override_and_sample_contexts():
    m = Machine(Config(ctx_limit=64_000))
    m.apply({"ev": "Stop", "sid": SID, "ts": T0, "ctx": 32_000}, now=T0)
    v = m.agent_view(m.sessions[SID], ag(m), T0, 1800)
    assert v["ctx"]["limit"] == 64_000
    evs = replay.load(str(ROOT / "live_sample.jsonl"))
    fr, resets = set(), 0
    mm = Machine(Config(long_tool=8, very_long_tool=25, idle_after=20))
    for e in evs:
        mm.apply({**e, "ts": 3_000_000 + e["t"]}, now=3_000_000 + e["t"])
        for s in mm.sessions.values():
            for a in s.agents.values():
                if a.ctx:
                    fr.add(
                        min(4, int(a.ctx / mm.agent_view(s, a, 3_000_000, 1)["ctx"]["limit"] * 5))
                    )
                resets += bool(a.ctx_reset)
    assert fr == {0, 1, 2, 3, 4} and resets


# ================================================================ tail (hook-free feeder)

import os  # noqa: E402

from tix.live import tail as live_tail  # noqa: E402

TS0 = "2026-11-22T10:00:%02d.000Z"


def cc_user(text, sec, **k):
    return json.dumps(
        {
            "type": "user",
            "sessionId": "sess-tail-1",
            "cwd": "/work/example-proj",
            "timestamp": TS0 % sec,
            "message": {"role": "user", "content": text},
            **k,
        }
    )


def cc_asst(blocks, sec, stop=None, usage=(10, 2000, 300), model="example-model-a", **k):
    u = {
        "input_tokens": usage[0],
        "cache_read_input_tokens": usage[1],
        "cache_creation_input_tokens": usage[2],
        "output_tokens": 5,
    }
    return json.dumps(
        {
            "type": "assistant",
            "sessionId": "sess-tail-1",
            "cwd": "/work/example-proj",
            "timestamp": TS0 % sec,
            "message": {
                "role": "assistant",
                "model": model,
                "content": blocks,
                "stop_reason": stop,
                "usage": u,
            },
            **k,
        }
    )


def cc_use(tid, cmd, name="Bash"):
    return {
        "type": "tool_use",
        "id": tid,
        "name": name,
        "input": {"command": cmd, "note": SENTINEL},
    }


def cc_result(tid, sec, err=False):
    return json.dumps(
        {
            "type": "user",
            "sessionId": "sess-tail-1",
            "timestamp": TS0 % sec,
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": tid,
                        "is_error": err,
                        "content": SENTINEL + " output",
                    }
                ],
            },
        }
    )


def mk_tailer(root, since=60 * 24 * 365 * 5):
    sent = []

    def post(body):
        sent.extend(json.loads(body))
        return 204, "boot-1"

    t = live_tail.Tailer("http://127.0.0.1:1/hook", [str(root)], since, post=post)
    return t, sent


def write_lines(path, lines, mode="w"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode) as f:
        for ln in lines:
            f.write(ln + "\n")


def test_tail_maps_a_claude_turn_and_never_leaks_text(tmp_path):
    f = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(
        f,
        [
            cc_user("Please do " + SENTINEL, 0),
            cc_asst(
                [
                    {"type": "text", "text": SENTINEL},
                    cc_use("tu1", f"TOKEN={SENTINEL} git status --short"),
                ],
                1,
                stop="tool_use",
            ),
            cc_result("tu1", 3),
            cc_asst([cc_use("tu2", "ls")], 4, stop="tool_use", usage=(10, 3000, 0)),
            cc_result("tu2", 5, err=True),
            cc_asst(
                [{"type": "text", "text": "done " + SENTINEL}],
                6,
                stop="end_turn",
                usage=(10, 4000, 0),
            ),
        ],
    )
    t, sent = mk_tailer(tmp_path)
    t.tick(now=time.time())
    kinds = [(e["ev"], e.get("tuid"), e.get("cmd")) for e in sent if e["ev"] != "Notification"]
    assert kinds == [
        ("UserPromptSubmit", None, None),
        ("PreToolUse", "tu1", "git status"),
        ("PostToolUse", "tu1", None),
        ("PreToolUse", "tu2", "ls"),
        ("PostToolUseFailure", "tu2", None),
        ("Stop", None, None),
    ]
    assert all(
        e["src"] == "tail" and e["sid"] == "sess-tail-1" and e["cwd"] == "/work/example-proj"
        for e in sent
    )
    assert sent[1]["ctx"] == 2310 and sent[1]["model"] == "example-model-a"
    assert max(e["ctx"] for e in sent if "ctx" in e) == 4010
    blob = json.dumps(sent)
    assert SENTINEL not in blob and "output" not in blob and "TOKEN" not in blob
    assert sent[0]["ts"] < sent[-1]["ts"] and abs(sent[1]["ts"] - sent[0]["ts"] - 1.0) < 1e-6
    for e in sent:
        assert set(e) <= set(state.REDUCED_KEYS)
    m = Machine(Config())
    for e in sent:
        m.apply(e, now=e["ts"])
    a = m.sessions["sess-tail-1"].agents["main"]
    assert a.state == "wait" and a.wait_kind == "stop" and a.ctx == 4010
    assert m.sessions["sess-tail-1"].src == "tail"


def test_tail_follows_appends_partial_lines_truncation_and_vanishing(tmp_path):
    f = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(f, [cc_user("hello", 0)])
    t, sent = mk_tailer(tmp_path)
    t.tick(now=time.time())
    assert [e["ev"] for e in sent] == ["UserPromptSubmit"]
    line = cc_asst([cc_use("tu1", "ls")], 1, stop="tool_use")
    with open(f, "a") as fh:
        fh.write(line[:40])  # half a record
    os.utime(f, None)
    t.poll(time.time() + 1)
    t.flush()
    assert len(sent) == 1
    with open(f, "a") as fh:
        fh.write(line[40:] + "\n")
    os.utime(f, None)
    t.poll(time.time() + 10)
    t.flush()
    assert [e["ev"] for e in sent][1:] == ["PreToolUse"]
    # truncation/rotation: a shorter file starts over
    write_lines(f, [cc_user("n", 9)])
    os.utime(f, None)
    t.poll(time.time() + 20)
    t.flush()
    assert sent[-1]["ev"] == "UserPromptSubmit"
    f.unlink()
    t.poll(time.time() + 30)
    assert not t.files


def test_tail_seed_reads_only_the_tail_and_skips_old_files(tmp_path, monkeypatch):
    monkeypatch.setattr(live_tail, "SEED_TAIL", 4096)
    f = tmp_path / "proj" / "sess-tail-1.jsonl"
    lines = [cc_user("filler " + "x" * 300, i % 60) for i in range(60)]
    lines.append(cc_asst([{"type": "text", "text": "ok"}], 59, stop="end_turn"))
    write_lines(f, lines)
    old = tmp_path / "proj" / "sess-old.jsonl"
    write_lines(old, [cc_user("hi", 0)])
    os.utime(old, (1_000, 1_000))
    t, sent = mk_tailer(tmp_path, since=30)
    t.tick(now=time.time())
    assert 0 < len(sent) < 40 and sent[-1]["ev"] == "Stop" and sent[-1]["ctx"] == 2310
    assert str(old) not in t.files


def test_tail_subagents_get_lanes_and_finished_ones_are_skipped(tmp_path):
    base = tmp_path / "proj" / "sess-tail-1"
    live = base / "subagents" / "agent-aaa111.jsonl"
    done = base / "subagents" / "agent-bbb222.jsonl"
    (base / "subagents").mkdir(parents=True)
    (base / "subagents" / "agent-aaa111.meta.json").write_text(
        json.dumps({"agentType": "Explore", "description": SENTINEL})
    )
    sub = lambda s: s.replace(  # noqa: E731
        '"sessionId"', '"isSidechain": true, "agentId": "aaa111", "sessionId"'
    )
    write_lines(
        live,
        [
            sub(cc_user("task " + SENTINEL, 0)),
            sub(cc_asst([cc_use("s1", "grep -r x")], 1, stop="tool_use", usage=(1, 20000, 0))),
        ],
    )
    write_lines(
        done,
        [
            sub(cc_user("task", 0)),
            sub(cc_asst([{"type": "text", "text": "x"}], 1, stop="end_turn")),
        ],
    )
    t, sent = mk_tailer(tmp_path)
    t.tick(now=time.time())
    assert {e.get("aid") for e in sent} == {"aaa111"}
    assert [e["ev"] for e in sent] == ["SubagentStart", "PreToolUse"]
    assert sent[0]["atype"] == "Explore" and sent[0]["sid"] == "sess-tail-1"
    assert sent[1]["ctx"] == 20001 and SENTINEL not in json.dumps(sent)
    write_lines(
        live,
        [
            sub(cc_result("s1", 4)),
            sub(cc_asst([{"type": "text", "text": "x"}], 5, stop="end_turn")),
        ],
        "a",
    )
    os.utime(live, None)
    t.poll(time.time() + 5)
    t.flush()
    assert [e["ev"] for e in sent][2:] == ["PostToolUse", "SubagentStop"]
    m = Machine(Config())
    for e in sent:
        m.apply(e, now=e["ts"])
    assert m.sessions["sess-tail-1"].agents["aaa111"].state == "ended"


def test_tail_interrupt_text_is_a_stop(tmp_path):
    f = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(
        f,
        [
            cc_user("go", 0),
            cc_asst([cc_use("t", "sleep 5")], 1, stop="tool_use"),
            cc_user("[Request interrupted by user for tool use]", 2),
            cc_user("<system-reminder>x</system-reminder>", 3, isMeta=True),
        ],
    )
    t, sent = mk_tailer(tmp_path)
    t.tick(now=time.time())
    assert [e["ev"] for e in sent] == ["UserPromptSubmit", "PreToolUse", "Stop"]


def codex_rollout(path, sentinel=SENTINEL):
    ids = "01a20517-243e-7cf1-88ca-39cf28969cb6"
    recs = [
        {
            "timestamp": TS0 % 0,
            "type": "session_meta",
            "payload": {
                "id": ids,
                "cwd": "/work/example-cx",
                "base_instructions": {"text": sentinel},
            },
        },
        {
            "timestamp": TS0 % 1,
            "type": "turn_context",
            "payload": {"model": "example-codex-1", "cwd": "/work/example-cx"},
        },
        {
            "timestamp": TS0 % 1,
            "type": "event_msg",
            "payload": {"type": "task_started", "model_context_window": 258400},
        },
        {
            "timestamp": TS0 % 2,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": sentinel}],
            },
        },
        {
            "timestamp": TS0 % 3,
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "c1",
                "arguments": json.dumps({"cmd": f"git diff {sentinel}"}),
            },
        },
        {
            "timestamp": TS0 % 4,
            "type": "response_item",
            "payload": {"type": "function_call_output", "call_id": "c1", "output": sentinel},
        },
        {
            "timestamp": TS0 % 4,
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 51000, "output_tokens": 9},
                    "model_context_window": 258400,
                },
            },
        },
        {
            "timestamp": TS0 % 5,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": sentinel}],
            },
        },
        {
            "timestamp": TS0 % 6,
            "type": "event_msg",
            "payload": {"type": "task_complete", "last_agent_message": sentinel},
        },
    ]
    write_lines(path, [json.dumps(r) for r in recs])
    return ids


def test_tail_maps_a_codex_rollout(tmp_path):
    p = (
        tmp_path
        / "2026"
        / "11"
        / "22"
        / "rollout-2026-11-22T10-00-00-01a20517-243e-7cf1-88ca-39cf28969cb6.jsonl"
    )
    ids = codex_rollout(p)
    t, sent = mk_tailer(tmp_path)
    t.tick(now=time.time())
    assert [e["ev"] for e in sent] == [
        "SessionStart",
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "Notification",
        "Stop",
    ] or [e["ev"] for e in sent] == [
        "SessionStart",
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "Stop",
    ]
    pre = [e for e in sent if e["ev"] == "PreToolUse"][0]
    assert pre["tool"] == "exec_command" and pre["cmd"] == "git diff" and pre["sid"] == ids
    ctx = [e for e in sent if "ctx" in e]
    assert (
        ctx
        and ctx[0]["ctx"] == 51000
        and ctx[0]["lim"] == 258400
        and ctx[0]["model"] == "example-codex-1"
    )
    assert SENTINEL not in json.dumps(sent)
    m = Machine(Config())
    for e in sent:
        m.apply(e, now=e["ts"])
    v = m.agent_view(m.sessions[ids], m.sessions[ids].agents["main"], time.time(), 1800)
    assert v["ctx"]["limit"] == 258400 and v["state"] == "wait"


def test_tail_reseeds_when_the_daemon_restarts_or_was_down(tmp_path):
    f = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(f, [cc_user("hi", 0)])
    boots = ["b1"]
    sent = []
    down = []

    def post(body):
        if down:
            raise ConnectionRefusedError()
        sent.extend(json.loads(body))
        return 204, boots[0]

    t = live_tail.Tailer("http://127.0.0.1:1/hook", [str(tmp_path)], 10**6, post=post)
    t.tick(now=time.time())
    assert len(sent) == 1
    boots[0] = "b2"  # restarted daemon: has no state
    write_lines(f, [cc_user("again", 5)], "a")
    os.utime(f, None)
    t.poll(time.time() + 10)
    t.flush()
    assert [e["ev"] for e in sent].count("UserPromptSubmit") >= 3  # new record plus the reseed
    down.append(1)
    write_lines(f, [cc_user("while down", 6)], "a")
    os.utime(f, None)
    t.poll(time.time() + 20)
    t.flush()
    assert t.queue and t.failed  # kept for later
    down.clear()
    n = len(sent)
    t.flush()
    assert len(sent) > n and not t.queue


def test_daemon_ignores_tail_events_while_hooks_report_the_session():
    hub = daemon.Hub(Config(), hook_grace=300.0)
    tail_ev = {"ev": "UserPromptSubmit", "sid": "s-x", "src": "tail"}
    assert hub.ingest(tail_ev)
    assert hub.m.sessions["s-x"].src == "tail"
    assert hub.ingest(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-x",
            "tool_name": "Read",
            "tool_use_id": "h1",
        }
    )
    assert hub.m.sessions["s-x"].src == "hook"
    before = hub.events
    assert hub.ingest({**tail_ev, "ev": "Stop"})  # accepted but ignored
    ag_ = hub.m.sessions["s-x"].agents["main"]
    assert ag_.state == "tool" and hub.tail_dropped == 1 and hub.events == before
    # another session is unaffected, and so is the same one once the grace has passed
    assert hub.ingest({"ev": "Stop", "sid": "s-y", "src": "tail"})
    assert hub.m.sessions["s-y"].agents["main"].state == "wait"
    hub.hook_grace = 0.0
    hub.ingest({**tail_ev, "ev": "Stop"})
    assert hub.m.sessions["s-x"].agents["main"].state == "wait"
    assert hub.m.sessions["s-x"].src == "tail"
    # list bodies, with junk entries
    assert hub.ingest([{"ev": "UserPromptSubmit", "sid": "s-z", "src": "tail"}, "junk", 5])
    assert "s-z" in hub.m.sessions
    assert not hub.ingest(["junk"])


def test_src_key_is_only_accepted_as_tail_and_lim_needs_ctx():
    assert "src" not in red({"ev": "Stop", "sid": "s", "src": "hook"})
    assert red({"ev": "Stop", "sid": "s", "src": "tail"})["src"] == "tail"
    assert "lim" not in red({"ev": "Stop", "sid": "s", "lim": 5})
    assert red({"ev": "Stop", "sid": "s", "ctx": 3, "lim": 9})["lim"] == 9
    assert "lim" not in red({"ev": "Stop", "sid": "s", "ctx": 3, "lim": -1})


def test_tail_end_to_end_into_a_real_daemon_and_session_view_marks_the_source(tmp_path):
    import urllib.request

    f = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(f, [cc_user("x", 0), cc_asst([cc_use("t1", "pytest -q")], 1, stop="tool_use")])
    hub, srv = start_daemon()
    try:
        port = srv.server_port
        t = live_tail.Tailer(f"http://127.0.0.1:{port}/hook", [str(tmp_path)], 10**6)
        t.tick(now=time.time())
        snap = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/state").read())
        s = snap["sessions"][0]
        assert s["src"] == "tail" and s["label"] == "example-proj"
        a = s["agents"][0]
        assert a["state"] == "tool" and a["tool"]["detail"] == "pytest" and a["ctx"]["n"] == 2310
        assert SENTINEL not in json.dumps(snap)
    finally:
        stop_daemon(hub, srv)


def test_tail_idle_polling_does_not_read_unchanged_files(tmp_path):
    f = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(f, [cc_user("x", 0)])
    t, sent = mk_tailer(tmp_path)
    now = time.time()
    t.tick(now=now)
    reads = t.stats["reads"]
    for i in range(1, 20):
        t.poll(now + i)
    assert t.stats["reads"] == reads


# ---------------------------------------------------------------- tail: how runs really end

AID = "aaa111"


def sub_rec(line):
    return line.replace('"sessionId"', f'"isSidechain": true, "agentId": "{AID}", "sessionId"')


def sub_setup(tmp_path, lines):
    live = tmp_path / "proj" / "sess-tail-1" / "subagents" / f"agent-{AID}.jsonl"
    write_lines(live, [sub_rec(x) for x in lines])
    return live


def states(sent, aid=None, sid="sess-tail-1"):
    m = Machine(Config())
    for e in sent:
        m.apply(e, now=e["ts"] if "ts" in e else time.time())
    s = m.sessions.get(sid)
    return {k: a.state for k, a in s.agents.items()} if s else {}


def hand_back(sec):
    return [
        cc_asst(
            [
                {
                    "type": "tool_use",
                    "id": "hb1",
                    "name": "SubagentHandback",
                    "input": {"message": SENTINEL},
                }
            ],
            sec,
            stop="tool_use",
        ),
        cc_result("hb1", sec + 1),
    ]


def test_tail_handback_tool_result_ends_the_subagent(tmp_path):
    live = sub_setup(
        tmp_path,
        [cc_user("task", 0), cc_asst([cc_use("s1", "ls")], 1, stop="tool_use"), cc_result("s1", 2)],
    )
    t, sent = mk_tailer(tmp_path)
    t.tick(now=time.time())
    assert states(sent)[AID] != "ended"
    write_lines(live, [sub_rec(x) for x in hand_back(4)], "a")
    os.utime(live, None)
    t.poll(time.time() + 5)
    t.flush()
    assert [e["ev"] for e in sent][-2:] == ["PostToolUse", "SubagentStop"]
    assert states(sent)[AID] == "ended" and SENTINEL not in json.dumps(sent)
    # and a run that was already over when the tailer started never gets a lane
    t2, sent2 = mk_tailer(tmp_path)
    t2.tick(now=time.time())
    assert not [e for e in sent2 if e.get("aid") == AID]


def notification(sec, status="completed", tid=AID, kind="task-notification"):
    body = (
        f"<task-notification><task-id>{tid}</task-id><status>{status}</status>"
        f"<result>{SENTINEL}</result></task-notification>"
    )
    return cc_user(body, sec, origin={"kind": kind})


def test_tail_parent_task_notification_ends_the_subagent(tmp_path):
    main = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(main, [cc_user("go", 0)])
    sub_setup(
        tmp_path,
        [cc_user("task", 0), cc_asst([{"type": "text", "text": "thinking"}], 1, stop=None)],
    )
    t, sent = mk_tailer(tmp_path)
    t.tick(now=time.time())
    assert states(sent)[AID] == "inference"
    write_lines(main, [notification(9)], "a")
    os.utime(main, None)
    t.poll(time.time() + 6)
    t.flush()
    assert states(sent)[AID] == "ended"
    assert SENTINEL not in json.dumps(sent)
    # a failed run counts too; a still-running notification does not
    write_lines(main, [notification(10, status="running")], "a")
    n = len(sent)
    t.poll(time.time() + 12)
    t.flush()
    assert not [e for e in sent[n:] if e["ev"] == "SubagentStop"]


def test_tail_parent_known_before_the_subagent_file_is_seen(tmp_path):
    main = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(main, [cc_user("go", 0), notification(5)])
    sub_setup(
        tmp_path, [cc_user("task", 0), cc_asst([{"type": "text", "text": "x"}], 1, stop=None)]
    )
    t, sent = mk_tailer(tmp_path)
    t.tick(now=time.time())  # parents are seeded first, so the subagent is skipped
    assert not [e for e in sent if e.get("aid")]


def test_tail_task_status_attachment_and_sync_agent_result_end_the_subagent(tmp_path):
    for mode in ("attachment", "result"):
        root = tmp_path / mode
        main = root / "proj" / "sess-tail-1.jsonl"
        write_lines(main, [cc_user("go", 0)])
        sub_setup(
            root, [cc_user("task", 0), cc_asst([{"type": "text", "text": "x"}], 1, stop=None)]
        )
        t, sent = mk_tailer(root)
        t.tick(now=time.time())
        assert states(sent)[AID] == "inference"
        if mode == "attachment":
            rec = json.dumps(
                {
                    "type": "attachment",
                    "timestamp": TS0 % 8,
                    "attachment": {
                        "type": "task_status",
                        "taskId": AID,
                        "status": "completed",
                        "deltaSummary": SENTINEL,
                    },
                }
            )
        else:
            rec = json.dumps(
                {
                    "type": "user",
                    "sessionId": "sess-tail-1",
                    "timestamp": TS0 % 8,
                    "toolUseResult": {"agentId": AID, "status": "completed", "prompt": SENTINEL},
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "ag1", "content": SENTINEL}
                        ],
                    },
                }
            )
        write_lines(main, [rec], "a")
        os.utime(main, None)
        t.poll(time.time() + 6)
        t.flush()
        assert states(sent)[AID] == "ended", mode
        assert SENTINEL not in json.dumps(sent)
    # an async launch result is not a completion
    root = tmp_path / "launch"
    main = root / "proj" / "sess-tail-1.jsonl"
    write_lines(main, [cc_user("go", 0)])
    sub_setup(root, [cc_user("task", 0), cc_asst([{"type": "text", "text": "x"}], 1, stop=None)])
    t, sent = mk_tailer(root)
    t.tick(now=time.time())
    launch = json.dumps(
        {
            "type": "user",
            "sessionId": "sess-tail-1",
            "timestamp": TS0 % 2,
            "toolUseResult": {"agentId": AID, "status": "async_launched", "isAsync": True},
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "ag1", "content": "x"}],
            },
        }
    )
    write_lines(main, [launch], "a")
    os.utime(main, None)
    t.poll(time.time() + 6)
    t.flush()
    assert states(sent)[AID] == "inference"


def test_tail_records_right_after_a_parent_reported_finish_do_not_revive_the_lane(tmp_path):
    main = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(main, [cc_user("go", 0)])
    live = sub_setup(
        tmp_path, [cc_user("task", 0), cc_asst([cc_use("s1", "ls")], 1, stop="tool_use")]
    )
    t, sent = mk_tailer(tmp_path)
    t.tick(now=time.time())
    write_lines(main, [notification(5)], "a")
    os.utime(main, None)
    t.poll(time.time() + 6)
    write_lines(live, [sub_rec(cc_result("s1", 7))], "a")  # the run's last record lands just after
    os.utime(live, None)
    t.poll(time.time() + 7)
    t.flush()
    assert states(sent)[AID] == "ended"
    write_lines(
        live,
        [
            sub_rec(cc_user("continue", 40)),
            sub_rec(cc_asst([cc_use("s2", "ls")], 41, stop="tool_use")),
        ],
        "a",
    )
    os.utime(live, None)
    t.poll(time.time() + 8)
    t.flush()
    assert states(sent)[AID] == "tool"  # a resumed agent is shown again


def test_tail_quiet_inference_means_done_for_subagents_and_idle_for_main(tmp_path):
    main = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(main, [cc_user("go", 0)])
    live = sub_setup(  # noqa: F841
        tmp_path, [cc_user("task", 0), cc_asst([{"type": "text", "text": "x"}], 1, stop=None)]
    )
    t, sent = mk_tailer(tmp_path)
    t.tick(now=time.time())
    assert states(sent) == {"main": "inference", AID: "inference"}
    t.poll(time.time() + live_tail.QUIET - 30)  # not quiet long enough yet
    t.flush()
    assert states(sent) == {"main": "inference", AID: "inference"}
    t.poll(time.time() + live_tail.QUIET + 30)
    t.flush()
    assert states(sent) == {"main": "idle", AID: "ended"}
    m = Machine(Config())
    for e in sent:
        m.apply(e, now=e["ts"] if "ts" in e else time.time())
    assert m.shown(m.sessions["sess-tail-1"].agents["main"], time.time()) == "idle"
    assert [e["ev"] for e in sent].count("Stop") == 1  # fired once, not on every poll
    # growth brings the main agent back
    write_lines(main, [cc_user("back", 50)], "a")
    os.utime(main, None)
    t.poll(time.time() + live_tail.QUIET + 40)
    t.flush()
    assert states(sent)["main"] == "inference"


def test_tail_quiet_tool_or_wait_is_left_alone_and_seed_applies_quiet_too(tmp_path):
    main = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(main, [cc_user("go", 0), cc_asst([cc_use("t1", "sleep 600")], 1, stop="tool_use")])
    t, sent = mk_tailer(tmp_path)
    t.tick(now=time.time())
    t.poll(time.time() + live_tail.QUIET * 3)
    t.flush()
    assert states(sent)["main"] == "tool"  # a long tool with no growth is believable
    # a session that is quiet in inference already when the tailer starts is idle straight away
    root = tmp_path / "old"
    f2 = root / "proj" / "sess-tail-1.jsonl"
    write_lines(f2, [cc_user("go", 0)])
    old = time.time() - live_tail.QUIET - 60
    os.utime(f2, (old, old))
    t2, sent2 = mk_tailer(root)
    t2.tick(now=time.time())
    assert states(sent2)["main"] == "idle"
    assert sent2[-1]["ev"] == "Notification" and sent2[-1]["ntype"] == "idle_prompt"


def test_tail_drains_more_than_one_chunk_before_calling_a_file_caught_up(tmp_path, monkeypatch):
    monkeypatch.setattr(live_tail, "CHUNK", 600)
    f = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(f, [cc_user("hi", 0)])
    t, sent = mk_tailer(tmp_path)
    t.tick(now=time.time())
    lines = [cc_asst([cc_use("tu1", "sleep")], 1, stop="tool_use"), cc_result("tu1", 2)]
    lines += [cc_user("pad " + "x" * 300, 3) for _ in range(12)]
    lines += [cc_asst([{"type": "text", "text": "ok"}], 4, stop="end_turn")]
    write_lines(f, lines, "a")
    now = time.time()
    for i in range(1, 30):  # the file never changes again: only the unread backlog drives polls
        t.poll(now + i * 10)
        t.flush()
    assert [e["ev"] for e in sent if e["ev"] in ("Stop",)] == ["Stop"]


def test_tail_status_codes_retry_transient_and_report_permanent(tmp_path, capsys):
    f = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(f, [cc_user("hi", 0)])
    codes = [503]
    got = []

    def post(body):
        if body != b"[]":
            got.append(codes[0])
        return (codes[0] if body != b"[]" else 204), "b1"

    t = live_tail.Tailer("http://127.0.0.1:1/hook", [str(tmp_path)], 10**6, post=post)
    t.tick(now=time.time())
    assert t.queue and t.stats["posted"] == 0  # 503: kept
    codes[0] = 404
    t.flush()
    assert not t.queue and t.stats["posted"] == 0 and t.stats["rejected"] == 1
    assert "404" in capsys.readouterr().err


def test_tail_resyncs_before_sending_deltas_to_a_restarted_daemon(tmp_path):
    f = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(f, [cc_user("hi", 0)])
    boot = ["b1"]
    hub = []

    def post(body):
        for e in json.loads(body):
            hub.append(e)
        return 204, boot[0]

    t = live_tail.Tailer("http://127.0.0.1:1/hook", [str(tmp_path)], 10**6, post=post)
    t.tick(now=time.time())
    boot[0] = "b2"
    hub.clear()  # the new daemon knows nothing
    write_lines(f, [cc_asst([cc_use("tu1", "sleep 9")], 5, stop="tool_use")], "a")
    os.utime(f, None)
    t.probed = 0.0
    t.poll(time.time() + 10)
    t.flush()
    m = Machine(Config())
    for e in hub:
        m.apply(e, now=e["ts"])
    ag = m.sessions["sess-tail-1"].agents["main"]
    assert ag.state == "tool"  # the running tool survives the resync


def test_tail_notices_a_restart_with_nothing_to_send(tmp_path):
    f = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(f, [cc_user("hi", 0)])
    boot = ["b1"]
    n = []

    def post(body):
        n.extend(json.loads(body))
        return 204, boot[0]

    t = live_tail.Tailer("http://127.0.0.1:1/hook", [str(tmp_path)], 10**6, post=post)
    t.tick(now=time.time())
    assert len(n) == 1
    boot[0] = "b2"
    t.probed = 0.0  # the idle probe is due
    t.flush()
    assert len(n) == 2 and n[1]["ev"] == "UserPromptSubmit"


def test_subagent_cwd_does_not_take_over_the_session():
    m = Machine(Config())
    m.apply({"ev": "UserPromptSubmit", "sid": "s1", "cwd": "/work/main-proj", "ts": 1.0}, now=1.0)
    m.apply(
        {
            "ev": "PreToolUse",
            "sid": "s1",
            "aid": "sub1",
            "cwd": "/work/other-tree",
            "tuid": "t",
            "tool": "Read",
            "ts": 2.0,
        },
        now=2.0,
    )
    assert m.sessions["s1"].cwd == "/work/main-proj"
    m.apply(
        {
            "ev": "PreToolUse",
            "sid": "s2",
            "aid": "sub1",
            "cwd": "/work/only-sub",
            "tuid": "t",
            "tool": "Read",
            "ts": 2.0,
        },
        now=2.0,
    )
    assert m.sessions["s2"].cwd == "/work/only-sub"  # fallback while the main cwd is unknown
    m.apply({"ev": "UserPromptSubmit", "sid": "s2", "cwd": "/work/real", "ts": 3.0}, now=3.0)
    assert m.sessions["s2"].cwd == "/work/real"


def test_tail_seed_keeps_a_subagent_resumed_after_the_parent_saw_it_finish(tmp_path):
    main = tmp_path / "proj" / "sess-tail-1.jsonl"
    write_lines(main, [cc_user("go", 0), notification(5)])
    sub_setup(
        tmp_path,
        [
            cc_user("task", 0),
            cc_asst([{"type": "text", "text": "x"}], 1, stop="end_turn"),
            cc_user("again", 30),
            cc_asst([cc_use("s9", "sleep 5")], 31, stop="tool_use"),
        ],
    )
    t, sent = mk_tailer(tmp_path)
    t.tick(now=time.time())
    assert states(sent).get(AID) == "tool"


def test_tail_failed_handback_does_not_end_the_subagent(tmp_path):
    live = sub_setup(
        tmp_path,
        [cc_user("task", 0), cc_asst([cc_use("s1", "ls")], 1, stop="tool_use"), cc_result("s1", 2)],
    )
    t, sent = mk_tailer(tmp_path)
    t.tick(now=time.time())
    hb = hand_back(4)
    hb[1] = cc_result("hb1", 5, err=True)
    write_lines(live, [sub_rec(x) for x in hb], "a")
    os.utime(live, None)
    t.poll(time.time() + 5)
    t.flush()
    assert "SubagentStop" not in [e["ev"] for e in sent]
    assert states(sent)[AID] != "ended"


def test_tail_codex_seed_reads_the_header_when_the_suffix_has_none(tmp_path):
    ids = "01a20517-243e-7cf1-88ca-39cf28969cb7"
    p = tmp_path / "2026" / "11" / "22" / f"rollout-2026-11-22T10-00-00-{ids}.jsonl"
    pad = {
        "timestamp": TS0 % 2,
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "x" * 4000}],
        },
    }
    recs: list[dict] = [
        {"timestamp": TS0 % 0, "type": "session_meta", "payload": {"id": ids, "cwd": str(tmp_path)}}
    ]
    recs += [pad] * 160  # past the seed window
    recs += [{"timestamp": TS0 % 5, "type": "event_msg", "payload": {"type": "task_started"}}]
    write_lines(p, [json.dumps(r) for r in recs])
    assert p.stat().st_size > live_tail.SEED_TAIL
    t, sent = mk_tailer(tmp_path)
    t.tick(now=time.time())
    assert sent and all(e["cwd"] == str(tmp_path) for e in sent)


def test_config_event_carries_the_thresholds_for_open_pages():
    hub = daemon.Hub(Config())
    got = []
    hub._publish = lambda kind, data: got.append((kind, data))  # ty: ignore[invalid-assignment]  # test double replaces the method
    hub.set_config({"cfg": {"long_tool": 3.5, "very_long_tool": 20, "idle_after": 9}})
    kind, data = got[-1]
    assert kind == "config" and data["cfg"] == {
        "long_tool": 3.5,
        "very_long_tool": 20.0,
        "idle_after": 9.0,
    }


def test_hook_seen_is_pruned_once_grace_has_passed():
    hub = daemon.Hub(Config(), hook_grace=0.05)
    for i in range(300):
        hub.ingest({"ev": "UserPromptSubmit", "sid": f"s{i}"})
    time.sleep(0.1)
    hub.ingest({"ev": "UserPromptSubmit", "sid": "late"})
    assert len(hub.hook_seen) < 10
