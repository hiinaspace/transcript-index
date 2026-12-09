import json
from datetime import UTC, datetime

from hypothesis import given
from hypothesis import strategies as st

from tix import cli, db, sources, util
from tix.model import Session, write

BASE = datetime(2026, 11, 1, tzinfo=UTC).timestamp()


def T(sec: float) -> str:
    return datetime.fromtimestamp(BASE + sec, UTC).isoformat(timespec="milliseconds")[:-6] + "Z"


def rec(**d) -> str:
    return json.dumps(d) + "\n"


def user(sec, content, sid="S1", **kw):
    return rec(type="user", sessionId=sid, timestamp=T(sec), message={"content": content}, **kw)


def asst(sec, mid, blocks, sid="S1"):
    return rec(
        type="assistant",
        sessionId=sid,
        timestamp=T(sec),
        message={"id": mid, "model": "m1", "content": blocks},
    )


def tu(tid, name="Bash", **inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def tr(tid, **kw):
    return {"type": "tool_result", "tool_use_id": tid, "content": "ok", **kw}


def txt(t="hi"):
    return {"type": "text", "text": t}


def parse(tmp_path, lines, name="S1.jsonl"):
    p = tmp_path / name
    p.write_text("".join(lines))
    s = sources.parse_claude_code(str(p))
    assert s is not None
    return s


def by_kind(s, kind):
    return sorted((x for x in s.spans if x.kind == kind), key=lambda x: (x.t0, x.name or ""))


def sec(ts):
    return round(datetime.fromisoformat(ts).timestamp() - BASE, 3)


def test_sequential_tools(tmp_path):
    s = parse(
        tmp_path,
        [
            user(0, "go", entrypoint="cli"),
            asst(2, "m1", [{"type": "thinking", "thinking": "t"}]),
            asst(3, "m1", [tu("A", command="x")]),
            user(5, [tr("A")]),
            asst(7, "m2", [tu("B", "Read")]),
            user(8, [tr("B")]),
            asst(10, "m3", [txt()]),
        ],
    )
    inf = by_kind(s, "inference")
    assert [(sec(x.t0), sec(x.t1), x.name) for x in inf] == [
        (0, 3, "m1"),
        (5, 7, "m1"),
        (8, 10, "m1"),
    ]
    tools = by_kind(s, "tool")
    assert [(x.name, sec(x.t0), sec(x.t1)) for x in tools] == [("Bash", 3, 5), ("Read", 7, 8)]
    assert not by_kind(s, "wait") and not by_kind(s, "background")


def test_parallel_batch_pairs_by_id(tmp_path):
    s = parse(
        tmp_path,
        [
            user(0, "go", entrypoint="cli"),
            asst(1, "m1", [tu("A", "Bash", command="a")]),
            asst(2, "m1", [tu("B", "Read")]),
            user(5, [tr("B")]),  # B answers first
            user(9, [tr("A")]),
            asst(10, "m2", [txt()]),
        ],
    )
    tools = {x.name: (sec(x.t0), sec(x.t1)) for x in by_kind(s, "tool")}
    assert tools == {"Bash": (1, 9), "Read": (2, 5)}
    inf = by_kind(s, "inference")
    assert [(sec(x.t0), sec(x.t1)) for x in inf] == [
        (0, 2),
        (9, 10),
    ]  # next one waits for the last result


def test_sync_agent_call_links_child(tmp_path):
    child = tmp_path / "S1" / "subagents"
    child.mkdir(parents=True)
    (child / "agent-abc123.jsonl").write_text(
        user(2, "brief", sid="S1") + asst(4, "c1", [txt("done")], sid="S1")
    )
    main = [
        user(0, "go", entrypoint="cli"),
        asst(1, "m1", [tu("A", "Agent", prompt="x")]),
        user(
            6,
            [tr("A")],
            toolUseResult={"status": "completed", "agentId": "abc123", "totalDurationMs": 4000},
        ),
        asst(7, "m2", [txt()]),
    ]
    s = parse(tmp_path, main)
    (agent,) = by_kind(s, "tool")
    assert agent.name == "Agent" and (sec(agent.t0), sec(agent.t1)) == (1, 6)
    assert agent.ref == "claude-code:agent-abc123" and not agent.detail
    assert not by_kind(s, "background")
    sub = sources.parse_claude_code(str(child / "agent-abc123.jsonl"))
    assert sub is not None
    assert sub.sid == agent.ref and sub.parent_sid == "claude-code:S1"
    assert [(sec(x.t0), sec(x.t1)) for x in sub.spans if x.kind == "inference"] == [(2, 4)]
    assert not [x for x in sub.spans if x.kind == "wait"]  # no wait after a subagent's last message


NOTIF = (
    "<task-notification>\n<task-id>bg1</task-id>\n<tool-use-id>A</tool-use-id>\n"
    "<status>completed</status>\n</task-notification>"
)


def test_background_bash_and_notification(tmp_path):
    s = parse(
        tmp_path,
        [
            user(0, "go", entrypoint="cli"),
            asst(1, "m1", [tu("A", "Bash", command="sleep", run_in_background=True)]),
            user(2, [tr("A")], toolUseResult={"backgroundTaskId": "bg1", "interrupted": False}),
            asst(3, "m2", [txt("waiting")]),
            user(60, NOTIF, origin={"kind": "task-notification"}),
            asst(62, "m3", [txt("done")]),
        ],
    )
    (bg,) = by_kind(s, "background")
    assert (sec(bg.t0), sec(bg.t1)) == (2, 60) and bg.name == "Bash"
    assert "open" not in (bg.detail or {}) and bg.detail["task"] == "bg1"
    (launch,) = by_kind(s, "tool")
    assert launch.detail == {"bg": True}
    (w,) = by_kind(s, "wait")
    assert (w.name, sec(w.t0), sec(w.t1)) == ("task notification", 3, 60)


def test_async_agent_closed_by_agent_message_and_open_flag(tmp_path):
    msg = '<agent-message from="ag1">[Subagent hand-back] report</agent-message>'
    s = parse(
        tmp_path,
        [
            user(0, "go", entrypoint="cli"),
            asst(1, "m1", [tu("A", "Agent", prompt="x"), tu("B", "Agent", prompt="y")]),
            user(2, [tr("A")], toolUseResult={"status": "async_launched", "agentId": "ag1"}),
            user(2.1, [tr("B")], toolUseResult={"status": "async_launched", "agentId": "ag2"}),
            asst(3, "m2", [txt()]),
            user(30, msg, isMeta=True, origin={"kind": "peer"}),
            asst(31, "m3", [txt()]),
        ],
    )
    bgs = {x.ref: x for x in by_kind(s, "background")}
    assert sec(bgs["claude-code:agent-ag1"].t1) == 30
    assert bgs["claude-code:agent-ag2"].detail["open"] is True
    assert sec(bgs["claude-code:agent-ag2"].t1) == 31  # open-ended to the session end
    (w,) = by_kind(s, "wait")
    assert w.name == "agent/subagent message"


def test_interrupted_tool_has_no_result(tmp_path):
    s = parse(
        tmp_path,
        [
            user(0, "go", entrypoint="cli"),
            asst(1, "m1", [tu("A", "Bash", command="hang")]),
            user(20, "[Request interrupted by user for tool use]"),
            asst(22, "m2", [txt()]),
        ],
    )
    (t,) = by_kind(s, "tool")
    assert (sec(t.t0), sec(t.t1)) == (1, 20) and t.detail == {"unpaired": True}
    assert not by_kind(s, "wait")


def test_unpaired_tool_at_session_end(tmp_path):
    s = parse(
        tmp_path,
        [user(0, "go", entrypoint="cli"), asst(1, "m1", [tu("A")]), asst(4, "m1", [txt()])],
    )
    (t,) = by_kind(s, "tool")
    assert sec(t.t1) == 4 and t.detail["unpaired"] is True


def test_wait_on_s_then_notification_then_unanswered(tmp_path):
    s = parse(
        tmp_path,
        [
            user(0, "go", entrypoint="cli"),
            asst(1, "m1", [txt()]),
            user(100, "next thing please"),
            asst(102, "m2", [txt()]),
            user(110, "<scheduled-task trigger>run</scheduled-task>"),
            asst(112, "m3", [txt()]),
            user(130, NOTIF, origin={"kind": "task-notification"}),  # no response follows
            user(400, "still there?"),
            asst(402, "m4", [txt()]),
        ],
    )
    waits = [(w.name, sec(w.t0), sec(w.t1)) for w in by_kind(s, "wait")]
    assert waits == [
        ("S message", 1, 100),
        ("scheduled", 102, 110),
        ("task notification", 112, 130),
        ("S message", 130, 400),
    ]


def test_messages_and_usage_untouched_by_spans(tmp_path):
    s = parse(tmp_path, [user(0, "hello", entrypoint="cli"), asst(1, "m1", [txt("yo")])])
    assert [m.text for m in s.msgs] == ["hello", "yo"]


def test_codex_spans(tmp_path):
    def cx(sec_, type_, payload):
        return rec(timestamp=T(sec_), type=type_, payload=payload)

    lines = [
        cx(0, "session_meta", {"id": "c1", "cwd": "/x", "source": "cli", "timestamp": T(0)}),
        cx(1, "event_msg", {"type": "task_started", "turn_id": "t1"}),
        cx(1.1, "turn_context", {"model": "gpt-x", "effort": "high"}),
        cx(1.2, "response_item", {"type": "message", "role": "user", "content": "do it"}),
        cx(
            4,
            "response_item",
            {"type": "custom_tool_call", "name": "exec", "call_id": "k1", "input": "ls"},
        ),
        cx(4.1, "token_usage_record", {"response_id": "r1", "usage": {"input_tokens": 5}}),
        cx(9, "response_item", {"type": "custom_tool_call_output", "call_id": "k1", "output": "x"}),
        cx(11, "response_item", {"type": "message", "role": "assistant", "content": "done"}),
        cx(11.1, "token_usage_record", {"response_id": "r2", "usage": {"input_tokens": 5}}),
        cx(12, "event_msg", {"type": "task_complete", "turn_id": "t1"}),
        cx(50, "event_msg", {"type": "task_started", "turn_id": "t2"}),
        cx(50.1, "response_item", {"type": "message", "role": "user", "content": "more"}),
        cx(
            52,
            "response_item",
            {"type": "function_call", "name": "shell", "call_id": "k2", "arguments": "{}"},
        ),
        cx(52.1, "token_usage_record", {"response_id": "r3", "usage": {"input_tokens": 5}}),
    ]
    p = tmp_path / "rollout-x-c1.jsonl"
    p.write_text("".join(lines))
    s = sources.parse_codex(str(p))
    assert s is not None
    assert [(sec(x.t0), sec(x.t1)) for x in by_kind(s, "inference")] == [
        (1.2, 4.1),
        (9, 11.1),
        (50.1, 52.1),
    ]
    tools = by_kind(s, "tool")
    assert [(x.name, sec(x.t0), sec(x.t1), bool(x.detail)) for x in tools] == [
        ("exec", 4, 9, False),
        ("shell", 52, 52.1, True),  # no output: closed at the session end, flagged
    ]
    (w,) = by_kind(s, "wait")
    assert (w.name, sec(w.t0), sec(w.t1)) == ("S message", 12, 50)
    assert len(s.usage) == 3  # usage extraction unchanged


# ---------------------------------------------------------------- exclusive classification


def S(t0, t1, kind, name=None, **detail):
    return util.TSpan(t0, t1, kind, name, detail, None)


def states(segs):
    return [(a, b, st, nm) for a, b, st, nm in segs]


def test_partition_priorities():
    spans = [
        S(0, 10, "inference", "m"),
        S(5, 30, "tool", "Bash"),
        S(8, 20, "tool", "Read"),  # later start: the earliest-started tool is reported
        S(12, 40, "tool", "Agent"),
        S(30, 90, "wait", "task notification"),
        S(35, 90, "background", "Bash"),
        S(90, 100, "wait", "S message"),
        S(100, 5000, "wait", "S message"),
        S(5000, 5001, "wait", "scheduled"),
    ]
    got = util.partition(spans, 0, 5100, long_wait=1800)
    assert states(got) == [
        (0, 10, "inference", "m"),
        (10, 30, "tool", "Bash"),
        (30, 40, "subagent", "Agent"),
        (40, 90, "wait_background", "task notification"),
        (90, 100, "wait_s_short", "S message"),
        (100, 5000, "wait_s_long", "S message"),
        (5000, 5001, "wait_other", "scheduled"),
        (5001, 5100, "gap", None),
    ]


def test_notification_wait_without_open_background_is_other():
    got = util.partition([S(0, 10, "wait", "task notification")], 0, 10)
    assert got[0][2] == "wait_other"


def test_async_agent_launch_is_a_tool_not_subagent():
    got = util.partition([S(0, 5, "tool", "Agent", bg=True)], 0, 5)
    assert got[0][2:] == ("tool", "Agent")


span_st = st.builds(
    lambda a, d, k, n, bg: S(a, a + d, k, n, **({"bg": True} if bg else {})),
    st.floats(0, 1000),
    st.floats(0, 500),
    st.sampled_from(["inference", "tool", "background", "wait"]),
    st.sampled_from(["Bash", "Agent", "Read", "S message", "task notification", "scheduled"]),
    st.booleans(),
)


@given(st.lists(span_st, max_size=25), st.floats(0, 1200), st.floats(0.001, 1200))
def test_partition_properties(spans, lo, length):
    hi = lo + length
    segs = util.partition(spans, lo, hi)
    assert segs and segs[0][0] == lo and segs[-1][1] == hi
    for (a, b, _s, _n), nxt in zip(segs, segs[1:] + [None], strict=True):
        assert b > a  # no negative or empty durations
        if nxt:
            assert nxt[0] == b  # contiguous, so no overlaps and no holes
    b, tools = util.buckets(segs)
    assert abs(sum(b.values()) - (hi - lo)) < 1e-6
    assert abs(sum(tools.values()) - b["tool"]) < 1e-6
    assert all(v >= 0 for v in b.values())
    # clipping to a sub-window never yields more than the window length
    mid_lo, mid_hi = lo + length * 0.25, lo + length * 0.75
    sub, _ = util.buckets(util.partition(spans, mid_lo, mid_hi))
    assert sum(sub.values()) <= (mid_hi - mid_lo) + 1e-6
    for k in util.STATES:
        assert sub[k] <= (mid_hi - mid_lo) + 1e-6


# ---------------------------------------------------------------- store + CLI


def _session(sid="claude-code:S1", parent=None):
    s = Session(sid, "claude-code", "anthropic", "cc-jsonl", sid.split(":")[1], "interactive")
    s.parent_sid = parent
    from tix.model import Msg, Span

    s.add(Msg(T(0), "user", "text", "hello", owner=True))
    s.add(Msg(T(100), "assistant", "text", "bye"))
    s.spans = [
        Span(T(0), T(20), "inference", "m1"),
        Span(T(20), T(60), "tool", "Bash", None, {"bg": True}),
        Span(T(20), T(70), "background", "Bash", None, {"task": "x"}),
        Span(T(60), T(100), "wait", "S message"),
    ]
    return s


def test_write_spans_idempotent(tmp_path):
    con = db.connect(tmp_path / "t.db")
    s = _session()
    write(con, s)
    first = con.execute("SELECT * FROM spans ORDER BY t0, t1, kind").fetchall()
    write(con, s)
    write(con, _session())
    again = con.execute("SELECT * FROM spans ORDER BY t0, t1, kind").fetchall()
    assert [tuple(r) for r in first] == [tuple(r) for r in again] and len(first) == 4
    assert {r["detail"] for r in first} == {None, '{"bg":true}', '{"task":"x"}'}
    db.drop_session(con, s.sid)
    assert con.execute("SELECT count(*) FROM spans").fetchone()[0] == 0


def test_old_store_upgrades_in_place(tmp_path):
    import sqlite3

    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE sessions(sid TEXT PRIMARY KEY)")
    c.commit()
    c.close()
    con = db.connect(p)  # applies SCHEMA: CREATE TABLE IF NOT EXISTS spans
    assert con.execute("SELECT count(*) FROM spans").fetchone()[0] == 0


def _util_args(extra):
    return ["util", "--since", T(-10), "--until", T(200), "--no-titles", *extra]


def test_util_cli(tmp_path, capsys):
    p = str(tmp_path / "t.db")
    con = db.connect(p)
    write(con, _session())
    write(con, _session("claude-code:agent-a1", "claude-code:S1"))
    con.commit()
    con.close()
    cli.main(["--db", p, *_util_args(["--json"])])
    rows = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert {r["sid"] for r in rows} == {"claude-code:S1", "claude-code:agent-a1"}
    for r in rows:
        assert abs(sum(r["seconds"].values()) - r["wall_s"]) < 1e-3
        assert r["seconds"]["inference"] == 20 and r["seconds"]["wait_s_short"] == 40
        assert r["seconds"]["tool"] == 40 and r["seconds"]["wait_background"] == 0
    cli.main(["--db", p, *_util_args([])])
    out = capsys.readouterr().out
    assert "util%" in out and "  agent-a1" in out  # subagent indented under its parent
    cli.main(["--db", p, *_util_args(["--by", "session", "--long-wait", "0.5"])])
    assert "S>0.5m%" in capsys.readouterr().out
    cli.main(["--db", p, "util", "--since", "2030-01-01", "--until", "2030-01-02"])
    assert "no spans between" in capsys.readouterr().err


def test_util_missing_spans_table(tmp_path, capsys):
    import sqlite3

    import pytest

    p = tmp_path / "nospans.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE sessions(sid TEXT)")
    c.commit()
    c.close()
    with pytest.raises(SystemExit) as e:
        cli.main(["--db", str(p), "util"])
    assert e.value.code == 2 and "--respan" in capsys.readouterr().err


