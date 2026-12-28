import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tix import collect, db, hosts, ingest, sources

CC = ".claude/projects/-home-x/{}.jsonl"


def put(home: Path, rel: str, text: str = "{}\n", t: int = 1_797_000_000) -> Path:
    p = home / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    os.utime(p, (t, t))
    return p


@pytest.fixture
def box(tmp_path, monkeypatch):
    """This host's home, a logs folder, and `ssh` replaced by a local shell in another home."""
    home, logs, far = tmp_path / "home", tmp_path / "logs", tmp_path / "far"
    home.mkdir()
    far.mkdir()
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    ssh = bin_ / "ssh"
    # Real ssh joins its arguments and hands them to the login shell, in the home directory.
    ssh.write_text(f'#!/bin/sh\nshift\nexport HOME={far}\ncd "$HOME"\nexec sh -c "$*"\n')
    ssh.chmod(0o755)
    monkeypatch.setattr(collect, "SSH", (str(ssh),))
    monkeypatch.setenv("TIX_LOGS", str(logs))
    for m in (collect, sources, hosts):
        monkeypatch.setattr(m, "HOME", home)
    return home, logs, far


needs_rsync = pytest.mark.skipif(not shutil.which("rsync"), reason="rsync not installed")


@needs_rsync
def test_copy_update_and_never_delete(box):
    _, logs, far = box
    odd = ".claude/projects/-home-x/odd name\nwith newline.jsonl"
    put(far, CC.format("a"), "one\n")
    put(far, odd)
    put(far, ".codex/sessions/2026/12/01/r.jsonl")

    def run():
        theirs = collect.remote_scan("far")
        todo, *_ = collect.plan("far", theirs, collect.scan(logs / "far"), set())
        collect.fetch("far", logs / "far", todo) if todo else None
        return todo

    assert len(run()) == 3
    assert collect.scan(logs / "far") == collect.remote_scan("far")
    assert run() == []  # nothing changed, nothing copied
    put(far, CC.format("a"), "one\ntwo\n", 1_797_000_050)
    (far / odd).unlink()
    assert run() == [CC.format("a")]
    assert (logs / "far" / CC.format("a")).read_text() == "one\ntwo\n"
    assert (logs / "far" / odd).exists()  # pruned there, kept here


def test_refused_batch_is_split_and_every_file_still_asked_for(tmp_path, monkeypatch):
    asked = []

    def rsync(cmd, input, capture_output):
        names = input.split(b"\0")
        if len(names) > 1 and sum(map(len, names)) % 3 == 0 or len(names) > 5:
            err = b"ERROR: rejecting unrequested file-list name: x\nrsync error: (code 4)\n"
            return subprocess.CompletedProcess(cmd, 4, b"", err)
        asked.extend(names)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(collect.subprocess, "run", rsync)
    rels: list[str] = [CC.format("n" * i) for i in range(1, 40)]
    collect.fetch("far", tmp_path, rels)
    assert sorted(asked) == sorted(r.encode() for r in rels)

    def broken(cmd, input, capture_output):
        return subprocess.CompletedProcess(cmd, 4, b"", b"ERROR: rejecting unrequested name\n")

    monkeypatch.setattr(collect.subprocess, "run", broken)
    with pytest.raises(collect.CollectError, match="rc 4"):
        collect.fetch("far", tmp_path, rels)


@needs_rsync
def test_file_that_vanishes_midway_is_not_an_error(box):
    _, logs, far = box
    put(far, CC.format("a"))
    collect.fetch("far", logs / "far", [CC.format("a"), CC.format("gone")])
    assert set(collect.scan(logs / "far")) == {CC.format("a")}


def test_only_named_trees_leave_a_host(box):
    _, _, far = box
    put(far, CC.format("a"))
    for secret in (
        ".claude/.credentials.json",
        ".codex/auth.json",
        ".gemini/antigravity/oauth_token",
        ".claude/projects/-home-x/memory/MEMORY.md",
        ".claude/projects/-home-x/s/remote-control/s.jsonl",
    ):
        put(far, secret)
    assert set(collect.remote_scan("far")) == {CC.format("a")}


