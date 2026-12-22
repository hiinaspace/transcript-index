import json
from pathlib import Path

from tix import db, find, sources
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


HOME = str(Path.home()).rstrip("/")


def _line(**d):
    return json.dumps(d) + "\n"


def test_claude_code_usage_dedup_and_owner(tmp_path):
    usage = {"input_tokens": 3, "cache_read_input_tokens": 100, "output_tokens": 50}
    msg = {"id": "msg_1", "model": "claude-opus-5-5", "usage": usage}
    lines = [
        _line(
            type="user",
            sessionId="S1",
            cwd=f"{HOME}/notes",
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
                        "input": {"command": f"cat {HOME}/notes/x.md"},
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
    assert s.paths[f"{HOME}/notes/x.md"] == 1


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


def test_search_modes(tmp_path, capsys):
    from tix import cli

    con = db.connect(tmp_path / "t.db")
    con.row_factory = __import__("sqlite3").Row
    rows = [
        ("x:phrase", "notes", "we rebuilt the mech viewer toggle today", 1),
        ("x:all", "notes", "the toggle in the viewer, for the mech", 0),
        ("x:any", "notes", "a viewer for something else", 0),
        ("x:title", "Mech viewer toggle", "unrelated body text", 0),
        ("x:loose", "Blueprint viewer_toggle mechanism", "unrelated body text", 0),
        ("x:none", "notes", "nothing relevant", 0),
    ]
    for i, (sid, title, text, owner) in enumerate(rows):
        con.execute(
            "INSERT INTO sessions(sid, service, vendor, source, title, started) VALUES (?,?,?,?,?,?)",
            (sid, "x", "other", "test", title, f"2026-01-0{i + 1}"),
        )
        for seq, body in enumerate(["before", text, "after"]):
            con.execute(
                "INSERT INTO messages(sid, seq, role, kind, text, owner, ts) VALUES (?,?,?,?,?,?,?)",
                (sid, seq, "user", "text", body, owner, f"2026-01-0{i + 1}T00:0{seq}"),
            )
    con.commit()

    def sids(mode, where=(), args=()):
        return [
            d["r"]["sid"]
            for d in find.search_sessions(
                con, "mech viewer toggle", mode, list(where), list(args), 2000
            )
        ]

    assert set(sids("any-word")) == {"x:phrase", "x:all", "x:any"}
    assert sids("any-word")[0] in ("x:phrase", "x:all")  # all three words outrank one
    assert set(sids("all-words")) == {"x:phrase", "x:all"}
    assert sids("phrase") == ["x:phrase"]  # --exact is message-only: no title rows
    assert sids("any-word", ["m.owner = 1"]) == ["x:phrase"]
    assert sids("raw") == ["x:phrase", "x:all"] or set(sids("raw")) == {"x:phrase", "x:all"}
    hit = find.search_sessions(con, "mech viewer toggle", "phrase", [], [], 2000)[0]
    assert hit["r"]["seq"] == 1
    # titles: contiguous phrase only, `_` is literal, never a session already shown
    assert [r["sid"] for r in find.title_matches(con, "mech viewer toggle", [], [], set())] == [
        "x:title"
    ]
    assert find.title_matches(con, "mech viewer toggle", [], [], {"x:title"}) == []
    con.close()

    dbp = str(tmp_path / "t.db")
    cli.main(["--db", dbp, "search", "mech viewer toggle", "--owner"])
    out = capsys.readouterr().out
    assert "x:phrase 1" in out and "x:title" not in out  # no title rows under a message filter
    cli.main(["--db", dbp, "search", "mech viewer toggle"])
    assert "x:title" in capsys.readouterr().out
    cli.main(["--db", dbp, "context", "x:phrase", "1", "-B", "1", "-A", "1"])
    out = capsys.readouterr().out
    assert "before" in out and ">> [1]" in out and "after" in out
    cli.main(["--db", dbp, "context", "x:phrase", "1", "--chars", "5", "--jsonl"])
    assert all(len(json.loads(x)["text"]) <= 5 for x in capsys.readouterr().out.splitlines())
    assert find.plain("a\x1b[2Jb\nc") == "a\\x1b[2Jb\nc"
    import pytest

    with pytest.raises(SystemExit):
        cli.main(["--db", dbp, "search", "mech", "--project", "p", "--recent"])
    with pytest.raises(SystemExit):
        cli.main(["--db", dbp, "context", "x:phrase", "9"])


def test_claude_code_remote_control_keeps_stamped_owner(tmp_path):
    # Remote Control runs under an SDK entrypoint; only messages stamped origin=human are S's.
    lines = [
        _line(
            type="user",
            sessionId="R1",
            cwd=f"{HOME}/notes",
            entrypoint="sdk-cli",
            timestamp="2026-12-01T00:00:00Z",
            origin={"kind": "human"},
            message={"content": "typed from the phone"},
        ),
        _line(
            type="user",
            sessionId="R1",
            cwd=f"{HOME}/notes",
            entrypoint="sdk-cli",
            timestamp="2026-12-01T00:00:05Z",
            message={"content": "programmatic follow-up"},
        ),
    ]
    p = tmp_path / "R1.jsonl"
    p.write_text("\n".join(lines))
    s = sources.parse_claude_code(str(p))
    assert s is not None
    assert s.kind == "remote-control"
    assert [m.text for m in s.msgs if m.owner] == ["typed from the phone"]
    p2 = tmp_path / "R2.jsonl"
    p2.write_text(lines[1].replace("R1", "R2"))
    s2 = sources.parse_claude_code(str(p2))
    assert s2 is not None
    assert s2.kind == "sdk" and not any(m.owner for m in s2.msgs)


def _desktop(sid, **kw):
    return _line(
        **{
            "type": "user",
            "sessionId": sid,
            "cwd": f"{HOME}/notes",
            "entrypoint": "claude-desktop",
            "timestamp": "2026-12-01T00:00:00Z",
            **kw,
        }
    )


def test_headless_child_of_desktop_session_is_not_owner(tmp_path):
    # `claude -p` run by a desktop session inherits its entrypoint; only the origin stamp differs.
    p = tmp_path / "H1.jsonl"
    p.write_text(_desktop("H1", message={"content": "Classify these posts"}))
    s = sources.parse_claude_code(str(p))
    assert s is not None
    assert s.kind == "sdk" and not any(m.owner for m in s.msgs)


def test_desktop_session_keeps_stamped_queued_and_answered(tmp_path):
    asked = f'{sources.ASKED[0]} "Which?"="The first". You can now continue.'
    lines = [
        _desktop("D1", origin={"kind": "human"}, message={"content": "typed at the desk"}),
        _line(
            type="attachment",
            timestamp="2026-12-01T00:00:01Z",
            attachment={
                "type": "queued_command",
                "commandMode": "prompt",
                "origin": {"kind": "human"},
                "prompt": "typed mid-turn",
            },
        ),
        _desktop("D1", message={"content": [{"type": "tool_result", "content": asked}]}),
        _desktop("D1", message={"content": "injected by a program"}),
    ]
    p = tmp_path / "D1.jsonl"
    p.write_text("\n".join(lines))
    s = sources.parse_claude_code(str(p))
    assert s is not None
    assert s.kind == "interactive"
    got = [m.text for m in s.msgs if m.owner]
    assert got[:2] == ["typed at the desk", "typed mid-turn"]
    assert "injected by a program" not in got and len(got) == 3