def test_respan_reparses_live_logs(tmp_path, monkeypatch):
    from tix import ingest

    home = tmp_path / "home"
    proj = home / ".claude/projects/-p"
    proj.mkdir(parents=True)
    (proj / "S1.jsonl").write_text(
        user(0, "go", entrypoint="cli") + asst(2, "m1", [txt()]) + user(9, "again")
    )
    monkeypatch.setattr(sources, "HOME", home)
    monkeypatch.setattr(sources, "codex_titles", lambda: {})
    monkeypatch.setattr(ingest, "RAW", tmp_path / "raw")
    monkeypatch.setattr(ingest, "remap", lambda con, n=None: {})
    con = db.connect(tmp_path / "t.db")
    ingest.run(con, only={"claude-code"}, workers=1)
    assert con.execute("SELECT count(*) FROM spans").fetchone()[0] > 0
    con.execute("DELETE FROM spans")  # a store ingested before spans existed
    ingest.run(con, only={"claude-code"}, workers=1)  # unchanged file: nothing re-parsed
    assert con.execute("SELECT count(*) FROM spans").fetchone()[0] == 0
    ingest.run(con, workers=1, respan=True)
    assert con.execute("SELECT count(*) FROM spans").fetchone()[0] > 0


def req(sec_):
    return rec(type="api-request", sessionId="S1", timestamp=T(sec_))


