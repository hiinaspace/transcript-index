import json

from tix import db, sources
from tix.model import Msg, Session, write


def test_chatgpt_walks_current_branch_only():
    conv = {
        "current_node": "c2",
        "mapping": {
            "root": {"parent": None, "message": None},
            "u1": {"parent": "root", "message": {"author": {"role": "user"}}},
            "c1": {"parent": "u1", "message": {"author": {"role": "assistant"}}},  # old retry
            "c2": {"parent": "u1", "message": {"author": {"role": "assistant"}}},
        },
    }
    nodes = sources.chatgpt_current_branch(conv)
    assert [id(n) for n in nodes] == [id(conv["mapping"][k]) for k in ("root", "u1", "c2")]


def _line(**d):
    return json.dumps(d) + "\n"


def test_claude_code_usage_dedup_and_owner(tmp_path):
    usage = {"input_tokens": 3, "cache_read_input_tokens": 100, "output_tokens": 50}
    msg = {"id": "msg_1", "model": "claude-opus-5-5", "usage": usage}
    lines = [
        _line(
            type="user",
            sessionId="S1",
            cwd="/home/s/org",
            entrypoint="cli",
            timestamp="2026-11-01T00:00:00Z",
            message={"content": "find the pgrep thing"},
        ),
        _line(
            type="assistant",
            sessionId="S1",
            timestamp="2026-11-01T00:00:01Z",
            effort="high",
            message={**msg, "content": [{"type": "text", "text": "ok"}]},
        ),
        _line(
            type="assistant",
            sessionId="S1",
            timestamp="2026-11-01T00:00:02Z",
            effort="high",
            message={
                **msg,
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {"command": "cat /home/s/org/x.md"},
                    }
                ],
            },
        ),
        _line(
            type="user",
            sessionId="S1",
            timestamp="2026-11-01T00:00:03Z",
            message={"content": "<system-reminder>injected</system-reminder>"},
        ),
    ]
    p = tmp_path / "S1.jsonl"
    p.write_text("".join(lines))
    s = sources.parse_claude_code(str(p))
    assert s is not None
    assert list(s.usage) == ["anthropic:msg_1"]  # two streamed lines, one response
    assert s.usage["anthropic:msg_1"].effort == "high"
    assert [m.text for m in s.msgs if m.owner] == ["find the pgrep thing"]
    assert s.paths["/home/s/org/x.md"] == 1


def test_export_append_only(tmp_path):
    con = db.connect(tmp_path / "t.db")
    long = Session("chatgpt:a", "chatgpt", "openai", "chatgpt-export", "a", "web")
    for i in range(3):
        long.add(Msg(f"2026-01-0{i + 1}", "user", "text", f"m{i}", owner=True))
    assert write(con, long, append_only=True) == "new"
    short = Session("chatgpt:a", "chatgpt", "openai", "chatgpt-export", "a", "web")
    short.add(Msg("2026-01-01", "user", "text", "m0"))
    assert write(con, short, append_only=True) == "kept"
    assert con.execute("SELECT count(*) FROM messages").fetchone()[0] == 3
    hits = con.execute("SELECT count(*) FROM fts WHERE fts MATCH 'm1'").fetchone()[0]
    assert hits == 1


def test_pricing_and_turn_kind():
    from tix import pricing
    from tix.wake import turn_kind

    # 1M of each token class on Opus: 5 + 25 + 0.5 + 6.25
    c = pricing.cost("claude-opus-5-5", 1_000_000, 1_000_000, 1_000_000, 1_000_000)
    assert c is not None and abs(c - 36.75) < 1e-9
    assert pricing.cost("gpt-6.1-sol", 1, 1, 1, 1) is None
    assert turn_kind("hello") == "S message"
    assert turn_kind("<task-notification>x</task-notification>") == "task notification"
    assert turn_kind("   ") is None
    assert turn_kind("x", compact=True) == "compaction"


def test_parse_reset():
    import datetime as dt

    from tix.quota import parse_reset

    d = parse_reset("Nov 11, 1:59am (America/Denver)", dt.datetime(2026, 11, 7, tzinfo=dt.UTC))
    assert d == dt.datetime(2026, 11, 11, 8, 59, tzinfo=dt.UTC)


def test_search_ladder_tiers(tmp_path):
    from tix import cli

    con = db.connect(tmp_path / "t.db")
    con.row_factory = __import__("sqlite3").Row
    rows = [
        ("x:phrase", "notes", "we rebuilt the mech viewer toggle today"),
        ("x:all", "notes", "the toggle in the viewer, for the mech"),
        ("x:any", "notes", "a viewer for something else"),
        ("x:title", "Mech viewer toggle", "unrelated body text"),
        ("x:none", "notes", "nothing relevant"),
    ]
    for i, (sid, title, text) in enumerate(rows):
        con.execute(
            "INSERT INTO sessions(sid, service, vendor, source, title, started) VALUES (?,?,?,?,?,?)",
            (sid, "x", "other", "test", title, f"2026-01-0{i + 1}"),
        )
        con.execute(
            "INSERT INTO messages(sid, seq, role, kind, text) VALUES (?,?,?,?,?)",
            (sid, 0, "user", "text", text),
        )
    con.commit()
    got = {
        d["r"]["sid"]: d["tier"]
        for d in cli.search_sessions(con, "mech viewer toggle", "ladder", [], [], 2000, 20)
    }
    assert got == {
        "x:title": "title",
        "x:phrase": "phrase",
        "x:all": "all-words",
        "x:any": "any-word",
    }
    order = [
        d["r"]["sid"]
        for d in cli.search_sessions(con, "mech viewer toggle", "ladder", [], [], 2000, 20)
    ]
    assert order == ["x:title", "x:phrase", "x:all", "x:any"]
    exact = [
        d["r"]["sid"]
        for d in cli.search_sessions(con, "mech viewer toggle", "phrase", [], [], 2000, 20)
    ]
    assert exact == ["x:title", "x:phrase"]
    # stops descending once n sessions are found
    assert len(cli.search_sessions(con, "mech viewer toggle", "ladder", [], [], 2000, 2)) == 2
