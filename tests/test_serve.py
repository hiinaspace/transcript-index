import json
import random
import sqlite3
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from tix import db, query, serve, states, util

T0 = 1_800_000_000.0  # synthetic epoch


def iso(t):
    return util.iso(t)


def mkdb(path):
    con = db.connect(path)
    return con


def add_session(con, sid, lo, hi, spans, parent=None, project="proj", title="t", service="claude-code"):
    con.execute(
        "INSERT INTO sessions(sid, service, vendor, source, parent_sid, kind, title, started, ended, project)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (sid, service, "x", "x", parent, "subagent" if parent else "interactive", title, iso(lo), iso(hi), project),
    )
    for k, a, b, name in spans:
        con.execute(
            "INSERT INTO spans(sid, t0, t1, kind, name) VALUES (?,?,?,?,?)", (sid, iso(a), iso(b), k, name)
        )
    states.rebuild_session(con, sid)


def rand_spans(rng, lo, hi, n=30):
    out = []
    for _ in range(n):
        a = rng.uniform(lo, hi - 10)
        b = min(hi, a + rng.choice([5, 30, 120, 900, 4000]) * rng.random() + 1)
        kind = rng.choice(["inference", "tool", "background", "wait", "harness", "tool"])
        name = {
            "inference": "m",
            "tool": rng.choice(["Bash", "Agent", "Read"]),
            "background": "bg",
            "wait": rng.choice(["S message", "S message", "task notification", "scheduled"]),
            "harness": "h",
        }[kind]
        out.append((kind, a, b, name))
    return out


def test_states_tile_lifetime_and_match_partition():
    con = mkdb(":memory:")
    rng = random.Random(1)
    sp = rand_spans(rng, T0, T0 + 20000)
    add_session(con, "claude-code:a", T0, T0 + 20000, sp)
    rows = con.execute("SELECT t0, t1, state, wlen FROM states WHERE sid='claude-code:a' ORDER BY t0").fetchall()
    assert rows[0][0] == pytest.approx(util.epoch(iso(T0)))
    assert rows[-1][1] == pytest.approx(util.epoch(iso(T0 + 20000)))
    for (_, b, *_), (a2, *_) in zip(rows, rows[1:], strict=False):
        assert b == pytest.approx(a2)
    assert all((r[3] is not None) == (r[2] == "wait_s") for r in rows)


def test_rebuild_replaces_rows():
    con = mkdb(":memory:")
    add_session(con, "claude-code:a", T0, T0 + 100, [("inference", T0 + 10, T0 + 50, "m")])
    n1 = con.execute("SELECT count(*) FROM states").fetchone()[0]
    con.execute("DELETE FROM spans")
    states.rebuild_session(con, "claude-code:a")
    assert n1 > 0 and con.execute("SELECT count(*) FROM states").fetchone()[0] == 0
    states.rebuild(con)  # full backfill from spans, nothing to do
    assert con.execute("SELECT count(*) FROM states").fetchone()[0] == 0


@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize("long_wait", [60.0, 1800.0])
def test_sql_bins_equal_partition_and_buckets(seed, long_wait):
    """Differential: summing the SQL bins over a window equals util.partition + buckets, and
    the totals do not depend on the bin size."""
    rng = random.Random(seed)
    con = mkdb(":memory:")
    lo, hi = T0, T0 + 30000
    sp = rand_spans(rng, lo, hi, 40)
    add_session(con, "claude-code:a", lo, hi, sp)
    w0, w1 = lo + rng.uniform(0, 5000), hi - rng.uniform(0, 5000)
    ts = states.tspans(con.execute("SELECT sid, t0, t1, kind, name, ref, detail FROM spans").fetchall())
    a, b = max(util.epoch(iso(lo)), w0), min(util.epoch(iso(hi)), w1)
    want, _ = util.buckets(util.partition(ts, a, b, long_wait))
    want["wait_s"] = want.pop("wait_s_short")
    want["park"] = want.pop("wait_s_long")
    for n in (1, 7, 100, 513):
        ser = query.bin_states(con, w0, w1, n, long_wait)
        w = (w1 - w0) / n
        for k in query.VOCAB:
            assert sum(ser[k]) * w == pytest.approx(want[k], abs=1e-3), (k, n)


