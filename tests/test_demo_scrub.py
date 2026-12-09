"""Tests for demo/scrub_index.py on tiny synthetic databases (invented names only, no real data)."""

import importlib.util
import random
import sqlite3
import sys
from argparse import Namespace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("scrub_index", ROOT / "demo" / "scrub_index.py")
assert spec is not None and spec.loader is not None
si = importlib.util.module_from_spec(spec)
spec.loader.exec_module(si)

sys.path.insert(0, str(ROOT))
from tix import db as tixdb  # noqa: E402

SECRET = "zorblax-ledger"  # invented stand-in for a real project name
SECRET2 = "quuxnet"


def make_src(tmp_path, *, weird=False):
    p = tmp_path / "src.db"
    con = tixdb.connect(p)
    sess = [
        (
            "claude-code:s1",
            "claude-code",
            "anthropic",
            "cc-jsonl",
            "n1",
            None,
            "interactive",
            "boxalpha",
            f"/w/{SECRET}",
            f"Fix {SECRET} flux",
            "2026-05-01T10:00:00.000Z",
            "2026-05-01T11:00:00.000Z",
            SECRET,
            "x",
            None,
            "{}",
            "/f",
            12,
        ),
        (
            "codex:s2",
            "codex",
            "openai",
            "codex-rollout",
            "n2",
            None,
            "exec",
            "boxbeta",
            f"/w/{SECRET2}",
            f"{SECRET2} cleanup",
            "2026-05-02T10:00:00.000Z",
            "2026-05-02T10:30:00.000Z",
            SECRET2,
            "x",
            None,
            "{}",
            "/g",
            3,
        ),
    ]
    if weird:
        sess[0] = (
            sess[0][:10]
            + ("private note about acme", "also acme text")
            + sess[0][12:17]
            + ("lots",)
        )
    con.executemany("INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", sess)
    mdl = "gpt-client-project" if weird else "claude-opus-4-7"
    st: list[tuple] = [
        ("claude-code:s1", 1.0, 2.0, "tool", "Bash", None),
        ("claude-code:s1", 2.0, 3.0, "inference", mdl, None),
        ("codex:s2", 1.0, 5.0, "wait_s", None, 4.0),
    ]
    if weird:
        st += [
            ("codex:s2", 5.0, 6.0, "secret-state", None, None),
            ("codex:s2", "text", 7.0, "tool", None, None),
            ("codex:s2", 7.0, 8.0, "gap", None, "words"),
        ]
    con.executemany("INSERT INTO states VALUES(?,?,?,?,?,?)", st)
    us = [
        ("u1", "claude-code:s1", "2026-05-01T10:00:01.000Z", mdl, "high", 1, 2, 3, 4, 5, "start", 0)
    ]
    if weird:
        us.append(
            (
                "u2",
                "codex:s2",
                "not a timestamp",
                "gpt-5.1",
                "low",
                "tokentext",
                0,
                0,
                0,
                0,
                "other",
                1,
            )
        )
    con.executemany("INSERT INTO usage VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", us)
    con.execute(
        "INSERT INTO messages(sid,seq,ts,role,kind,text) VALUES('claude-code:s1',0,'t','user','text','hello')"
    )
    con.commit()
    con.close()
    return p


def make_vault(tmp_path, title="graphics"):
    v = tmp_path / "realvault"
    (v / "desk" / "rooms").mkdir(parents=True)
    (v / "projects").mkdir()
    (v / "projects" / f"{SECRET}.md").write_text("x")
    (v / "desk" / "rooms" / f"{title}.md").write_text(
        f"---\ntitle: {title}\norder: 1\nprojects: [{SECRET}, {SECRET2}]\n---\n"
    )
    return v


def run_scrub(tmp_path, src, vault, dst="out.db", dst_vault="outvault"):
    a = Namespace(
        src=str(src),
        dst=str(tmp_path / dst),
        dst_vault=str(tmp_path / dst_vault),
        repo=str(ROOT),
        vault=str(vault),
        seed="t",
    )
    si.main_scrub(a)
    return a


def run_check(a, vault, **kw):
    c = Namespace(
        dst=a.dst,
        src=a.src,
        vault=str(vault),
        text=kw.get("text", []),
        ui=kw.get("ui", []),
        dst_vault=kw.get("dst_vault"),
    )
    si.main_check(c)


# ---------------------------------------------------------------- value validation
def test_public_model_is_an_exact_vocabulary():
    for ok in (
        "claude-opus-4-7",
        "claude-sonnet-5-5",
        "gpt-5.1-codex-mini",
        "claude-opus-4-7[1m]",
        "codex-max-2",
    ):
        assert si.public_model(ok), ok
    for bad in (
        "gpt-client-project",
        "claude-acme",
        "claude-",
        "claude",
        "gpt-5-clientname",
        "other-3",
        None,
        5,
        "",
    ):
        assert not si.public_model(bad), bad


