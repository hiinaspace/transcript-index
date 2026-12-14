import json

import pytest

from tix import sources
from tix.spans import AgySpans

UUID = "11111111-2222-3333-4444-555555555555"
PARENT = "99999999-8888-7777-6666-555555555555"


@pytest.fixture(autouse=True)
def _no_host_meta(monkeypatch):
    monkeypatch.setattr(sources, "_agy_meta_cache", {})
    monkeypatch.setattr(sources, "_agy_hist_cache", (set(), []))


def _write(tmp_path, recs, app="antigravity", uuid=UUID):
    d = tmp_path / app / "brain" / uuid / ".system_generated" / "logs"
    d.mkdir(parents=True)
    p = d / "transcript_full.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in recs) + "not json\n")
    return str(p)


def _req(i, ts, text):
    return {
        "step_index": i,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": ts,
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: x\n</ADDITIONAL_METADATA>",
    }


def _plan(i, ts, calls=(), text=None, out=100, model="claude-opus-5-5-medium"):
    r = {
        "step_index": i,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": ts,
        "model": model,
        "input_tokens": 10,
        "cache_read_tokens": 1000,
        "output_tokens": out,
    }
    if calls:
        r["tool_calls"] = [{"name": n, "args": a} for n, a in calls]
    if text:
        r["content"] = text
    return r


def _tool(i, ts, body, t0=None, t1=None, status="DONE"):
    head = f"Created At: {t0}\nCompleted At: {t1}\n" * 2 if t0 else ""
    return {
        "step_index": i,
        "source": "MODEL",
        "type": "GENERIC",
        "status": status,
        "created_at": ts,
        "content": head + body,
    }


def _sysmsg(i, ts, sender, body):
    return {
        "step_index": i,
        "source": "SYSTEM",
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "created_at": ts,
        "content": "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
        f"<SYSTEM_MESSAGE>\n[Message] timestamp={ts} sender={sender} priority=HIGH content={body}\n</SYSTEM_MESSAGE>",
    }


def test_app_session_messages_usage_and_owner(tmp_path):
    p = _write(
        tmp_path,
        [
            _req(0, "2026-12-09T08:00:00Z", "find the pgrep thing"),
            _plan(
                1,
                "2026-12-09T08:00:00Z",
                [("run_command", {"CommandLine": "ls"}), ("ask_question", {})],
            ),
            _tool(
                2,
                "2026-12-09T08:00:03Z",
                "file-a\n",
                "2026-12-09T01:00:03-07:00",
                "2026-12-09T01:00:05-07:00",
            ),
            _tool(3, "2026-12-09T08:00:05Z", "A1: (Recommended) Option one\nA2: my own note"),
            _plan(4, "2026-12-09T08:00:30Z", text="done", out=120),
            _req(5, "2026-12-09T08:10:00Z", "thanks"),
        ],
    )
    s = sources.parse_antigravity(p)
    assert s is not None
    assert s.sid == f"antigravity:{UUID}" and s.service == "antigravity" and s.kind == "interactive"
    owned = [m.text for m in s.msgs if m.owner]
    assert owned == ["find the pgrep thing", "(Recommended) Option one\nmy own note", "thanks"]
    results = [m.text for m in s.msgs if m.kind == "tool_result"]
    assert results[0] == "file-a\n"  # timing lines stripped
    assert [m.text.split()[0] for m in s.msgs if m.kind == "tool_use"] == [
        "run_command",
        "ask_question",
    ]
    assert set(s.usage) == {f"antigravity:{UUID}:1", f"antigravity:{UUID}:4"}
    u = s.usage[f"antigravity:{UUID}:1"]
    assert (u.input, u.cache_read, u.output, u.effort, u.turn_kind) == (
        10,
        1000,
        100,
        "medium",
        "S message",
    )


