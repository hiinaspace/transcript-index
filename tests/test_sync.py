import http.client
import threading
from http.server import ThreadingHTTPServer

import pytest

from tix import cli, db, find, mask, serve, sync
from tix.model import Msg, Session, Usage, write

READ, PUSH = "read-" + "r" * 20, "push-" + "p" * 20


@pytest.fixture(autouse=True)
def _no_gitleaks(monkeypatch):
    monkeypatch.setattr(mask, "scan", lambda t: [])
    monkeypatch.setattr(mask.texts, "__defaults__", (None, lambda t: mask.scan(t)))
    monkeypatch.setattr(mask.tree, "__defaults__", (lambda t: mask.scan(t),))


def _add(con, sid, *texts, project=None, usage=None):
    s = Session(sid, "codex", "openai", "t", sid, "interactive", title=f"title {sid}")
    for i, t in enumerate(texts):
        s.add(Msg(f"2026-12-01T00:00:{i:02}Z", "user", "text", t, owner=i == 0))
    if usage:
        s.usage = {usage: Usage(usage, "2026-12-01T00:00:00Z", "m", None, input=5)}
    write(con, s)
    if project:
        con.execute("UPDATE sessions SET project=? WHERE sid=?", (project, sid))
    con.commit()


@pytest.fixture
def pair(tmp_path):
    main = db.connect(tmp_path / "main.db")
    copy = tmp_path / "copy.db"
    db.connect(copy).close()
    app = serve.App(str(copy), None, READ, PUSH)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield main, copy, f"http://127.0.0.1:{srv.server_address[1]}", app
    srv.shutdown()
    srv.server_close()


def _dump(con):
    out = {
        "sessions": con.execute(
            f"SELECT sid,{','.join(sync.SESSION)} FROM sessions ORDER BY 1"
        ).fetchall()
    }
    for t, cols in sync.TABLES.items():
        out[t] = con.execute(f"SELECT sid,{','.join(cols)} FROM {t} ORDER BY 1,2,3").fetchall()
    out["quota"] = con.execute("SELECT * FROM quota ORDER BY 1").fetchall()
    return {k: [tuple(r) for r in v] for k, v in out.items()}


def _same(main, copy):
    con = db.connect(copy, readonly=True)
    assert _dump(main) == _dump(con)
    con.close()


def test_push_copies_then_sends_only_changes(pair):
    main, copy, url, _ = pair
    _add(main, "x:1", "alpha beta", "line sep inside", project="p", usage="u1")
    _add(main, "x:2", "gamma")
    main.execute("INSERT INTO quota(at, week_all) VALUES ('2026-12-01', 3.5)")
    main.commit()
    assert sync.push(main, url, PUSH) == 2
    _same(main, copy)
    assert sync.push(main, url, PUSH) == 0
    _add(main, "x:2", "gamma", "delta")
    main.execute("UPDATE sessions SET project='q' WHERE sid='x:1'")
    main.commit()
    assert sync.push(main, url, PUSH) == 2
    _same(main, copy)
    main.execute("UPDATE sessions SET project='q' WHERE sid='x:1'")  # same value: not a change
    main.commit()
    assert sync.push(main, url, PUSH) == 0


def test_push_carries_deletes_and_search_follows(pair):
    main, copy, url, _ = pair
    _add(main, "x:1", "zebra")
    sync.push(main, url, PUSH)
    con = db.connect(copy, readonly=True)
    assert find.search(con, "zebra")["total"] == 1
    db.drop_session(main, "x:1")
    main.commit()
    assert sync.push(main, url, PUSH) == 1
    assert find.search(con, "zebra")["total"] == 0
    _same(main, copy)


def test_many_batches_and_a_broken_one_changes_nothing(pair, monkeypatch):
    main, copy, url, _ = pair
    for i in range(7):
        _add(main, f"x:{i}", "word " * 50)
    monkeypatch.setattr(sync.batches, "__defaults__", (300,))
    bodies = list(sync.batches(main, 0))
    assert len(bodies) > 3
    with pytest.raises(sync.SyncError, match="400"):
        sync.call(f"{url}/api/push", PUSH, bodies[0][:-20])
    con = db.connect(copy, readonly=True)
    assert con.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
    with pytest.raises(sync.Conflict):
        sync.call(f"{url}/api/push", PUSH, bodies[1])
    assert sync.push(main, url, PUSH) == 7
    _same(main, copy)


def test_existing_index_is_seeded_once(tmp_path):
    p = tmp_path / "old.db"
    con = db.connect(p)
    _add(con, "x:1", "hello")
    con.executescript("DROP TABLE changes; DELETE FROM meta;")
    con.close()
    con = db.connect(p)
    assert [r[0] for r in con.execute("SELECT sid FROM changes")] == ["x:1"]
    sid = sync.source_id(con)
    con.close()
    assert sync.source_id(db.connect(p)) == sid