def test_timestamp_and_number_validation():
    assert si.iso_ok("2026-05-01T10:00:00.000Z") and si.iso_ok("2026-05-01T10:00:00Z")
    for bad in ("acme notes", "2026-13-01T10:00:00Z", "2026-05-01T10:00:00Z\nacme", 5, None):
        assert not si.iso_ok(bad), bad
    assert si.num_ok(3, True) and si.num_ok(2.5) and not si.num_ok(2.5, True)
    for bad in ("12", True, -1, float("nan"), float("inf"), None):
        assert not si.num_ok(bad), bad


# ---------------------------------------------------------------- aliases, titles, destinations
def test_alias_generation_fails_closed_when_exhausted():
    used = {f"{a}-{n}" for a in si.ADJ for n in si.NOUN}
    with pytest.raises(SystemExit):
        si.alias_for(random.Random(1), used, set())
    used.discard("quiet-lantern")
    assert (
        si.alias_for(random.Random(1), used, set()) == "quiet-lantern"
    )  # walks the pool, no repeats
    with pytest.raises(SystemExit):  # everything left is sensitive
        si.alias_for(random.Random(1), used, {"quiet-lantern"})


def test_alias_never_returns_a_used_or_sensitive_name():
    rng, used = random.Random(0), set()
    for _ in range(len(si.ADJ) * (len(si.NOUN) - 1)):  # every pair without 'lantern'
        f = si.alias_for(rng, used, {"lantern"})
        assert f not in used and "lantern" not in f
        used.add(f)


def test_room_title_avoids_real_titles():
    assert si.room_title(0, set()) == "graphics"
    assert si.room_title(0, {"graphics"}) == "workspace 1"
    assert si.room_title(0, {"graphics", "workspace 1"}) == "area 1"
    with pytest.raises(SystemExit):
        si.room_title(0, {"graphics", "workspace 1", "area 1"})


def test_destinations_must_be_fresh(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "exists.db").write_text("")
    with pytest.raises(SystemExit):
        si.check_fresh(str(tmp_path / "exists.db"), str(tmp_path / "v"), None)
    used = tmp_path / "used"
    (used / "desk").mkdir(parents=True)
    with pytest.raises(SystemExit):
        si.check_fresh(str(tmp_path / "n.db"), str(used), None)
    for dv in (real, real / "sub", tmp_path):  # same, inside, or around the real vault
        with pytest.raises(SystemExit):
            si.check_fresh(str(tmp_path / "n.db"), str(dv), str(real))
    si.check_fresh(str(tmp_path / "n.db"), str(tmp_path / "newvault"), str(real))
    empty = tmp_path / "empty"
    empty.mkdir()
    si.check_fresh(str(tmp_path / "n.db"), str(empty), str(real))


def test_scrub_refuses_reused_vault_before_writing_anything(tmp_path):
    src, vault = make_src(tmp_path), make_vault(tmp_path)
    with pytest.raises(SystemExit):
        run_scrub(tmp_path, src, vault, dst_vault="realvault")
    assert not (tmp_path / "out.db").exists()


# ---------------------------------------------------------------- end to end
def test_scrub_then_check_passes_and_hides_real_names(tmp_path):
    src, vault = make_src(tmp_path), make_vault(tmp_path)
    a = run_scrub(tmp_path, src, vault)
    run_check(a, vault, dst_vault=a.dst_vault)  # exits non-zero on any problem
    blob = "\n".join(
        str(v)
        for t in ("sessions", "states", "usage")
        for row in sqlite3.connect(a.dst).execute(f"select * from {t}")
        for v in row
    ).lower()
    assert SECRET not in blob and SECRET2 not in blob and "boxalpha" not in blob
    # the real room title is a sensitive string, so the invented room must not reuse it
    names = [f.name for f in (Path(a.dst_vault) / "desk" / "rooms").iterdir()]
    assert names == ["workspace-1.md"]


def test_scrub_drops_wrong_typed_and_private_values(tmp_path):
    src, vault = make_src(tmp_path, weird=True), make_vault(tmp_path)
    a = run_scrub(tmp_path, src, vault)
    con = sqlite3.connect(a.dst)
    assert (
        con.execute("select count(*) from states where name='gpt-client-project'").fetchone()[0]
        == 0
    )
    assert (
        con.execute("select count(*) from usage where model='gpt-client-project'").fetchone()[0]
        == 0
    )
    assert con.execute("select count(*) from states where state='secret-state'").fetchone()[0] == 0
    assert (
        con.execute("select count(*) from states").fetchone()[0] == 4
    )  # text t0 row skipped, secret-state skipped
    assert con.execute("select count(*) from states where typeof(wlen)='text'").fetchone()[0] == 0
    assert con.execute(
        "select ts from usage where usage_key not in (select usage_key from usage where ts like '2026%')"
    ).fetchone() == (None,)
    assert con.execute("select count(*) from usage where typeof(input)='text'").fetchone()[0] == 0
    assert (
        con.execute(
            "select count(*) from sessions where typeof(n_msgs)='text' or started like '%acme%'"
        ).fetchone()[0]
        == 0
    )
    run_check(a, vault, dst_vault=a.dst_vault)


