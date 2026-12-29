"""The leak sensor. Every secret here is made up at run time; none is a real key."""

import base64
import json
import os
import secrets
import shutil
import sqlite3
import string
import sys

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tix import cli, db, ingest, leaks, mask, sources
from tix.model import Msg, Session, write

needs_gitleaks = pytest.mark.skipif(not shutil.which("gitleaks"), reason="gitleaks not installed")
OLD, NEW = "2026-01-01T00:00:00.000Z", "2099-01-01T00:00:00.000Z"
B64 = string.ascii_letters + string.digits + "+/"


def _pat():
    return "ghp" + "_" + "".join(secrets.choice(string.ascii_letters) for _ in range(36))


def _pem(chars=1200, body=None):
    body = body or "".join(secrets.choice(B64) for _ in range(chars))
    rows = "\n".join(body[i : i + 64] for i in range(0, len(body), 64))
    return f"-----BEGIN RSA {'PRIVATE'} KEY-----\n{rows}\n-----END RSA {'PRIVATE'} KEY-----"


def _session(sid, *texts, ts=NEW, host="hosta"):
    s = Session(sid, "x", "v", "t", sid, "interactive", host=host)
    for t in texts:
        s.add(Msg(ts, "tool", "tool_result", t))
    return s


@pytest.fixture
def sender(tmp_path, monkeypatch):
    """An alert command that appends its arguments to a file, or fails while `fail` exists."""
    out, fail, script = tmp_path / "sent.jsonl", tmp_path / "fail", tmp_path / "send.py"
    script.write_text(
        "import json, os, sys\n"
        f"if os.path.exists({str(fail)!r}): sys.exit(3)\n"
        f"open({str(out)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
    )
    monkeypatch.setenv("TIX_LEAK_ALERT", f"{sys.executable} {script} {{key}} {{text}}")

    class Sender:
        failing = fail

        def __call__(self):
            return [json.loads(x) for x in out.read_text().splitlines()] if out.exists() else []

    return Sender()


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A home with one Claude Code log, ingested by the real ingest.run."""
    monkeypatch.setattr(sources, "HOME", tmp_path)
    monkeypatch.setattr(ingest, "remap", lambda *a, **k: {})  # needs the owner's project notes
    monkeypatch.setattr(sources, "homes", lambda: [tmp_path])
    d = tmp_path / ".claude/projects/p"
    d.mkdir(parents=True)

    class Box:
        index = tmp_path / "t.db"
        ledger = tmp_path / "leaks.db"

        def log(self, sid, *records):
            rows = []
            for r in records:
                if isinstance(r, tuple):
                    ts, text = r
                    result = {"type": "tool_result", "tool_use_id": "t", "content": text}
                    r = {"type": "user", "timestamp": ts, "message": {"content": [result]}}
                rows.append(json.dumps({"sessionId": sid, **r}))
            (d / f"{sid}.jsonl").write_text("\n".join(rows) + "\n")

        def ingest(self):
            con = db.connect(self.index)
            ingest.run(con, only={"claude-code"}, workers=1)
            con.close()

        def rows(self):
            return leaks.Ledger(self.ledger).rows(everything=True)

    return Box()


@needs_gitleaks
def test_no_secret_text_reaches_the_ledger_or_the_alert(box, sender, tmp_path, capfd):
    pat, key = _pat(), _pem()
    wrapped = base64.b64encode(_pem().encode()).decode()
    box.ingest()
    box.log(
        "s1",
        (NEW, f"token {pat} ok"),
        (NEW, f"cat k\n{key}"),
        (NEW, json.dumps({"k": key})),
        (NEW, f"key: {wrapped}"),
        (NEW, f"cut off\n{key[:900]}"),
    )
    box.ingest()
    assert {r["rule"] for r in box.rows()} >= {"github-pat", "private-key"}
    (args,) = sender()
    assert "claude-code:s1" in args[1] and "github-pat" in args[1]
    captured = capfd.readouterr()
    places = [args[0], args[1], captured.out, captured.err]
    places += [p.read_bytes().decode("latin-1") for p in tmp_path.glob("leaks.db*")]
    places += [p.read_bytes().decode("latin-1") for p in tmp_path.glob("t.db*")]
    body = key.replace("\n", "")
    armor = body.replace(body[31:-29], "")  # the BEGIN and END lines are not secret
    for secret in (pat, body, wrapped):
        for i in range(len(secret) - 11):
            piece = secret[i : i + 12]
            if piece in armor:
                continue
            assert not any(piece in p for p in places), "a piece of a secret got out"


@needs_gitleaks
def test_old_messages_are_recorded_quietly_and_a_new_copy_alerts(box, sender):
    pat = _pat()
    box.log("s1", (OLD, f"token {pat}"))
    box.ingest()
    (r,) = box.rows()
    assert (r["rule"], r["alert"], r["status"]) == ("github-pat", "none", "open")
    assert sender() == []
    box.log("s1", (OLD, f"token {pat}"), (OLD, "more"))
    box.ingest()
    assert sender() == []  # re-reading the log is not news
    box.log("s2", (NEW, f"token {pat}"))
    box.ingest()
    (r,) = box.rows()
    assert (r["alert"], r["sid"], r["sessions"]) == ("sent", "claude-code:s2", 2)
    assert len(sender()) == 1


@needs_gitleaks
def test_one_secret_alerts_once_and_done_keeps_it_quiet(box, sender, capsys):
    a, b = _pat(), _pat()
    box.ingest()
    box.log("s1", (NEW, f"token {a}"))
    box.ingest()
    box.log("s1", (NEW, f"token {a}"), (NEW, f"again {a}"))
    box.log("s2", (NEW, f"token {a}"))
    box.ingest()
    assert len(sender()) == 1
    (r,) = box.rows()
    cli.main(["--db", str(box.index), "leaks", "done", r["id"][:8]])
    box.log("s3", (NEW, f"token {a}"))
    box.log("s4", (NEW, f"token {b}"))
    box.ingest()
    assert len(sender()) == 2 and "claude-code:s4" in sender()[1][1]
    capsys.readouterr()
    cli.main(["--db", str(box.index), "leaks"])
    out = capsys.readouterr().out
    assert "claude-code:s4" in out and "claude-code:s3" not in out
    assert "claude-code:s1" not in out  # done


@needs_gitleaks
def test_failed_alert_stays_due_and_ingest_goes_on(box, sender):
    box.ingest()
    sender.failing.touch()
    box.log("s1", (NEW, f"token {_pat()}"))
    box.ingest()
    assert [r["alert"] for r in box.rows()] == ["due"]
    con = sqlite3.connect(box.index)
    assert con.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
    sender.failing.unlink()
    box.ingest()
    assert len(sender()) == 1 and [r["alert"] for r in box.rows()] == ["sent"]


@needs_gitleaks
def test_alert_goes_out_when_a_later_step_fails(box, sender, monkeypatch):
    def broken(*a, **k):
        raise OSError("mapping failed")

    box.ingest()
    box.log("s1", (NEW, f"token {_pat()}"))
    monkeypatch.setattr(ingest, "remap", broken)
    with pytest.raises(OSError, match="mapping failed"):
        box.ingest()
    assert len(sender()) == 1


@needs_gitleaks
def test_without_a_command_alerts_are_held_and_not_sent_later(box, monkeypatch, sender):
    command = os.environ["TIX_LEAK_ALERT"]
    monkeypatch.delenv("TIX_LEAK_ALERT")
    box.ingest()
    box.log("s1", (NEW, f"token {_pat()}"))
    box.ingest()
    assert [r["alert"] for r in box.rows()] == ["held"]
    monkeypatch.setenv("TIX_LEAK_ALERT", command)
    box.ingest()
    assert sender() == []


def _hook_error(content, event="PostToolUse", ts=NEW):
    a = {"type": "hook_error_during_execution", "content": content, "toolUseID": "t"}
    return {
        "type": "attachment",
        "timestamp": ts,
        "attachment": {**a, "hookEvent": event, "hookName": f"{event}:Bash"},
    }


@needs_gitleaks
def test_an_ignored_redaction_alerts_once_a_session_without_its_text(box, sender):
    pat = _pat()
    box.ingest()
    bad = _hook_error(f"does not match; using original output. received {pat}")
    box.log("s1", (NEW, "x"), bad, bad, _hook_error("other", "PreToolUse"))
    box.ingest()
    (r,) = box.rows()
    assert (r["rule"], r["sid"], r["host"] is not None) == (leaks.HOOK_RULE, "claude-code:s1", True)
    ((_, text),) = sender()
    assert leaks.HOOK_RULE in text and pat not in text
    assert pat.encode() not in box.ledger.read_bytes()


def test_hook_errors_in_subagent_logs_are_read(tmp_path):
    p = tmp_path / "s/subagents/agent-a.jsonl"
    p.parent.mkdir(parents=True)
    first = {"type": "user", "timestamp": NEW, "message": {"content": "x"}, "sessionId": "s"}
    p.write_text("\n".join(json.dumps(r) for r in (first, _hook_error("boom"))))
    s = sources.parse_claude_code(str(p))
    assert s and s.ignored_hooks == [(NEW, "PostToolUse:Bash")]


def test_every_way_of_printing_a_private_key_is_one_secret():
    pem = _pem()
    key = os.urandom(32)
    ways = [
        pem,
        pem.replace("\n", "\\n"),
        pem.replace("\n", "\r\n"),
        pem[:700],
        base64.b64encode(pem.encode()).decode(),
        base64.b64encode(pem.encode()).decode()[:801],
        pem.replace("KEY-----\n", "KEY-----\nProc-Type: 4,ENCRYPTED\n", 1),
    ]
    assert len({leaks.secret_id(key, w) for w in ways}) == 1
    assert leaks.secret_id(key, _pem()) != leaks.secret_id(key, pem)


def test_keys_that_differ_only_after_the_shared_start_stay_apart():
    start = (
        "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZWQyNTUxOQ" + "AAACA"
    )
    key = os.urandom(32)
    a, b = (_pem(body=start + "".join(secrets.choice(B64) for _ in range(300))) for _ in range(2))
    assert leaks.secret_id(key, a) != leaks.secret_id(key, b)


@given(st.text(min_size=1), st.text(min_size=1))
def test_ids_are_stable_and_keyed(a, b):
    k1, k2 = b"1" * 32, b"2" * 32
    assert leaks.secret_id(k1, a) == leaks.secret_id(k1, a) != leaks.secret_id(k2, a)
    same = leaks.canonical(a) == leaks.canonical(b)
    assert (leaks.secret_id(k1, a) == leaks.secret_id(k1, b)) == same


@given(st.lists(st.sampled_from(["plain", "K1", "a K2 b", "K1 K2", "bad"]), max_size=8))
def test_sink_reports_the_item_each_match_was_in(items):
    """However the list is split up for scanning, each match keeps its own index."""

    def scanner(t):
        found = [("r", k) for k in ("K1", "K2") if k in t]
        return found + ([("r", "decoded")] if "bad" in t else [])

    got = []
    mask.texts(items, scanner=scanner, sink=lambda i, rule, s: got.append((i, s)))
    want = [(i, k) for i, t in enumerate(items) for k in ("K1", "K2") if k in t]
    want += [(i, "decoded") for i, t in enumerate(items) if t == "bad"]
    assert sorted(got) == sorted(want)


def test_context_rules_are_recorded_and_never_alert(tmp_path, monkeypatch):
    monkeypatch.setenv("TIX_LEAK_QUIET", "my-rule, other")
    led = leaks.Ledger(tmp_path / "l.db")
    for i, rule in enumerate(["generic-api-key", "my-rule", "github-pat"]):
        led.record(f"id{i}", rule, "x:1", "h", 0, NEW)
    assert [r["alert"] for r in led.rows(everything=True)] == ["none", "none", "held"]
    # The same value under a rule that does mean something is news.
    led.record("id0", "github-pat", "x:2", "h", 4, NEW)
    r = next(r for r in led.rows() if r["id"] == "id0")
    assert (r["rule"], r["sid"], r["seq"]) == ("github-pat", "x:2", 4)


def test_ignored_value_never_alerts(tmp_path):
    led = leaks.Ledger(tmp_path / "l.db")
    led.record("abcdef01", "github-pat", "x:1", "h", 0, OLD)
    assert led.close_out("abcdef", "ignored") == "abcdef01"
    led.record("abcdef01", "github-pat", "x:2", "h", 0, NEW)
    assert led.rows() == []
    with pytest.raises(leaks.LeakError):
        led.close_out("abc", "done")


def test_long_alert_fits_and_counts_the_rest(tmp_path):
    led = leaks.Ledger(tmp_path / "l.db")
    for i in range(30):
        led.record(f"{i:016x}", "github-pat", "claude-code:" + "a" * 36, "hosta", i, NEW)
    text = leaks.alert_text(led.rows())
    shown = text.count("github-pat")
    assert len(text) <= leaks.ALERT_MAX and shown and f"+{30 - shown} more" in text
    assert text.endswith("tix leaks done ID")


def test_ledger_refuses_a_lost_or_changed_key(tmp_path, monkeypatch):
    p = tmp_path / "l.db"
    leaks.Ledger(p)
    key = leaks.key_path()
    assert key.stat().st_mode & 0o777 == 0o600 and p.stat().st_mode & 0o777 == 0o600
    key.write_text("00" * 32)
    with pytest.raises(leaks.LeakError):
        leaks.Ledger(p)
    key.unlink()
    with pytest.raises(leaks.LeakError):
        leaks.Ledger(p)


def test_sensor_can_be_turned_off(tmp_path, monkeypatch):
    con = db.connect(tmp_path / "t.db")
    assert leaks.path_for(con) == tmp_path / "leaks.db"
    monkeypatch.setenv("TIX_LEAKS", "off")
    assert leaks.open_for(con) is None
    monkeypatch.delenv("TIX_LEAKS")
    monkeypatch.setenv("TIX_MASK", "off")
    assert leaks.open_for(con) is None
    write(con, _session("x:1", "hello"))


@needs_gitleaks
def test_scan_counts_recent_messages_and_writes_nothing(box, tmp_path, capsys, monkeypatch):
    pat = _pat()
    box.log("s1", (OLD, f"old {_pat()}"), (NEW, f"token {pat}"), _hook_error("x"))
    before = sorted(p.name for p in tmp_path.iterdir())
    monkeypatch.setattr(sources, "codex_files", lambda: [])
    monkeypatch.setattr(sources, "antigravity_files", lambda: [])
    cli.main(["--db", str(box.index), "leaks", "scan", "--days", "1", "--workers", "1"])
    out = capsys.readouterr().out
    assert "github-pat" in out and leaks.HOOK_RULE in out and pat not in out
    assert "s1" not in out
    assert sorted(p.name for p in tmp_path.iterdir()) == before