def test_mask_marks_edited_sessions_changed(tmp_path, monkeypatch):
    con = db.connect(tmp_path / "t.db")
    _add(con, "x:1", "has SECRETVALUE1234567 in it")
    top = con.execute("SELECT max(n) FROM changes").fetchone()[0]
    monkeypatch.setattr(mask, "scan", lambda t: [("r", "SECRETVALUE1234567")] * ("SECRETV" in t))
    assert mask.store(con)[1] == 1
    assert con.execute("SELECT max(n) FROM changes").fetchone()[0] > top


def _req(url, path, token=None, method="GET", body=None, **headers):
    c = http.client.HTTPConnection(url.removeprefix("http://"), timeout=10)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    c.request(method, path, body=body, headers=headers)
    r = c.getresponse()
    out = r.status, r.read(), r.headers
    c.close()
    return out


def test_tokens_guard_everything(pair):
    main, _, url, app = pair
    _add(main, "x:1", "private words")
    sync.push(main, url, PUSH)
    assert _req(url, "/healthz")[0] == 200
    paths = ["/", "/search", "/app.js", "/search.js", "/api/meta", "/api/search?q=private"]
    paths += ["/api/session?sid=x:1", "/api/context?sid=x:1&seq=0", "/api/recent", "/api/coverage"]
    for p in paths:
        for tok in (None, PUSH, "wrong"):
            status, body, _h = _req(url, p, tok)
            assert status == 401 and b"private words" not in body, p
    for tok in (None, READ, "wrong"):
        assert _req(url, "/api/push?source=a", tok)[0] == 401
        assert _req(url, "/api/push", tok, "POST", b"x")[0] == 401
    assert b"private" in _req(url, "/api/search?q=private", READ)[1]
    assert _req(url, "/login", method="POST", body="wrong")[0] == 401
    status, _b, h = _req(url, "/login", method="POST", body=READ)
    cookie = h["Set-Cookie"]
    assert status == 200 and READ not in cookie
    assert all(x in cookie for x in ("HttpOnly", "Secure", "SameSite=Strict"))
    assert _req(url, "/search", Cookie=cookie.split(";")[0])[0] == 200
    assert _req(url, "/search", Cookie=f"{serve.COOKIE}=nope")[0] == 401
    app.push_token = ""
    assert _req(url, "/api/push?source=a", PUSH)[0] == 401


def test_text_is_masked_again_on_the_way_out(pair, monkeypatch):
    main, _, url, _app = pair
    _add(main, "x:1", "find LATECAUGHT9876543 here")
    sync.push(main, url, PUSH)
    monkeypatch.setattr(mask, "scan", lambda t: [("r", "LATECAUGHT9876543")] * ("LATEC" in t))
    for p in ("/api/session?sid=x:1", "/api/context?sid=x:1&seq=0", "/api/search?q=find"):
        status, body, _h = _req(url, p, READ)
        assert status == 200 and b"LATECAUGHT" not in body and b"<redacted:r:6543>" in body, p

    def broken(t):
        raise mask.MaskError("down")

    monkeypatch.setattr(mask, "scan", broken)
    status, body, _h = _req(url, "/api/session?sid=x:1", READ)
    assert status == 503 and b"find" not in body


def test_text_needs_token_off_loopback(tmp_path):
    p = tmp_path / "t.db"
    _add(db.connect(p), "x:1", "words")
    assert serve.App(str(p)).text is False


def test_cli_remote_matches_local(pair, tmp_path, monkeypatch, capsys):
    main, _, url, _app = pair
    _add(main, "x:1", "alpha one", "reply two", project="p")
    _add(main, "x:2", "alpha three")
    sync.push(main, url, PUSH)
    tok = tmp_path / "tok"
    tok.write_text(READ + "\n")
    monkeypatch.setenv("TIX_TOKEN_FILE", str(tok))
    dbp = str(tmp_path / "main.db")
    for argv in (
        ["search", "alpha"],
        ["search", "alpha", "--owner", "--jsonl"],
        ["search", "--project", "p", "--recent"],
        ["context", "x:1", "0"],
    ):
        cli.main(["--db", dbp, *argv])
        local = capsys.readouterr().out
        cli.main(["--db", "/nonexistent", *argv, "--server", url])
        assert capsys.readouterr().out == local and local
    with pytest.raises(SystemExit, match="no session"):
        cli.main(["context", "x:9", "0", "--server", url])


def test_page_walks_a_session(tmp_path):
    con = db.connect(tmp_path / "t.db")
    _add(con, "x:1", *[f"m{i}" for i in range(10)])
    a = find.page(con, "x:1", 4, 3)
    assert [m["text"] for m in a["messages"]] == ["m4", "m5", "m6"]
    assert a["earlier"] and a["later"]
    b = find.page(con, "x:1", 4, 6, back=True)
    assert [m["text"] for m in b["messages"]] == ["m0", "m1", "m2", "m3"]
    assert not b["earlier"] and b["later"]