def test_api_request_sets_inference_start_and_harness(tmp_path):
    s = parse(
        tmp_path,
        [
            user(0, "go", entrypoint="cli"),
            req(1.5),
            asst(3, "m1", [tu("A")]),
            user(5, [tr("A")]),
            req(5.2),
            asst(7, "m2", [txt()]),
            user(30, "again"),
            asst(32, "m3", [txt()]),  # no api-request record: trigger-based start, no harness
        ],
    )
    assert [(sec(x.t0), sec(x.t1)) for x in by_kind(s, "inference")] == [
        (1.5, 3),
        (5.2, 7),
        (30, 32),
    ]
    h = [(sec(x.t0), sec(x.t1), x.detail) for x in by_kind(s, "harness")]
    assert h == [(0, 1.5, {"trig": "S message"}), (5, 5.2, {"trig": "tool_result"})]
    segs = util.partition(
        [util.TSpan(sec(x.t0), sec(x.t1), x.kind, x.name, x.detail or {}) for x in s.spans], 0, 32
    )
    b, _ = util.buckets(segs)
    assert abs(b["harness"] - 1.7) < 1e-6 and b["gap"] < 1e-6


def test_reminder_only_does_not_end_wait(tmp_path):
    rem = "<system-reminder>Linked sessions now: x</system-reminder>"
    s = parse(
        tmp_path,
        [
            user(0, "go", entrypoint="cli"),
            asst(1, "m1", [txt()]),
            user(10, rem),
            user(20, rem),
            user(50, "back now"),
            asst(52, "m2", [txt()]),
        ],
    )
    assert [(w.name, sec(w.t0), sec(w.t1)) for w in by_kind(s, "wait")] == [("S message", 1, 50)]


