import base64
import random
import shutil
import string

import pytest

from tix import db, mask
from tix.model import Msg, Session, write

needs_gitleaks = pytest.mark.skipif(not shutil.which("gitleaks"), reason="gitleaks not installed")
B64 = string.ascii_letters + string.digits + "+/"


def _fake(n, alphabet=string.ascii_letters + string.digits, seed=1):
    r = random.Random(seed)
    return "".join(r.choice(alphabet) for _ in range(n))


def _pat():
    return "ghp" + "_" + _fake(36)


def _session(sid, *texts):
    s = Session(sid=sid, service="x", vendor="v", source="t", native_id=sid, kind="interactive")
    for t in texts:
        s.add(Msg("2026-12-01T00:00:00Z", "user", "text", t, owner=True))
    return s


@needs_gitleaks
def test_write_masks_messages_title_and_search(tmp_path):
    con = db.connect(tmp_path / "t.db")
    tok = _pat()
    write(con, _session("x:1", f"token is {tok} ok", "nothing here"))
    rows = [r[0] for r in con.execute("SELECT text FROM messages ORDER BY seq")]
    assert rows == [f"token is <redacted:github-pat:{tok[-4:]}> ok", "nothing here"]
    assert tok not in con.execute("SELECT title FROM sessions").fetchone()[0]
    q = "SELECT count(*) FROM fts WHERE fts MATCH ?"
    assert con.execute(q, (f'"{tok}"',)).fetchone()[0] == 0


@needs_gitleaks
def test_store_masks_existing_rows_and_leaves_no_bytes(tmp_path, monkeypatch):
    p = tmp_path / "t.db"
    con = db.connect(p)
    tok = _pat()
    monkeypatch.setenv("TIX_MASK", "off")
    write(con, _session("x:1", f"token is {tok} ok", "plain words"))
    con.commit()
    monkeypatch.delenv("TIX_MASK")
    assert mask.store(con, dry_run=True)[1] == 2
    assert tok in con.execute("SELECT text FROM messages").fetchone()[0]
    counts, n = mask.store(con)
    assert n == 2 and counts["github-pat"] == 2
    assert mask.store(con)[1] == 0  # idempotent
    con.execute("INSERT INTO fts(fts) VALUES ('integrity-check')")
    assert con.execute("SELECT count(*) FROM fts WHERE fts MATCH 'plain'").fetchone()[0] == 1
    con.close()
    assert tok.encode() not in p.read_bytes()
    assert tok.lower().encode() not in p.read_bytes()


@pytest.mark.parametrize("nl", ["\n", "\\n"])
@pytest.mark.parametrize("end", [True, False])
def test_private_key_without_end_line(nl, end):
    head = "-----BEGIN OPENSSH " + "PRIVATE KEY-----"
    tail = "-----END OPENSSH " + "PRIVATE KEY-----"
    body = nl.join(_fake(70, B64, i) for i in range(4))
    text = f"cat key{nl}{head}{nl}{body}{nl}{tail if end else '…[truncated]'}"
    out = mask.texts([text], scanner=lambda t: [])[0]
    assert mask.PEM_MARK in out and body[:20] not in out and body[-20:] not in out


def test_prose_about_key_headers_is_kept():
    t = "look for `-----BEGIN OPENSSH " + "PRIVATE KEY-----` headers in the output"
    assert mask.texts([t], scanner=lambda t: []) == [t]


def test_match_spanning_messages_is_rescanned_alone():
    def scanner(t):
        return [("r", "aaa\n\nbbb")] if "aaa\n\nbbb" in t else []

    assert mask.texts(["aaa", "bbb"], scanner=scanner) == ["aaa", "bbb"]


def test_unlocatable_match_withholds_only_that_message():
    def scanner(t):
        return [("r", "decoded-elsewhere")] if "bad" in t else []

    assert mask.texts(["fine", "bad", "fine too"], scanner=scanner) == [
        "fine",
        mask.WITHHELD,
        "fine too",
    ]


def test_missing_gitleaks_writes_nothing(tmp_path, monkeypatch):
    con = db.connect(tmp_path / "t.db")
    monkeypatch.delenv("TIX_GITLEAKS", raising=False)
    monkeypatch.setattr(mask.shutil, "which", lambda _: None)
    with pytest.raises(mask.MaskError):
        write(con, _session("x:1", "hello"))
    assert con.execute("SELECT count(*) FROM messages").fetchone()[0] == 0


@needs_gitleaks
@pytest.mark.parametrize("cut", [None, 176, 177, 178, 179])
def test_pem_key_encoded_again_is_masked_even_when_cut(cut):
    # Config files hold keys as base64 of the PEM; gitleaks can't decode one cut at an odd length.
    pem = "-----BEGIN EC PRIVATE KEY-----\n" + _fake(160, B64) + "\n-----END EC PRIVATE KEY-----\n"
    key = base64.b64encode(pem.encode()).decode()[:cut]
    assert key[60:100] not in mask.texts([f"    key: {key}"])[0]