def test_unreachable_or_cut_listing_is_an_error(box, monkeypatch):
    monkeypatch.setattr(collect, "SSH", ("sh", "-c", "echo no route >&2; exit 255"))
    with pytest.raises(collect.CollectError, match="no route"):
        collect.remote_scan("far")
    monkeypatch.setattr(collect, "SSH", ("sh", "-c", "printf '1 2 .claude/projects/p/a.jsonl\\0'"))
    with pytest.raises(collect.CollectError, match="stopped early"):
        collect.remote_scan("far")


names = st.integers(0, 12).map(lambda i: CC.format(i))
stats = st.tuples(st.integers(0, 3), st.integers(0, 3))
listing = st.dictionaries(names, stats)


@given(listing, listing, st.sets(names), st.dictionaries(names, st.sampled_from(["me", "other"])))
def test_plan_never_takes_what_another_host_made(theirs, ours, taken, made):
    # Times here are 0..3, so at 2 nothing has settled and at a week everything has.
    todo, foreign, unknown = collect.plan("me", theirs, ours, taken, made.get, now=2)
    for rel in todo:
        assert ours.get(rel) != theirs[rel]
        assert rel in ours or (rel not in taken and made.get(rel) == "me")
    settled = sum(ours.get(r) == s for r, s in theirs.items())
    assert len(todo) + foreign + unknown + settled == len(theirs)
    # Once copied, a second look finds nothing left to do.
    after = ours | {r: theirs[r] for r in todo}
    assert collect.plan("me", theirs, after, taken, made.get, now=2)[0] == []
    # Later, what nobody claims is the host's own; what another host made still is not.
    late, _, waiting = collect.plan("me", theirs, ours, taken, made.get, now=7 * 86400)
    assert waiting == 0
    assert set(late) - set(todo) == {
        r for r in theirs if r not in ours and r not in taken and r not in made
    }


def test_leftover_copies_of_our_own_logs_are_not_taken_without_syncthing():
    """The state after the shared folders stop: no makers, and the far home still has our files."""
    theirs: dict[str, collect.Stat] = {
        CC.format(n): (1, 1) for n in ("ours", "new", "old", "third")
    }
    collected: dict[str, collect.Stat] = {CC.format("old"): (1, 1)}
    here = {CC.format(n) for n in ("ours", "old", "third")}  # stale copies went both ways
    for maker in (lambda rel: None, lambda rel: None if rel in here else "far"):
        todo, foreign, unknown = collect.plan(
            "far", theirs, collected, {CC.format("third")}, maker, here=here
        )
        assert (todo, foreign, unknown) == ([CC.format("new")], 2, 0)
    # The same for a session we are writing right now.
    fresh: dict[str, collect.Stat] = {CC.format("ours"): (1, 1000)}
    assert collect.plan("far", fresh, {}, set(), lambda r: None, now=1001, here=here)[:2] == ([], 1)


def test_archived_rollout_is_looked_up_where_it_was():
    name = "rollout-2026-09-08T15-48-44-01a082fe-af87-7503-8189-e578b7374d20.jsonl"
    was = f".codex/sessions/2026/09/08/{name}"
    for a in (name, name + ".zst"):
        assert collect.former_paths(f".codex/archived_sessions/{a}") == [was, was + ".zst"]
    assert collect.former_paths(was) == []


def test_seed_files_logs_by_maker(box):
    home, logs, _ = box
    for n in "abc":
        put(home, CC.format(n), n)
    made = {CC.format("a"): "far", CC.format("b"): "here"}
    assert list(collect.seed(home, logs, "here", made.get)) == [("far", CC.format("a"))]
    assert list(collect.seed(home, logs, "here", made.get)) == []
    assert collect.claims(logs, "other") == {CC.format("a")}
    r = collect.check(home, logs, "here", made.get)
    assert r == {"far": {"same": 1, "behind": 0, "missing": []}}