def test_reminder_that_gets_a_response_still_ends_the_wait(tmp_path):
    rem = "<system-reminder>Linked sessions now: x</system-reminder>"
    s = parse(
        tmp_path,
        [
            user(0, "go", entrypoint="cli"),
            asst(1, "m1", [txt()]),
            user(10, rem),
            asst(12, "m2", [txt()]),
        ],
    )
    assert [(w.name, sec(w.t0), sec(w.t1)) for w in by_kind(s, "wait")] == [
        ("reminder-only", 1, 10)
    ]


def test_util_dash_when_mostly_idle():
    b = dict.fromkeys(util.STATES, 0.0)
    b["inference"] = 3.0
    b["wait_s_long"] = 97.0
    assert util.util_ratio(b, 100.0) is None
    assert util.util_ratio(b) == 1.0
    b["inference"], b["wait_s_long"] = 10.0, 90.0
    assert util.util_ratio(b, 100.0) == 1.0


def test_intervals_export(tmp_path, capsys):
    p = str(tmp_path / "t.db")
    con = db.connect(p)
    write(con, _session())
    write(con, _session("claude-code:agent-a1", "claude-code:S1"))
    con.commit()
    con.close()
    out = tmp_path / "iv.json"
    cli.main(["--db", p, *_util_args(["--intervals", str(out)])])
    doc = json.loads(out.read_text())
    assert doc["window"]["since_epoch"] < doc["window"]["until_epoch"]
    assert [t["sid"] for t in doc["threads"]] == ["claude-code:S1", "claude-code:agent-a1"]
    allowed = {*util.STATES, "wait_s"} - {"wait_s_short", "wait_s_long"}
    for t in doc["threads"]:
        assert t["service"] == "claude-code" and t["root"] == "claude-code:S1"
        iv = t["intervals"]
        assert iv[0][0] == t["t0"] and iv[-1][1] == t["t1"]
        for (a, b, state, nm), nxt in zip(iv, iv[1:] + [None], strict=True):
            assert b > a and state in allowed
            if nxt:
                assert nxt[0] == b and (nxt[2], nxt[3]) != (state, nm)  # contiguous and merged
    assert [x[2:] for x in doc["threads"][0]["intervals"]] == [
        ["inference", "m1"],
        ["tool", "Bash"],
        ["wait_s", "S message"],
    ]


