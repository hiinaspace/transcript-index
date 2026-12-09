import json
import random
import sqlite3
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from tix import db, query, serve, states, util

T0 = 1_800_000_000.0  # synthetic epoch


def iso(t):
    return util.iso(t)


def mkdb(path):
    con = db.connect(path)
    return con


def add_session(
    con, sid, lo, hi, spans, parent=None, project="proj", title="t", service="claude-code"
):
    con.execute(
        "INSERT INTO sessions(sid, service, vendor, source, parent_sid, kind, title, started, ended, project)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            sid,
            service,
            "x",
            "x",
            parent,
            "subagent" if parent else "interactive",
            title,
            iso(lo),
            iso(hi),
            project,
        ),
    )
    for k, a, b, name in spans:
        con.execute(
            "INSERT INTO spans(sid, t0, t1, kind, name) VALUES (?,?,?,?,?)",
            (sid, iso(a), iso(b), k, name),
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
    rows = con.execute(
        "SELECT t0, t1, state, wlen FROM states WHERE sid='claude-code:a' ORDER BY t0"
    ).fetchall()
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
    ts = states.tspans(
        con.execute("SELECT sid, t0, t1, kind, name, ref, detail FROM spans").fetchall()
    )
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
    add_session(
        con, "claude-code:a", T0, T0 + 1000, [("inference", T0, T0 + 500, "m")], project="p1"
    )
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
    add_session(
        con,
        "claude-code:R",
        T0,
        T0 + 5000,
        [("inference", T0, T0 + 600, "m"), ("wait", T0 + 600, T0 + 5000, "S message")],
    )
    add_session(
        con,
        "claude-code:S1",
        T0 + 100,
        T0 + 700,
        [("tool", T0 + 100, T0 + 700, "Bash")],
        parent="claude-code:R",
    )
    add_session(
        con,
        "claude-code:Q",
        T0 + 10,
        T0 + 40,
        [("inference", T0 + 10, T0 + 40, "m")],
        project="other",
    )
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
    for i, (sid, text) in enumerate(
        [("claude-code:R", "alpha beta gamma"), ("claude-code:Q", "delta")]
    ):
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
        add_session(
            con,
            f"claude-code:s{i}",
            lo,
            lo + 90000,
            rand_spans(rng, lo, lo + 90000, 400),
            project=f"p{i % 4}",
        )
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


# ---------------------------------------------------------------- review follow-ups


def test_js_time_helpers_every_day():
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    r = subprocess.run(
        [node, str(Path(__file__).parent / "js" / "time_check.js")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_precedence_uses_original_span_start():
    """Bash starts first, Agent second, a window opens while both are open: `tix util` and
    the materialized states must both keep Bash (the earlier start), not tie on the clip."""
    con = mkdb(":memory:")
    spans = [("tool", T0 + 10, T0 + 500, "Bash"), ("tool", T0 + 20, T0 + 400, "Agent")]
    add_session(con, "claude-code:a", T0, T0 + 600, spans)
    ts = states.tspans(
        con.execute("SELECT sid, t0, t1, kind, name, ref, detail FROM spans").fetchall()
    )
    lo = util.epoch(iso(T0 + 100))
    hi = util.epoch(iso(T0 + 300))
    segs = util.partition(ts, lo, hi)
    assert [(s[2], s[3]) for s in segs] == [("tool", "Bash")]
    ser = query.bin_states(con, T0 + 100, T0 + 300, 1)
    want = dict(util.buckets(segs)[0])
    assert sum(ser["tool"]) * 200 == pytest.approx(want["tool"])
    row = con.execute(
        "SELECT name FROM states WHERE state='tool' AND t0 <= ? AND t1 >= ?",
        (util.epoch(iso(T0 + 150)), util.epoch(iso(T0 + 250))),
    ).fetchone()
    assert row[0] == "Bash"


def test_bins_full_precision():
    con = mkdb(":memory:")
    add_session(con, "claude-code:a", T0, T0 + 86400, [("inference", T0 + 100, T0 + 120, "m")])
    r = query.bins(con, T0, T0 + 86400, 1, 1800)
    assert sum(r["series"]["inference"]) * r["w"] == pytest.approx(20.0, abs=1e-6)


def test_dense_rows_respect_rect_budget():
    con = mkdb(":memory:")
    rng = random.Random(5)  # noqa: F841
    k = 0
    for pj in range(12):
        for i in range(40):  # noqa: B007
            sp = [
                (
                    "inference" if j % 2 else "tool",
                    T0 + j * 400,
                    T0 + j * 400 + 400,
                    "m" if j % 2 else "Bash",
                )
                for j in range(20)
            ]
            add_session(con, f"claude-code:d{k}", T0, T0 + 8000, sp, project=f"p{pj}")
            k += 1
    r = query.rows(con, T0, T0 + 8000, 1600, 1800, max_rows=400, per_project=400)
    assert r["rects"] <= query.RECT_BUDGET
    assert (
        sum(len(x["iv"]) + len(x["sub"]) for p in r["projects"] for x in p["rows"])
        <= query.RECT_BUDGET
    )


def test_malformed_span_timestamp_does_not_abort_ingest():
    from tix import model

    con = mkdb(":memory:")
    s = model.Session(
        sid="claude-code:bad",
        service="claude-code",
        vendor="anthropic",
        source="cc-jsonl",
        native_id="bad",
        kind="interactive",
    )
    s.add(model.Msg(role="user", kind="text", text="synthetic searchable zebra", ts=iso(T0)))
    s.add(model.Msg(role="assistant", kind="text", text="reply", ts=iso(T0 + 100)))
    s.spans = [
        model.Span(iso(T0 + 1), iso(T0 + 50), "inference", "m"),
        model.Span("not-a-time", "also bad", "tool", "Bash"),
    ]
    model.write(con, s)
    assert (
        con.execute("SELECT count(*) FROM messages WHERE sid='claude-code:bad'").fetchone()[0] == 2
    )
    assert (
        con.execute(
            "SELECT count(*) FROM states WHERE sid='claude-code:bad' AND state='inference'"
        ).fetchone()[0]
        == 1
    )


def test_host_header_checked(tmp_path):
    path = tmp_path / "t.db"
    con = mkdb(path)
    con.commit()
    con.close()
    srv = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        serve.make_handler(
            serve.App(str(path)), serve.allowed_hosts("127.0.0.1", ["viewer.example"])
        ),
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    def req(host, p="/api/meta"):
        r = urllib.request.Request(f"http://127.0.0.1:{port}{p}", headers={"Host": host})
        try:
            with urllib.request.urlopen(r) as x:
                return x.status
        except urllib.error.HTTPError as e:
            return e.code

    try:
        for h in (
            "localhost",
            f"localhost:{port}",
            "127.0.0.1",
            "[::1]:9",
            "viewer.example:8765",
            "VIEWER.example",
        ):
            assert req(h) != 403, h
        for h in (
            "evil.example",
            "evil.example:80",
            "127.0.0.1.evil.example",
            "",
            "localhost.evil.test",
        ):
            assert req(h) == 403, h
            assert req(h, "/") == 403, h
    finally:
        srv.shutdown()


def test_too_many_query_fields_is_400(server):
    qs = "&".join(f"a{i}=1" for i in range(60))
    s, b = get(server, f"/api/bins?t0={T0}&t1={T0 + 5}&n=3&{qs}")
    assert s == 400 and "traceback" not in b.decode().lower()


def test_states_status_on_old_store(tmp_path, capsys):
    from types import SimpleNamespace

    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE sessions(sid)")
    c.commit()
    c.close()
    con = db.connect(path, readonly=True)
    assert states.cmd_states(SimpleNamespace(rebuild=False, days=None), con) == 0
    assert "rebuild" in capsys.readouterr().out


def test_filtered_tokens_include_usage_only_sessions():
    con = mkdb(":memory:")
    con.execute(
        "INSERT INTO sessions(sid, service, vendor, source, started, ended, project) VALUES"
        " ('agentsview:u','claude-code','x','agentsview',?,?,'pz')",
        (iso(T0), iso(T0 + 1000)),
    )
    con.execute(
        "INSERT INTO usage(usage_key, sid, ts, input, cache_read, cache_write, output) VALUES ('u1','agentsview:u',?,7,0,0,9)",
        (iso(T0 + 100),),
    )
    r = query.bins(con, T0, T0 + 1000, 2, 1800, project="pz")
    assert r["tokens"]["output"] == [9, 0]
    r = query.bins(con, T0, T0 + 1000, 2, 1800, service=["claude-code"])
    assert r["tokens"]["output"] == [9, 0]


def test_fts_limit_counts_sessions_not_messages(monkeypatch):
    con = build_rows_db()
    for i in range(30):  # one session with many matching messages, then another session
        con.execute(
            "INSERT INTO messages(sid, seq, ts, role, kind, text) VALUES ('claude-code:R',?,?,'user','text','common word')",
            (i, iso(T0 + 20)),
        )
    con.execute(
        "INSERT INTO messages(sid, seq, ts, role, kind, text) VALUES ('claude-code:Q',0,?,'user','text','common word')",
        (iso(T0 + 20),),
    )
    monkeypatch.setattr(query, "FTS_MAX_SESSIONS", 5)
    hit = query.fts_sessions(con, "common word", T0, T0 + 5000)
    assert {"claude-code:R", "claude-code:Q"} <= hit


def test_rows_summaries_cover_visible_window_only():
    con = mkdb(":memory:")
    # active 0..100 (before the visible window) and 1000..1100 (inside); window padded by 500 each side
    add_session(
        con, "claude-code:early", T0, T0 + 1000, [("inference", T0, T0 + 100, "m")], project="a"
    )
    add_session(
        con,
        "claude-code:vis",
        T0,
        T0 + 2000,
        [("inference", T0 + 1000, T0 + 1100, "m")],
        project="b",
    )
    r = query.rows(con, T0 + 500, T0 + 2500, 1000, 1800, v0=T0 + 1000, v1=T0 + 2000)
    names = {p["name"]: p for p in r["projects"]}
    assert "a" not in names  # ended before the visible window
    assert names["b"]["wall"] == 100 and names["b"]["agent"] == 100
    assert r["threads"] == 1


def test_rows_selection_metrics_use_whole_tree():
    con = mkdb(":memory:")
    # the root only waits; its subagent works for 800 s, 300 of them inside the selection
    add_session(con, "claude-code:R", T0, T0 + 5000, [("tool", T0, T0 + 5000, "Agent")])
    add_session(
        con,
        "claude-code:S",
        T0 + 100,
        T0 + 900,
        [("inference", T0 + 100, T0 + 900, "m")],
        parent="claude-code:R",
    )
    r = query.rows(con, T0, T0 + 5000, 1000, 1800, sel=(T0 + 600, T0 + 3000))
    p = r["projects"][0]
    assert (p["sw"], p["sa"]) == (300, 300)
    assert (p["rows"][0]["sw"], p["rows"][0]["sa"]) == (300, 300)
    r = query.rows(con, T0, T0 + 5000, 1000, 1800)
    assert "sw" not in r["projects"][0]
    k = query.children(con, ["claude-code:R"], T0, T0 + 5000, 1000, 1800, sel=(T0, T0 + 200))[
        "children"
    ]["claude-code:R"]
    assert (k[0]["sw"], k[0]["sa"]) == (100, 100)


def test_selection_params_validated(server):
    ok = f"/api/rows?t0={T0}&t1={T0 + 1000}&width=500&s0={T0 + 10}&s1={T0 + 200}"
    s, b = get(server, ok)
    assert s == 200 and json.loads(b)["projects"][0]["sw"] >= 0
    for bad in (
        f"&s0={T0 + 10}",
        f"&s0={T0 + 50}&s1={T0 + 40}",
        "&s0=x&s1=2",
        "&day=2026-11-19&lod=nope",
    ):
        s, b = get(server, f"/api/rows?t0={T0}&t1={T0 + 1000}&width=500{bad}")
        assert s == 400, bad
        assert set(json.loads(b)) == {"error"}


def test_level_thresholds_and_pin():
    assert query.level_for(query.COARSE_MIN_SPP) == "coarse"
    assert query.level_for(query.COARSE_MIN_SPP - 1) == "medium"
    assert query.level_for(query.FINE_MAX_SPP) == "medium"
    assert query.level_for(query.FINE_MAX_SPP - 1) == "fine"
    assert query.level_for(1e6, "fine") == "fine" and query.level_for(1, "coarse") == "coarse"
    assert query.level_for(1, "bogus") == "fine"


def build_year_db(n_projects=6, per=40):
    con = mkdb(":memory:")
    rng = random.Random(3)
    k = 0
    for pj in range(n_projects + 1):
        for _ in range(per):
            a = T0 + rng.uniform(0, 60 * 86400)
            sp = [("inference", a, a + 600, "m"), ("tool", a + 600, a + 1500, "Bash")]
            add_session(
                con,
                f"claude-code:y{k}",
                a,
                a + 2000,
                sp,
                project=None if pj == n_projects else f"p{pj}",
            )
            k += 1
    return con


ROOMS = [
    {"slug": "b", "title": "Second", "order": 2.0, "projects": ["p3", "p4", "p0"]},
    {"slug": "a", "title": "First", "order": 1.0, "projects": ["p0", "p1", "ghost"]},
]


def test_coarse_level_groups_rooms_and_projects():
    con = build_year_db()
    r = query.rows(
        con, T0, T0 + 60 * 86400, 1500, 1800, rooms=sorted(ROOMS, key=lambda x: x["order"])
    )
    assert r["level"] == "coarse" and "projects" not in r
    titles = [x["title"] for x in r["rooms"]]
    assert titles == ["First", "Second", "(other)", "(no project)"]
    by = {x["title"]: [p["name"] for p in x["projects"]] for x in r["rooms"]}
    assert set(by["First"]) == {"p0", "p1"} and set(by["Second"]) == {
        "p3",
        "p4",
    }  # p0 only in its first room
    assert set(by["(other)"]) == {"p2", "p5"} and by["(no project)"] == ["(no project)"]
    for room in r["rooms"]:
        assert room["wall"] <= room["wall_sum"] + 1 and room["agent"] == sum(
            p["agent"] for p in room["projects"]
        )
        for p in room["projects"]:
            assert p["iv"] and all(len(v) == 4 and v[3] in (1, 2, 3, 4) for v in p["iv"])
            assert p["wall"] > 0 and p["roots"] > 0
    assert (
        r["rects"]
        == sum(len(p["iv"]) for x in r["rooms"] for p in x["projects"])
        <= query.COARSE_BUDGET
    )


def test_coarse_without_rooms_is_one_all_room():
    con = build_year_db(3, 5)
    r = query.rows(con, T0, T0 + 60 * 86400, 1500, 1800)
    assert [x["title"] for x in r["rooms"]] == ["(all)"]
    assert len(r["rooms"][0]["projects"]) == 4


def test_coarse_hours_equal_medium_hours_and_selection_matches():
    con = build_year_db(3, 20)
    lo, hi = T0, T0 + 60 * 86400
    sel = (T0 + 10 * 86400, T0 + 20 * 86400)
    c = query.rows(con, lo, hi, 1500, 1800, sel=sel)
    m = query.rows(con, lo, hi, 1500, 1800, lod="medium", sel=sel)
    assert c["level"] == "coarse" and m["level"] == "medium"
    cp = {p["name"]: p for x in c["rooms"] for p in x["projects"]}
    mp = {p["name"]: p for p in m["projects"]}
    assert set(cp) == set(mp)
    for n in cp:
        for key in ("wall", "agent", "sw", "sa", "roots"):
            assert cp[n][key] == mp[n][key], (n, key)


def test_coarse_runs_conserve_activity():
    con = build_year_db(2, 30)
    r = query.rows(con, T0, T0 + 60 * 86400, 1500, 1800, lod="coarse")
    cs = r["cs"]
    # every active second of a project lies in a run (runs never invent or lose columns)
    for room in r["rooms"]:
        for p in room["projects"]:
            cols = {c for a, b, _k, _l in p["iv"] for c in range(a, b)}
            segs = con.execute(
                "SELECT t0, t1 FROM states WHERE state IN ('inference','tool') AND sid IN"
                " (SELECT sid FROM sessions WHERE coalesce(project, '(no project)') = ?)",
                (p["name"],),
            ).fetchall()
            want = {int((a - T0) // cs) for a, b in segs} | {
                int((b - T0 - 1e-6) // cs) for a, b in segs
            }
            assert want <= cols, p["name"]


def test_coarse_rows_respect_budget(monkeypatch):
    monkeypatch.setattr(query, "COARSE_BUDGET", 60)
    con = build_year_db(8, 30)
    r = query.rows(con, T0, T0 + 60 * 86400, 2000, 1800)
    assert r["level"] == "coarse" and 0 < r["rects"] <= 60


def test_lod_pin_changes_response_shape():
    con = build_rows_db()
    assert "rooms" in query.rows(con, T0, T0 + 5000, 1000, 1800, lod="coarse")
    assert query.rows(con, T0, T0 + 5000, 1000, 1800, lod="medium")["mode"] == "cols"
    assert query.rows(con, T0, T0 + 5000, 1000, 1800, lod="fine")["mode"] == "raw"


def write_vault(root):
    d = root / "desk" / "rooms"
    d.mkdir(parents=True)
    (d / "alpha.md").write_text(
        "---\ntitle: Alpha room\norder: 2\nprojects: [p1, \"p2\", 'p-3']\nsurfaces:\n  - {label: x, image: y}\nupdated: 2026-01-01\n---\nbody\nprojects: [nope]\n"
    )
    (d / "beta.md").write_text("---\ntitle: Beta\norder: 1\nprojects: [q1]\n---\n")
    (d / "empty.md").write_text("---\ntitle: No projects\norder: 0\n---\n")
    (d / "plain.md").write_text("no frontmatter\n")
    (d / "noorder.md").write_text("---\nprojects: [z]\n---\n")
    return root


def test_rooms_parser_and_ordering(tmp_path):
    from tix import rooms

    got = rooms.load_rooms(write_vault(tmp_path))
    assert [r["slug"] for r in got] == ["beta", "alpha", "noorder"]
    assert got[1] == {
        "slug": "alpha",
        "title": "Alpha room",
        "order": 2.0,
        "projects": ["p1", "p2", "p-3"],
    }
    assert got[2]["title"] == "noorder" and got[2]["projects"] == ["z"]
    assert rooms.load_rooms(tmp_path / "missing") == [] and rooms.load_rooms(None) == []
    assert rooms.parse_front("projects: [a]") == {}  # no fence
    assert rooms.vault_path("/x/y") == Path("/x/y")


def test_meta_serves_rooms_and_thresholds(tmp_path):
    vault = write_vault(tmp_path / "vault")
    path = tmp_path / "m.db"
    con = mkdb(path)
    add_session(
        con, "claude-code:R", T0, T0 + 5000, [("inference", T0, T0 + 600, "m")], project="p1"
    )
    con.commit()
    con.close()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(serve.App(str(path), vault)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        meta = json.loads(get(base, "/api/meta")[1])
        assert [r["slug"] for r in meta["rooms"]] == ["beta", "alpha", "noorder"]
        assert meta["lod"]["levels"] == ["coarse", "medium", "fine"]
        r = json.loads(get(base, f"/api/rows?t0={T0}&t1={T0 + 90 * 86400}&width=1200")[1])
        assert [x["title"] for x in r["rooms"]] == ["Alpha room"]
        (vault / "desk" / "rooms" / "alpha.md").write_text(
            "---\ntitle: Renamed\norder: 1\nprojects: [p1]\n---\n"
        )
        r = json.loads(get(base, f"/api/rows?t0={T0}&t1={T0 + 90 * 86400}&width=1200")[1])
        assert [x["title"] for x in r["rooms"]] == [
            "Renamed"
        ]  # edits invalidate the response cache
    finally:
        srv.shutdown()


def test_no_vault_gives_no_rooms(server):
    assert json.loads(get(server, "/api/meta")[1])["rooms"] == []


# ---- regressions from the outside review of the viewer


def _sel_db():
    con = mkdb(":memory:")
    # A: root waits on a subagent that works inside the selection; ends long before the far window
    add_session(
        con, "claude-code:A", T0, T0 + 10000, [("tool", T0, T0 + 10000, "Agent")], project="pa"
    )
    add_session(
        con,
        "claude-code:A1",
        T0 + 500,
        T0 + 5000,
        [("inference", T0 + 1000, T0 + 3000, "m")],
        parent="claude-code:A",
        project="pa",
    )
    # B: same project, active only far away, so the project is visible in the far window
    far = T0 + 500000
    add_session(
        con,
        "claude-code:B",
        far,
        far + 3000,
        [("inference", far + 100, far + 900, "m")],
        project="pa",
    )
    return con, far


@pytest.mark.parametrize("lod", ["medium", "coarse"])
def test_selection_metrics_independent_of_visible_window(lod):
    con, far = _sel_db()
    sel = (T0 + 500, T0 + 4000)  # the subagent works 2000 s of it
    near = query.rows(con, T0, T0 + 20000, 1000, 1800, sel=sel, lod=lod)
    away = query.rows(con, far - 5000, far + 5000, 1000, 1800, sel=sel, lod=lod)

    def proj(r):
        ps = r["projects"] if "projects" in r else [p for x in r["rooms"] for p in x["projects"]]
        return next(p for p in ps if p["name"] == "pa")

    assert (proj(near)["sw"], proj(near)["sa"]) == (2000, 2000)
    assert (proj(away)["sw"], proj(away)["sa"]) == (2000, 2000)
    if lod == "medium":
        assert [(x["sw"], x["sa"]) for x in proj(away)["rows"]] == [
            (0, 0)
        ]  # row B: nothing in the selection
    # the row of the tree itself, with its subagent outside the padded/visible window
    r = query.rows(
        con, T0 + 6000, T0 + 9000, 1000, 1800, sel=sel, lod="medium", v0=T0 + 6000, v1=T0 + 9000
    )
    assert [p["name"] for p in r["projects"]] == ["pa"]
    assert (r["projects"][0]["rows"][0]["sw"], r["projects"][0]["rows"][0]["sa"]) == (2000, 2000)


def test_children_selection_metrics_independent_of_window():
    con, _ = _sel_db()
    sel = (T0 + 500, T0 + 4000)
    a = query.children(con, ["claude-code:A"], T0, T0 + 20000, 1000, 1800, sel=sel)["children"][
        "claude-code:A"
    ]
    b = query.children(con, ["claude-code:A"], T0 + 2000, T0 + 4000, 1000, 1800, sel=sel)[
        "children"
    ]["claude-code:A"]
    assert (a[0]["sw"], a[0]["sa"]) == (b[0]["sw"], b[0]["sa"]) == (2000, 2000)


def test_coarse_counts_root_when_only_subagent_is_active():
    con, _ = _sel_db()
    r = query.rows(con, T0, T0 + 20000, 1000, 1800, lod="coarse")
    p = next(p for x in r["rooms"] for p in x["projects"])
    assert (p["roots"], p["n_sub"]) == (1, 1)
    m = query.rows(con, T0, T0 + 20000, 1000, 1800, lod="medium")["projects"][0]
    assert (m["roots"], m["n_sub"]) == (1, 1)


def test_room_projects_deduplicated_in_order():
    got = query.assign_rooms(
        ["p0", "p1"],
        [{"slug": "r", "title": "R", "order": 1.0, "projects": ["p1", "p0", "p1", "p0"]}],
    )
    assert [(r["slug"], n) for r, n in got] == [("r", ["p1", "p0"])]
    con = build_year_db(2, 5)
    r = query.rows(
        con,
        T0,
        T0 + 60 * 86400,
        1500,
        1800,
        rooms=[{"slug": "r", "title": "R", "order": 1.0, "projects": ["p0", "p0"]}],
    )
    room = next(x for x in r["rooms"] if x["slug"] == "r")
    assert [p["name"] for p in room["projects"]] == ["p0"]
    assert room["agent"] == room["projects"][0]["agent"]


def test_fallback_room_ids_do_not_collide_with_vault_rooms():
    con = build_year_db(3, 5)
    vault_rooms = [
        {"slug": "other", "title": "Real other", "order": 1.0, "projects": ["p0"]},
        {"slug": "no-project", "title": "Real none", "order": 2.0, "projects": ["p1"]},
    ]
    r = query.rows(con, T0, T0 + 60 * 86400, 1500, 1800, rooms=vault_rooms)
    ids = [x["id"] for x in r["rooms"]]
    assert len(ids) == len(set(ids)) == 4
    assert {x["title"] for x in r["rooms"]} == {
        "Real other",
        "Real none",
        "(other)",
        "(no project)",
    }


def test_non_finite_room_order_falls_back(tmp_path):
    from tix import rooms

    d = tmp_path / "desk" / "rooms"
    d.mkdir(parents=True)
    for name, val in (("a", "nan"), ("b", "Infinity"), ("c", "1e999"), ("d", "-inf"), ("e", "3")):
        (d / f"{name}.md").write_text(f"---\norder: {val}\nprojects: [p]\n---\n")
    got = {r["slug"]: r["order"] for r in rooms.load_rooms(tmp_path)}
    assert got == {"a": 1e9, "b": 1e9, "c": 1e9, "d": 1e9, "e": 3.0}
    json.dumps(got, allow_nan=False)


def test_coarse_thread_count_precedes_project_cap(monkeypatch):
    con = build_year_db(5, 4)
    monkeypatch.setattr(query, "COARSE_MAX_PROJECTS", 2)
    capped = query.rows(con, T0, T0 + 60 * 86400, 1500, 1800)
    monkeypatch.setattr(query, "COARSE_MAX_PROJECTS", 100)
    full = query.rows(con, T0, T0 + 60 * 86400, 1500, 1800)
    assert capped["more_projects"] == 4 and capped["threads"] == full["threads"] > 0


def test_token_free_bins_skip_usage_session_resolution(monkeypatch):
    con = build_rows_db()
    calls = []
    real = query.window_threads
    monkeypatch.setattr(
        query,
        "window_threads",
        lambda c, a, b, require_states=True: (
            calls.append(require_states) or real(c, a, b, require_states)
        ),
    )
    query.bins(con, T0, T0 + 5000, 10, 1800, project="proj", with_tokens=False)
    assert calls == [True]
    calls.clear()
    query.bins(con, T0, T0 + 5000, 10, 1800, project="proj")
    assert calls == [True, False]