def test_check_reads_each_folder_once(box, monkeypatch):
    home, logs, _ = box
    made = {CC.format(i): "far" for i in range(5)}
    for rel in made:
        put(home, rel)
    list(collect.seed(home, logs, "here", made.get))
    real, seen = collect.scan, []
    monkeypatch.setattr(collect, "scan", lambda d: seen.append(d) or real(d))
    (logs / "far" / CC.format(0)).unlink()
    r = collect.check(home, logs, "here", made.get)["far"]
    assert (r["same"], r["missing"]) == (4, [CC.format(0)])
    assert len(seen) == 2


def test_config(tmp_path):
    c = tmp_path / "collect"
    c.write_text("# hosts\none\ntwo me@two.example\n")
    assert collect.read_config(c) == {"one": "one", "two": "me@two.example"}
    for bad in ("../x", "x -oProxyCommand=y", "a b c"):
        c.write_text(bad)
        with pytest.raises(collect.CollectError):
            collect.read_config(c)


def _session(sid: str) -> str:
    msg = {"role": "user", "content": f"hello from {sid}"}
    rec = {"type": "user", "uuid": f"u-{sid}", "sessionId": sid, "cwd": "/home/x", "message": msg}
    return json.dumps(rec | {"timestamp": "2026-12-01T00:00:00Z", "entrypoint": "cli"}) + "\n"


def test_ingest_labels_hosts_and_adopts_without_reparsing(box, tmp_path, monkeypatch):
    home, logs, _ = box
    for m in (ingest, sources):
        monkeypatch.setattr(m, "_agy_meta_cache", {}, raising=False)
    monkeypatch.setattr(hosts, "CONFIGS", ())
    for n in ("mine", "theirs"):
        put(home, CC.format(n), _session(n))
    con = db.connect(str(tmp_path / "t.db"))
    ingest.run(con, only={"claude-code"}, workers=1)
    made = {CC.format("mine"): hosts.HOST, CC.format("theirs"): "far"}
    list(collect.seed(home, logs, hosts.HOST, made.get))

    files = sources.claude_code_files()
    assert len(files) == 2  # the shared copy and the collected one are one session
    assert str(logs / "far" / CC.format("theirs")) in files
    assert collect.adopt(con, home, logs) == 1
    assert not any(ingest._changed(con, p)[0] for p in files)

    ingest.run(con, only={"claude-code"}, workers=1, force=True)
    got = dict(con.execute("SELECT native_id, host FROM sessions"))
    assert got == {"mine": hosts.HOST, "theirs": "far"}


def test_codex_takes_the_newest_of_two_copies(box):
    home, logs, _ = box
    day = ".codex/sessions/2026/12/01"
    put(logs / "far", f"{day}/r.jsonl", t=1_797_000_000)
    z = put(logs / "far", f"{day}/r.jsonl.zst", t=1_797_000_000)
    assert sources.codex_files() == [str(z)]
    live = put(logs / "far", f"{day}/r.jsonl", t=1_797_000_100)  # resumed after compression
    put(home, f"{day}/r.jsonl", t=1_797_000_200)
    assert sources.codex_files() == [str(live)]


def test_nothing_changes_without_the_setting(box, monkeypatch):
    home, logs, _ = box
    put(home, CC.format("a"))
    put(logs / "far", CC.format("b"))
    monkeypatch.delenv("TIX_LOGS")
    assert sources.claude_code_files() == [str(home / CC.format("a"))]


def test_ssh_command_survives_a_real_shell():
    """The listing script is quoted once for the far login shell, which may be fish."""
    if not shutil.which("fish"):
        pytest.skip("fish not installed")
    import shlex

    script = 'for t in a "b c"; do echo "$t"; done; printf END'
    r = subprocess.run(["fish", "-c", f"sh -c {shlex.quote(script)}"], capture_output=True)
    assert r.stdout == b"a\nb c\nEND"
