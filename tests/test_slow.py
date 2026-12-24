import json

import pytest

from tix import db, slow
from tix.model import Msg, Session, Span, write
from tix.slow import Cmd, append_log, find, kind

T0 = 1_790_000_000.0


def runs(*seconds, text="npm test", project="app", every=600.0):
    return [Cmd(T0 + i * every, project, text, s) for i, s in enumerate(seconds)]


@pytest.mark.parametrize(
    "text,want",
    [
        ("cd ~/code/app && npm test 2>&1 | tail -5", "test"),
        ("uv run pytest -q", "test"),
        ("cargo build --release", "build"),
        ("until [ -s out ]; do sleep 5; done", "wait"),
        ("timeout 900 waitfor -t 800 -- 'pytest done'", "wait"),
        ("sleep 60; npm test", None),
        ("git commit -m 'make npm test faster'", None),
        ("grep -rn 'npm test' docs", None),
        ("cat > x.sh <<'EOF'\nnpm test\nEOF", None),
        ("codex exec 'run npm test'", None),
        ("make -j8", "build"),
        ("uv run make-sounds.py", None),
        ("python - <<< 'top = make(1, 2)'", None),
        ("ls", None),
    ],
)
def test_kind(text, want):
    assert kind(text) == want


def test_family_ignores_redirects_paths_and_workers():
    want = slow.family("npx playwright test")
    assert slow.family("npx playwright test --workers=2 > /tmp/x.log 2>&1 | tail") == want


def rules(findings):
    return [f.rule for f in findings]


def test_slow_starts_at_five_minutes():
    assert rules(find(runs(299))) == []
    assert rules(find(runs(300))) == ["slow"]


def test_slow_once_per_kind_and_day():
    assert rules(find(runs(400, 400, 400))) == ["slow"]


def test_slower_needs_history_ratio_and_a_minute():
    assert rules(find(runs(50, 50, 50, 50, 120))) == ["slower"]
    assert rules(find(runs(50, 50, 50, 120))) == []  # only three earlier runs
    assert rules(find(runs(50, 50, 50, 50, 99))) == []  # under twice
    assert rules(find(runs(20, 20, 20, 20, 70))) == []  # under a minute lost
    assert rules(find(runs(5, 5, 5, 5, 200))) == []  # normally too quick to matter


def test_history_is_per_project():
    other = runs(50, 50, 50, 50, project="lib")
    assert find([*other, Cmd(T0 + 9000, "app", "npm test", 200)]) == []


def test_waiting_sums_a_day():
    w = "until [ -s out ]; do sleep 5; done"
    assert rules(find(runs(1800, 1800, 1799, text=w))) == []
    assert rules(find(runs(1800, 1800, 1800, text=w))) == ["waiting"]
    assert find(runs(1800, 1800, 1800, text=w, every=50_000)) == []


def test_refused_counts_an_hour(tmp_path):
    p = tmp_path / "runs.log"
    p.write_text(
        "".join(f"2026-12-01T10:{i:02d}:00-07:00 box refused load\n" for i in range(20))
        + "2026-12-01T10:30:00-07:00 box ran ok\n"
    )
    got = slow.refusals([p])
    assert len(got) == 20
    assert rules(find([], got)) == ["refused"]
    assert find([], got[1:]) == []


def test_log_appends_once(tmp_path):
    log = tmp_path / "d" / "slow.jsonl"
    f = find(runs(400))
    assert append_log(log, f) == 1
    assert append_log(log, f) == 0
    assert [json.loads(x)["rule"] for x in log.read_text().splitlines()] == ["slow"]


def test_commands_from_index(tmp_path):
    con = db.connect(tmp_path / "t.db")
    s = Session("claude-code:a", "claude-code", "anthropic", "cc-jsonl", "a", "interactive")
    s.cwd = "/home/u/code/app"
    a, b, c = (f"2026-12-01T10:0{i}:00.000Z" for i in range(3))
    s.add(Msg(a, "assistant", "tool_use", 'Bash {"command": "npm test"}'))
    s.add(Msg(b, "assistant", "tool_use", 'Bash {"command": "npm run build"}'))
    s.spans = [Span(a, b, "tool", "Bash"), Span(b, c, "tool", "Bash", None, {"bg": True})]
    write(con, s)
    con.commit()
    assert [(x.project, x.text, x.seconds) for x in slow.commands(con, "2026")] == [
        ("app", "npm test", 60.0)
    ]
