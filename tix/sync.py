"""Send changed sessions from the main index to a server's copy over HTTP.

The sender keeps `changes`: triggers give a session a new, higher number whenever its row changes.
The server remembers the highest number applied from each source index, so a push resumes where the
last one stopped, a retry is harmless, and a rebuilt source (new id) sends everything again. Rows
are copied as they are; the server never parses logs.

The sender also notes in `meta` the highest number it has offered each server. A server that is past
that has seen a later state of this index than the index itself holds, so the index was restored from
a backup: it takes a new id and sends everything again.

Body: gzip JSON lines. First {"source", "from", "to"}, then one record per session, with null for
one that was deleted. The server applies a body in one transaction or not at all.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import secrets
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Iterator
from pathlib import Path

BATCH_BYTES = 8_000_000
MAX_BODY = 64_000_000  # compressed
MAX_RAW = 150_000_000  # applying a body takes about 3.5 times this in memory
TABLES = {
    "messages": ("seq", "ts", "role", "kind", "model", "effort", "text", "owner", "usage_key"),
    "usage": (
        *("usage_key", "ts", "model", "effort", "input", "cache_read", "cache_write", "output"),
        *("reasoning", "turn_kind", "turn"),
    ),
    "spans": ("t0", "t1", "kind", "name", "ref", "detail"),
    "states": ("t0", "t1", "state", "name", "wlen"),
}
SESSION = (
    *("service", "vendor", "source", "native_id", "parent_sid", "kind", "host", "cwd", "title"),
    *("started", "ended", "project", "map_how", "hint", "paths", "file", "n_msgs"),
)
QUOTA = ("at", "week_all", "week_fable", "resets", "week_start", "codex_week", "codex_5h", "raw")


class SyncError(RuntimeError):
    """The push was refused or malformed."""


class Unavailable(SyncError):
    """No server answered, or it is failing; asking later or elsewhere may work."""


class Conflict(SyncError):
    """The server is not where the sender thought: read its position again."""


def source_id(con: sqlite3.Connection) -> str:
    return con.execute("SELECT value FROM meta WHERE key='source_id'").fetchone()[0]


def record(con: sqlite3.Connection, sid: str) -> dict:
    s = con.execute(f"SELECT {','.join(SESSION)} FROM sessions WHERE sid=?", (sid,)).fetchone()
    if s is None:
        return {"sid": sid, "session": None}
    out: dict = {"sid": sid, "session": list(s)}
    for t, cols in TABLES.items():
        order = "seq" if t == "messages" else "rowid"
        rows = con.execute(f"SELECT {','.join(cols)} FROM {t} WHERE sid=? ORDER BY {order}", (sid,))
        out[t] = [list(r) for r in rows]
    return out


def _pack(head: dict, lines: list[str], what: str) -> bytes:
    raw = "\n".join([json.dumps(head), *lines]).encode()
    body = gzip.compress(raw, 3)
    if len(raw) > MAX_RAW or len(body) > MAX_BODY:
        raise SyncError(f"{what} is too large to push ({len(raw):,} bytes)")
    return body


def _quota(con: sqlite3.Connection) -> list[list]:
    return [list(r) for r in con.execute(f"SELECT {','.join(QUOTA)} FROM quota ORDER BY at")]


def quota_digest(con: sqlite3.Connection) -> str:
    return hashlib.sha256(json.dumps(_quota(con)).encode()).hexdigest()


def batches(
    con: sqlite3.Connection, after: int, limit: int = BATCH_BYTES, upto: int = 2**62
) -> Iterator[bytes]:
    src = source_id(con)
    start, last, lines, size = after, after, [], 0

    def body() -> bytes:
        return _pack({"source": src, "from": start, "to": last}, lines, "a batch")

    rows = "SELECT n, sid FROM changes WHERE n > ? AND n <= ? ORDER BY n"
    for n, sid in con.execute(rows, (after, upto)):
        line = json.dumps(record(con, sid), separators=(",", ":"))
        if lines and size + len(line) > limit:  # a large session travels alone
            yield body()
            start, lines, size = last, [], 0
        if len(line) > limit:
            yield _pack({"source": src, "from": start, "to": n}, [line], f"session {sid}")
            start = last = n
            continue
        lines.append(line)
        size += len(line)
        last = n
    if lines:
        yield body()


def position(con: sqlite3.Connection, source: str) -> int:
    r = con.execute("SELECT n FROM peers WHERE source=?", (source,)).fetchone()
    return r[0] if r else 0


def _lines(body: bytes) -> list[str]:
    with gzip.GzipFile(fileobj=io.BytesIO(body)) as f:
        raw = f.read(MAX_RAW + 1)
    if len(raw) > MAX_RAW:
        raise SyncError("body too large")
    # Not splitlines(): text may hold U+2028 and friends, which JSON leaves unescaped.
    return raw.decode().split("\n")


def _insert(con, table: str, cols: Iterable[str], rows: list, verb: str = "INSERT") -> None:
    cols = tuple(cols)
    if any(len(r) != len(cols) for r in rows):
        raise SyncError(f"wrong number of columns for {table}")
    con.executemany(
        f"{verb} INTO {table}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", rows
    )


def apply(con: sqlite3.Connection, body: bytes) -> dict:
    """Apply one body in a single transaction. con must have no transaction open."""
    from .db import drop_session

    try:
        lines = _lines(body)
        head = json.loads(lines[0])
        source, start, to = str(head["source"]), int(head["from"]), int(head["to"])
        con.execute("BEGIN IMMEDIATE")
        if position(con, source) != start:
            raise Conflict(f"at {position(con, source)}, not {start}")
        n = 0
        for line in lines[1:]:
            d = json.loads(line)
            sid = d["sid"]
            drop_session(con, sid)
            n += 1
            if d["session"] is None:
                continue
            _insert(con, "sessions", ("sid", *SESSION), [[sid, *d["session"]]])
            for t, cols in TABLES.items():
                verb = "INSERT OR REPLACE" if t == "usage" else "INSERT"
                _insert(con, t, ("sid", *cols), [[sid, *r] for r in d[t]], verb)
        _insert(con, "quota", QUOTA, head.get("quota") or [], "INSERT OR REPLACE")
        if "keep" in head:
            keep = set(head["keep"])
            for (sid,) in con.execute("SELECT sid FROM sessions").fetchall():
                if sid not in keep:
                    drop_session(con, sid)
                    n += 1
        con.execute("INSERT OR REPLACE INTO peers(source, n) VALUES (?,?)", (source, to))
        con.commit()
        return {"n": to, "sessions": n}
    except SyncError:
        con.rollback()
        raise
    except (OSError, EOFError, ValueError, KeyError, TypeError, IndexError, sqlite3.Error) as e:
        con.rollback()
        raise SyncError(f"bad push ({type(e).__name__})") from None


def read_token(path: str | None = None) -> str:
    p = Path(path or os.environ.get("TIX_TOKEN_FILE") or Path.home() / ".config/tix/token")
    try:
        return p.expanduser().read_text().strip()
    except OSError as e:
        raise SyncError(f"no token at {p} ({e.strerror})") from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would repeat the token to wherever a redirect points."""

    def redirect_request(self, *args, **kwargs):
        return None