# ---------------------------------------------------------------- Perfetto trace

from tix import trace  # noqa: E402


def _thread(sid, parent, root, spans, lo, hi, long_wait=1800):
    segs = util.partition(spans, lo, hi, long_wait)
    b, tools = util.buckets(segs)
    return {
        "sid": sid,
        "parent": parent,
        "root": root,
        "kind": "interactive",
        "project": None,
        "title": "t",
        "t0": lo,
        "wall": hi - lo,
        "b": b,
        "tools": tools,
        "segs": segs,
        "spans": spans,
    }


def _ts(kind, a, d, name, ref=None, **detail):
    return util.TSpan(a, a + d, kind, name, detail, None, ref)


def _check_trace(events):
    first_non_meta = next((i for i, e in enumerate(events) if e["ph"] != "M"), len(events))
    assert all(e["ph"] == "M" for e in events[:first_non_meta])
    assert all(e["ph"] != "M" for e in events[first_non_meta:])
    rest = events[first_non_meta:]
    assert [e["ts"] for e in rest] == sorted(e["ts"] for e in rest)
    lanes = {}
    for e in events:
        if e["ph"] == "X":
            assert e["dur"] >= 1 and e["ts"] >= 0
            lanes.setdefault((e["pid"], e["tid"]), []).append(e)
    for xs in lanes.values():
        xs.sort(key=lambda e: (e["ts"], -e["dur"]))
        stack = []
        for e in xs:
            end = e["ts"] + e["dur"]
            while stack and stack[-1] <= e["ts"]:
                stack.pop()
            assert not stack or end <= stack[-1], "partial overlap on one lane"
            stack.append(end)
    flows = {}
    for e in events:
        if e["ph"] in ("s", "f"):
            flows.setdefault(e["id"], {})[e["ph"]] = e
            xs = lanes.get((e["pid"], e["tid"]), [])
            assert any(x["ts"] <= e["ts"] <= x["ts"] + x["dur"] for x in xs)
    assert all(set(f) == {"s", "f"} for f in flows.values())
    json.dumps(events)
    return lanes, flows