def leaky_copy(tmp_path, mutate):
    src, vault = make_src(tmp_path), make_vault(tmp_path)
    a = run_scrub(tmp_path, src, vault)
    con = sqlite3.connect(a.dst)
    mutate(con)
    con.commit()
    con.close()
    return a, vault


@pytest.mark.parametrize(
    "sql",
    [
        "update states set name='gpt-client-project' where name='Bash'",  # private alias in a vocabulary column
        "update usage set model='claude-acme-private'",
        "update sessions set started='acme notes'",  # text in a timestamp column
        "update usage set input='some text'",  # text in a numeric column
        "update states set state='acme'",
        "update sessions set host='hostx'",
        "update sessions set hint='anything'",
        "update sessions set cwd='/home/someone/private'",
        "update sessions set sid='claude-code:nothex' where rowid=1",
    ],
)
def test_check_rejects_unvalidated_values(tmp_path, sql):
    a, vault = leaky_copy(tmp_path, lambda c: c.execute(sql))
    with pytest.raises(SystemExit) as e:
        run_check(a, vault)
    assert e.value.code == 1


def test_check_rejects_leftover_tables_and_real_strings(tmp_path):
    a, vault = leaky_copy(
        tmp_path, lambda c: c.execute("insert into quota(at, raw) values('x','y')")
    )
    with pytest.raises(SystemExit):
        run_check(a, vault)


def test_check_rejects_a_real_string_in_a_title(tmp_path):
    a, vault = leaky_copy(
        tmp_path, lambda c: c.execute(f"update sessions set title='about {SECRET}' where rowid=1")
    )
    with pytest.raises(SystemExit):
        run_check(a, vault)


def test_check_refuses_an_empty_sensitive_set(tmp_path):
    src, vault = make_src(tmp_path), make_vault(tmp_path)
    a = run_scrub(tmp_path, src, vault)
    with pytest.raises(SystemExit):
        run_check(a, tmp_path / "does-not-exist")


def test_check_scans_the_invented_vault(tmp_path):
    src, vault = make_src(tmp_path), make_vault(tmp_path)
    a = run_scrub(tmp_path, src, vault)
    (Path(a.dst_vault) / "desk" / "rooms" / "workspace-1.md").write_text(f"title: {SECRET}\n")
    with pytest.raises(SystemExit):
        run_check(a, vault, dst_vault=a.dst_vault)
    (Path(a.dst_vault) / "desk" / "rooms" / "workspace-1.md").write_text("title: ok\n")
    (Path(a.dst_vault) / "stray.md").write_text("ok")
    with pytest.raises(SystemExit):
        run_check(a, vault, dst_vault=a.dst_vault)


# ---------------------------------------------------------------- static-text exemptions
BAD = {"theme-private", "tools", "quuxnet"}


def test_dom_exemption_is_by_whole_compound_not_by_piece():
    ui = si.ui_vocab_from_text("body { color: var(--theme); } .tools { } theme private")
    assert si.dom_hits("Theme  settings", BAD, ui) == 0  # a static UI word that is also a term
    assert si.dom_hits("project theme-private here", BAD, ui) == 1  # words in ui, compound is data
    assert si.dom_hits("quuxnet row", BAD, ui) == 1
    assert (
        si.dom_hits("claude-opus-4-7 gpt-5.1 codex", {"claude-opus-4-7", "codex"}, set()) == 0
    )  # public vocab, exact
    assert si.dom_hits("claude-quuxnet-thing", BAD, set()) == 1  # not erased as a 'claude-' prefix


def test_api_exemption_is_exact_and_values_are_checked():
    ui = {"name", "project"}
    ok = '{"name": "tool", "project": "quiet-lantern", "n": 3}\n'
    assert si.api_hits(ok, BAD, ui) == 0
    assert si.api_hits('{"project": "theme-private"}', BAD, ui) == 1
    assert (
        si.api_hits('{"model": "claude-quuxnet"}', BAD, ui) == 1
    )  # not a public id, so not exempt
    assert si.api_hits('{"claude-quuxnet": 1}', BAD, ui) == 1  # key not spelled by the viewer
    assert si.api_hits("not json quuxnet", BAD, ui) == 1  # unparseable: scanned whole
    assert si.api_hits('[{"rows": [{"p": "x quuxnet y"}]}]', BAD, ui) == 1
