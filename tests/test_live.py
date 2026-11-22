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
    m.apply({"ev": "PreToolUse", "sid": SID, "tuid": "x", "tool": "Read", "ts": T0 + 5}, now=T0 + 11)
    for h in ag(m).hist:
        assert h[2] >= h[1]


# ---------------------------------------------------------------- reducer / privacy

FORBIDDEN = (
    "prompt", "tool_input", "tool_response", "tool_calls", "last_assistant_message", "message",
    "transcript_path", "error", "SECRET", "scratchpad",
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
        "tool_input": {"command": "TOKEN=SECRET curl --header SECRET https://example.invalid", "description": "SECRET"},
        "tool_response": "SECRET output",
        "tool_calls": [{"tool_response": "SECRET"}],
        "last_assistant_message": "SECRET",
        "error": "SECRET failure text",
        "background_tasks": [{"command": "SECRET"}],
        "duration_ms": 12,
        "agent_id": "ag-1",
    }


def test_reduced_event_has_no_prompt_or_output_fields():
    for fn in (lambda p: reduce(p, 5.0), lambda p: hook.reduce(p, 5.0)):
        out = fn(fat_payload())
        blob = json.dumps(out)
        for bad in FORBIDDEN:
            assert bad not in blob, bad
        assert set(out) <= {"ev", "sid", "aid", "atype", "tool", "tuid", "cwd", "ts", "ntype",
                            "cmd", "dur", "intr", "bg"}
        assert out["cmd"] == "curl --header"  # env assignment skipped, two words, no URL
        assert out["bg"] == 1 and out["dur"] == 12


def test_forwarder_and_daemon_reducers_agree():
    for p in (fat_payload(), {"hook_event_name": "Stop", "session_id": "s", "background_tasks": []},
              {"hook_event_name": "Notification", "session_id": "s", "notification_type": "idle_prompt"},
              {"hook_event_name": "PostToolUseFailure", "session_id": "s", "is_interrupt": True,
               "duration_ms": 3.0}):
        assert hook.reduce(p, 1.0) == reduce(p, 1.0)


def test_reduce_rejects_junk():
    assert reduce("x") is None and reduce({}) is None
    assert reduce({"hook_event_name": "Stop"}) is None
    assert hook.reduce([1], 0) is None


# ---------------------------------------------------------------- forwarder process


def run_hook(stdin: bytes, url: str):
    t = time.monotonic()
    p = subprocess.run(
        [sys.executable, str(HOOK)], input=stdin, capture_output=True,
        env={"TIX_LIVE_URL": url, "PATH": "/usr/bin:/bin"}, timeout=10,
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

        def log_message(self, *a):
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
        req = urllib.request.Request(f"http://127.0.0.1:{port}/hook", b"{}", {"Content-Type": "text/plain"})
        try:
            urllib.request.urlopen(req)
            assert False
        except urllib.error.HTTPError as ex:
            assert ex.code == 415
        snap = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/state").read())
        assert snap["sessions"] and snap["sessions"][0]["agents"]
        assert "cwd" not in json.dumps(snap)
        assert "<title>tix live</title>" in urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
    finally:
        hub.stop.set()
        srv.shutdown()
    lines = [json.loads(x) for x in rec.read_text().splitlines()]
    assert lines and all(set(x) <= {"ev", "sid", "aid", "atype", "tool", "tuid", "cwd", "ts", "ntype", "cmd", "dur", "intr", "bg"} for x in lines)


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
    assert {"inference", "tool", "long_tool", "very_long_tool", "waiting_on_s", "idle", "ended"} <= seen
    assert len(subs) == 2 and parallel