_open = urllib.request.build_opener(_NoRedirect).open


def call(url: str, token: str, body: bytes | None = None, timeout: float = 300) -> dict:
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" and u.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise SyncError("use an https:// address: the token would cross the network in clear")
    req = urllib.request.Request(url, data=body, headers={"Authorization": f"Bearer {token}"})
    if body is not None:
        req.add_header("Content-Type", "application/x-tix-push")
    try:
        with _open(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("error", "")
        except ValueError:
            msg = ""
        kind = Conflict if e.code == 409 else Unavailable if e.code >= 500 else SyncError
        raise kind(f"HTTP {e.code} {msg}".strip()) from None
    except (OSError, ValueError) as e:
        raise Unavailable(f"cannot reach {url.split('/api/')[0]}: {e}") from None


def _offered(con: sqlite3.Connection, key: str) -> int:
    r = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return int(r[0]) if r else 0


def push(
    con: sqlite3.Connection, server: str, token: str, log=lambda s: None, prune: bool = False
) -> int:
    """Send everything the server has not applied. Returns the number of sessions sent.

    prune also drops the server's sessions that this index lacks; only for its single source.
    """
    base = server.rstrip("/")
    key = f"offered:{base}"
    there = call(f"{base}/api/push?source={source_id(con)}", token)
    if there["n"] > _offered(con, key):
        log("push: the server has seen a later state of this index; sending everything again")
        with con:
            con.execute("DELETE FROM meta WHERE key LIKE 'offered:%'")
            con.execute("UPDATE meta SET value=? WHERE key='source_id'", (secrets.token_hex(8),))
        there = call(f"{base}/api/push?source={source_id(con)}", token)
    at = there["n"]
    with con:  # before anything is sent, so a lost reply is not taken for a restore
        top = con.execute("SELECT coalesce(max(n), 0) FROM changes").fetchone()[0]
        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, str(max(top, at))))
    con.execute("BEGIN")  # one snapshot for the whole push
    try:
        src, sent = source_id(con), 0
        if there.get("quota") != quota_digest(con):
            head = {"source": src, "from": at, "to": at, "quota": _quota(con)}
            call(f"{base}/api/push", token, _pack(head, [], "the quota table"))
        for body in batches(con, at, upto=top):
            r = call(f"{base}/api/push", token, body)
            at = r["n"]
            sent += r["sessions"]
            log(f"push: {sent} sessions, at {at} of {top}")
        if prune:
            keep = [r[0] for r in con.execute("SELECT sid FROM sessions")]
            head = {"source": src, "from": at, "to": at, "keep": keep}
            r = call(f"{base}/api/push", token, _pack(head, [], "the session list"))
            log(f"push: dropped {r['sessions']} sessions this index does not have")
        return sent
    finally:
        con.rollback()