def test_spans_inference_tool_estimate_wait():
    sp = AgySpans(interactive=True)
    recs = [
        _req(0, "2026-12-09T08:00:00Z", "go"),
        _plan(1, "2026-12-09T08:00:00Z", [("run_command", {})]),
        _tool(
            2,
            "2026-12-09T08:00:03Z",
            "ok",
            "2026-12-09T01:00:03-07:00",
            "2026-12-09T01:00:09-07:00",
        ),
        _plan(3, "2026-12-09T08:00:09Z", text="done", out=120),
        _req(4, "2026-12-09T08:10:00Z", "more"),
    ]
    for r in recs:
        sp.feed(r, sources._iso(r["created_at"]))
    got = sorted((x.kind, x.t0[11:19], x.t1[11:19], x.name, bool(x.detail)) for x in sp.finish())
    assert got == [
        ("inference", "08:00:00", "08:00:03", "claude-opus-5-5-medium", False),
        ("inference", "08:00:09", "08:00:13", "claude-opus-5-5-medium", True),  # 2 s + 120/60
        ("tool", "08:00:03", "08:00:09", "run_command", False),
        ("wait", "08:00:13", "08:10:00", "S message", False),
    ]


def test_background_task_and_subagent_ref():
    child = "abcdefab-0000-0000-0000-000000000000"
    sp = AgySpans(interactive=True)
    recs = [
        _plan(1, "2026-12-09T08:00:00Z", [("run_command", {}), ("invoke_subagent", {})]),
        _tool(
            2,
            "2026-12-09T08:00:01Z",
            f"Tool is running as a background task with task id: {UUID}/task-2\n",
            status="RUNNING",
        ),
        _tool(
            3,
            "2026-12-09T08:00:02Z",
            f'Created the following subagent:\n{{\n  "conversationId":  "{child}"\n}}',
        ),
        _plan(4, "2026-12-09T08:00:03Z", text="waiting", out=0),
        _sysmsg(5, "2026-12-09T08:05:00Z", f"{UUID}/task-2", "finished"),
    ]
    for r in recs:
        sp.feed(r, sources._iso(r["created_at"]))
    spans = sp.finish()
    bg = [x for x in spans if x.kind == "background"]
    assert [(x.t0[11:19], x.t1[11:19], x.detail) for x in bg] == [("08:00:01", "08:05:00", None)]
    assert [x.ref for x in spans if x.name == "invoke_subagent"] == [f"antigravity:{child}"]
    assert [x.name for x in spans if x.kind == "wait"] == ["task notification"]


def test_subagent_from_first_message_gets_parent_and_title(tmp_path):
    p = _write(
        tmp_path,
        [
            _sysmsg(
                0, "2026-12-09T08:00:00Z", PARENT, "You are a visual auditor. Check the sheet."
            ),
            _plan(1, "2026-12-09T08:00:01Z", text="looks fine"),
        ],
    )
    s = sources.parse_antigravity(p)
    assert s is not None
    assert s.kind == "subagent" and s.parent_sid == f"antigravity:{PARENT}"
    assert s.title and s.title.startswith("You are a visual auditor.")
    assert not any(m.owner for m in s.msgs)
    assert s.msgs[0].role == "system" and s.msgs[0].text.startswith("[Message]")


def test_cli_exec_vs_interactive_and_nudge(tmp_path, monkeypatch):
    other = "22222222-2222-3333-4444-555555555555"
    recs = [
        _req(0, "2026-12-09T08:00:00Z", "grade these two replies"),
        _plan(1, "2026-12-09T08:00:01Z", text="A"),
        _req(
            2,
            "2026-12-09T08:00:02Z",
            "You did not call any tools. You should continue calling tools",
        ),
    ]
    p1 = _write(tmp_path, recs, app="antigravity-cli")
    p2 = _write(
        tmp_path, [_req(0, "2026-12-09T08:00:00Z", "what is the quota?")], "antigravity-cli", other
    )
    monkeypatch.setattr(sources, "_agy_hist_cache", (set(), [("what is the quota?", 1796803210.0)]))
    s1, s2 = sources.parse_antigravity(p1), sources.parse_antigravity(p2)
    assert s1 is not None and s2 is not None
    assert (s1.service, s1.kind) == ("antigravity-cli", "exec")
    assert not any(m.owner for m in s1.msgs)
    assert s2.kind == "interactive" and [m.text for m in s2.msgs if m.owner] == [
        "what is the quota?"
    ]
    # Tagged history rows match by id; the nudge never counts as S even then.
    monkeypatch.setattr(sources, "_agy_hist_cache", ({UUID}, []))
    s1 = sources.parse_antigravity(p1)
    assert s1 is not None
    assert s1.kind == "interactive"
    assert [m.text for m in s1.msgs if m.owner] == ["grade these two replies"]