def test_trace_parallel_tools_get_overflow_lanes_and_flow():
    parent_spans = [
        _ts("inference", 0, 2, "m1"),
        _ts("tool", 1.5, 6, "Bash"),
        _ts("tool", 1.6, 3, "Read"),  # partially overlaps the Bash slice: its own lane
        _ts("tool", 2, 9, "Agent", "claude-code:agent-c1"),
        _ts("background", 3, 20, "Agent", "claude-code:agent-c1", open=True),
        _ts("wait", 12, 3, "S message"),
    ]
    child_spans = [_ts("inference", 3, 4, "m2"), _ts("tool", 7, 1, "Bash")]
    ts = [
        _thread("claude-code:P", None, "claude-code:P", parent_spans, 0, 15),
        _thread("claude-code:agent-c1", "claude-code:P", "claude-code:P", child_spans, 3, 8),
    ]
    ev = trace.build(ts, 0, 100)
    lanes, flows = _check_trace(ev)
    names = {(e["pid"], e["tid"]): e["args"]["name"] for e in ev if e["name"] == "thread_name"}
    assert any("∥2" in n for n in names.values()) and any(n.endswith(" bg") for n in names.values())
    assert [n.split()[0] for n in names.values()][:2] == ["P", "P"]  # parent lanes, then the child
    assert len(flows) == 1
    f = next(iter(flows.values()))
    assert f["f"]["bp"] == "e" and names[(f["f"]["pid"], f["f"]["tid"])].startswith("agent-c1")
    cats = {e["cat"] for e in ev if e["ph"] == "X"}
    assert {"inference", "tool", "wait_s", "background"} <= cats
    counters = [e for e in ev if e["ph"] == "C"]
    assert counters and all(set(c["args"]) == {"inference", "tools"} for c in counters)
    assert all(a["args"] != b["args"] for a, b in zip(counters, counters[1:], strict=False))