def test_bins_filter_by_sid_set():
    con = mkdb(":memory:")
    add_session(con, "claude-code:a", T0, T0 + 1000, [("inference", T0, T0 + 500, "m")], project="p1")
    add_session(con, "claude-code:b", T0, T0 + 1000, [("tool", T0, T0 + 500, "Bash")], project="p2")
    r = query.bins(con, T0, T0 + 1000, 10, 1800, project="p1")
    assert "inference" in r["series"] and "tool" not in r["series"]
    r = query.bins(con, T0, T0 + 1000, 10, 1800, project="p2")
    assert "tool" in r["series"] and "inference" not in r["series"]


def test_tokens_per_bin():
    con = mkdb(":memory:")
    add_session(con, "claude-code:a", T0, T0 + 1000, [("inference", T0, T0 + 500, "m")])
    con.execute(
        "INSERT INTO usage(usage_key, sid, ts, input, cache_read, cache_write, output) VALUES"
        " ('k1','claude-code:a',?,10,100,5,20), ('k2','claude-code:a',?,1,0,0,2)",
        (iso(T0 + 50), iso(T0 + 950)),
    )
    t = query.bin_tokens(con, T0, T0 + 1000, 2)
    assert t["input"] == [10, 1] and t["output"] == [20, 2] and t["cache_read"] == [100, 0]


def build_rows_db():
    con = mkdb(":memory:")
    # root R: inference 0-600, a subagent S1 active 100-700 in parallel; second root Q is brief
    add_session(con, "claude-code:R", T0, T0 + 5000, [("inference", T0, T0 + 600, "m"), ("wait", T0 + 600, T0 + 5000, "S message")])
    add_session(
        con, "claude-code:S1", T0 + 100, T0 + 700, [("tool", T0 + 100, T0 + 700, "Bash")], parent="claude-code:R"
    )
    add_session(con, "claude-code:Q", T0 + 10, T0 + 40, [("inference", T0 + 10, T0 + 40, "m")], project="other")
    return con


def test_wall_vs_agent_hours():
    con = build_rows_db()
    r = query.rows(con, T0, T0 + 5000, 1000, 1800)
    p = {p["name"]: p for p in r["projects"]}["proj"]
    row = p["rows"][0]
    assert row["sid"] == "claude-code:R" and row["nsub"] == 1
    assert row["wall"] == 700  # union of [0,600] and [100,700]
    assert row["agent"] == 1200  # 600 + 600
    assert p["wall"] == 700 and p["agent"] == 1200
    o = {p["name"]: p for p in r["projects"]}["other"]
    assert o["rows"][0]["agg"]["brief"] == 1  # 30 s active: a brief session


def test_children_endpoint():
    con = build_rows_db()
    r = query.children(con, ["claude-code:R"], T0, T0 + 5000, 1000, 1800)
    kids = r["children"]["claude-code:R"]
    assert [k["sid"] for k in kids] == ["claude-code:S1"]


def test_rows_filter_service_and_project():
    con = build_rows_db()
    r = query.rows(con, T0, T0 + 5000, 1000, 1800, project="other")
    assert [p["name"] for p in r["projects"]] == ["other"]
    r = query.rows(con, T0, T0 + 5000, 1000, 1800, service=["codex"])
    assert r["projects"] == []


def test_fts_filter_picks_sessions():
    con = build_rows_db()
    for i, (sid, text) in enumerate([("claude-code:R", "alpha beta gamma"), ("claude-code:Q", "delta")]):
        con.execute(
            "INSERT INTO messages(sid, seq, ts, role, kind, text) VALUES (?,?,?,?,?,?)",
            (sid, i, iso(T0 + 20), "user", "text", text),
        )
    r = query.rows(con, T0, T0 + 5000, 1000, 1800, q="alpha gamma")
    assert [p["name"] for p in r["projects"]] == ["proj"]
    assert r["threads"] == 2  # the root and its subagent come together
    r = query.rows(con, T0, T0 + 5000, 1000, 1800, q="delta")
    assert [p["name"] for p in r["projects"]] == ["other"]
    assert query.bins(con, T0, T0 + 5000, 5, 1800, q="alpha")["threads"] == 2
    with pytest.raises(query.BadRequest):
        query.rows(con, T0, T0 + 5000, 1000, 1800, q="!!! ???")