def test_trace_refuses_too_big(tmp_path, capsys):
    ts = [
        _thread(
            "claude-code:P",
            None,
            "claude-code:P",
            [_ts("tool", i, 1, "Bash") for i in range(20)],
            0,
            30,
        )
    ]
    import pytest

    with pytest.raises(trace.TooBig):
        trace.build(ts, 0, 30, max_events=10)


trace_span = st.builds(
    lambda a, d, k, n, ref: _ts(k, a, d, n, ref),
    st.floats(0, 100),
    st.floats(0, 40),
    st.sampled_from(["inference", "tool", "background", "wait", "harness"]),
    st.sampled_from(["Bash", "Agent", "Read", "S message", "task notification", "m1"]),
    st.sampled_from([None, "claude-code:agent-c1", "claude-code:agent-c2", "claude-code:agent-zz"]),
)


@given(
    st.lists(trace_span, max_size=25),
    st.lists(trace_span, max_size=10),
    st.lists(trace_span, max_size=10),
)
def test_trace_properties(p_spans, c1, c2):
    ts = [
        _thread("claude-code:P", None, "claude-code:P", p_spans, 0, 150),
        _thread("claude-code:agent-c1", "claude-code:P", "claude-code:P", c1, 5, 140),
        _thread("claude-code:agent-c2", "claude-code:P", "claude-code:P", c2, 10, 120),
    ]
    ev = trace.build(ts, 0, 200)
    _check_trace(ev)


def test_trace_cli_writes_valid_file(tmp_path, capsys):
    p = str(tmp_path / "t.db")
    con = db.connect(p)
    write(con, _session())
    con.commit()
    con.close()
    out = tmp_path / "tr.json"
    cli.main(["--db", p, *_util_args(["--trace", str(out)])])
    doc = json.loads(out.read_text())
    _check_trace(doc["traceEvents"])
    assert doc["traceEvents"][0]["name"] == "process_name"
    assert (
        doc["traceEvents"][0]["args"]["name"].startswith("S1 ")
        or "S1" in doc["traceEvents"][0]["args"]["name"]
    )
    import pytest

    with pytest.raises(SystemExit) as e:
        cli.main(["--db", p, *_util_args(["--trace", str(out), "--trace-max-events", "3"])])
    assert e.value.code == 2 and "narrow it" in capsys.readouterr().err