def test_rects_are_bounded():
    con = mkdb(":memory:")
    rng = random.Random(3)
    for i in range(40):
        lo = T0 + i * 1000
        add_session(con, f"claude-code:s{i}", lo, lo + 90000, rand_spans(rng, lo, lo + 90000, 400), project=f"p{i % 4}")
    r = query.rows(con, T0, T0 + 200000, 1400, 1800)
    assert r["rects"] <= query.RECT_BUDGET
    assert r["mode"] == "cols"


# ---------------------------------------------------------------- http


@pytest.fixture()
def server(tmp_path):
    path = tmp_path / "t.db"
    con = mkdb(path)
    add_session(con, "claude-code:R", T0, T0 + 5000, [("inference", T0, T0 + 600, "m")])
    con.commit()
    con.close()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(serve.App(str(path))))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def get(base, path):
    try:
        with urllib.request.urlopen(base + path) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_http_ok_and_static(server):
    s, b = get(server, f"/api/bins?t0={T0}&t1={T0 + 1000}&n=10")
    assert s == 200 and json.loads(b)["n"] == 10
    s, b = get(server, f"/api/rows?t0={T0}&t1={T0 + 1000}&width=800")
    assert s == 200 and json.loads(b)["projects"]
    s, b = get(server, "/")
    assert s == 200 and b"<canvas" in b
    assert get(server, "/api/meta")[0] == 200


@pytest.mark.parametrize(
    "path",
    [
        "/api/bins",
        "/api/bins?t0=abc&t1=2&n=3",
        f"/api/bins?t0={T0}&t1={T0 - 5}&n=3",
        f"/api/bins?t0={T0}&t1={T0 + 5}&n=0",
        f"/api/bins?t0={T0}&t1={T0 + 5}&n=99999",
        f"/api/bins?t0={T0}&t1=nan&n=3",
        f"/api/bins?t0={T0}&t1=inf&n=3",
        f"/api/bins?t0=1&t1={T0}&n=3",
        f"/api/bins?t0={T0}&t1={T0 + 100}&n=3&service=x'%3Bdrop%20table%20spans",
        f"/api/bins?t0={T0}&t1={T0 + 100}&n=3&q=" + "a" * 500,
        f"/api/bins?t0={T0}&t1={T0 + 100}&n=3&long=0",
        f"/api/rows?t0={T0}&t1={T0 + 100}&width=5",
        f"/api/children?t0={T0}&t1={T0 + 100}&width=500&roots=a%27%3Bb",
        f"/api/children?t0={T0}&t1={T0 + 100}&width=500",
        "/api/nope",
    ],
)
def test_http_bad_input_is_400_without_internals(server, path):
    s, b = get(server, path)
    text = b.decode().lower()
    assert s == 400, (path, s, text)
    assert "traceback" not in text and "sqlite" not in text and "select" not in text
    assert set(json.loads(b)) == {"error"}


def test_http_post_rejected_and_sql_injection_inert(server):
    req = urllib.request.Request(server + "/api/bins", method="POST", data=b"x")
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 405
    # a project value is only ever a bound parameter
    s, b = get(server, f"/api/rows?t0={T0}&t1={T0 + 100}&width=500&project=x%27%20OR%201%3D1%20--")
    assert s == 200 and json.loads(b)["projects"] == []
    s, b = get(server, f"/api/rows?t0={T0}&t1={T0 + 100}&width=500&q=%22%20OR%20%271%27%3D%271")
    assert s == 200  # FTS syntax in q is quoted into plain words, never interpreted


def test_missing_states_table_is_a_clean_error(tmp_path):
    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE sessions(sid)")
    c.commit()
    c.close()
    app = serve.App(str(path))
    with pytest.raises(query.BadRequest):
        app.api("/api/meta", {})
