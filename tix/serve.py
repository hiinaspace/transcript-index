"""`tix serve`: a local read-only web viewer over the `states` table.

Stdlib `http.server`, one read-only SQLite connection per request, JSON endpoints, static page
from tix/web. No endpoint takes SQL from the client: every parameter is parsed, range-checked
and bound. Bad input answers 400 with a fixed message; anything unexpected answers 500 with
"internal error" and the details go to the server's stderr only.

  GET /api/meta                         data extent, project names, services, rooms, level thresholds
  GET /api/bins?t0&t1&n[&long&project&service&q&tokens=0]
  GET /api/rows?t0&t1&width[&v0&v1&s0&s1&lod&long&project&service&q&max_rows]
  GET /api/children?roots=SID,SID&t0&t1&width[&v0&v1&s0&s1&lod&long]

Transcript text, for the search page at /search and `tix search --server`:

  GET /api/coverage                     newest message per service, project names
  GET /api/search?q[&mode&service&project&owner&tools&since&n]
  GET /api/recent[?project&service&since&before&n]
  GET /api/context?sid&seq[&before&after&tools&chars]
  GET /api/session?sid[&start&limit&back&tools]
  GET, POST /api/push                   see tix/sync.py

Every answer goes through tix/mask.py again; if that scan cannot run the answer is 503.
With TIX_READ_TOKEN set, everything but /healthz and the login page needs it, as a bearer token or
the cookie that /login sets. TIX_PUSH_TOKEN separately allows pushes. Without a read token, text is
served only on a loopback --host.

`lod` pins a level (coarse | medium | fine); otherwise the level follows seconds per pixel of
t0..t1 over `width`. `s0&s1` is a time selection: rows get `sw` / `sa`, wall and agent seconds
of activity inside it. Rooms come from `<vault>/desk/rooms/*.md` (see tix/rooms.py).
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
import traceback
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import db, find, mask, query, sync
from . import rooms as roomsmod
from .query import BadRequest

WEB = Path(__file__).parent / "web"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/search": ("search.html", "text/html; charset=utf-8"),
    "/search.js": ("search.js", "text/javascript; charset=utf-8"),
}
T_MIN, T_MAX = 946684800.0, 4102444800.0  # 2000-01-01 .. 2100-01-01
MAX_SPAN = 20 * 365 * 86400.0
SERVICE_RE = re.compile(r"^[a-z0-9\-]{1,30}(,[a-z0-9\-]{1,30}){0,9}$")
SID_RE = re.compile(r"^[A-Za-z0-9:_.\-]{1,200}$")
CACHE_MAX = 64
QUERY_SECONDS = 15.0
MEMO_MAX = 50_000


# ---------------------------------------------------------------- parameter validation


def _one(qs: dict, key: str, required: bool = False) -> str | None:
    v = qs.get(key)
    if not v:
        if required:
            raise BadRequest(f"missing parameter: {key}")
        return None
    if len(v) != 1:
        raise BadRequest(f"parameter given twice: {key}")
    return v[0]


def _num(qs, key, lo, hi, default=None, integer=False):
    raw = _one(qs, key, required=default is None)
    if raw is None:
        return default
    if len(raw) > 32:
        raise BadRequest(f"bad number: {key}")
    try:
        x = float(raw)
    except ValueError:
        raise BadRequest(f"bad number: {key}") from None
    if not math.isfinite(x) or x < lo or x > hi:
        raise BadRequest(f"{key} out of range ({lo:g}..{hi:g})")
    return int(x) if integer else x


def parse_window(qs) -> tuple[float, float]:
    t0 = _num(qs, "t0", T_MIN, T_MAX)
    t1 = _num(qs, "t1", T_MIN, T_MAX)
    if t1 <= t0:
        raise BadRequest("t1 must be after t0")
    if t1 - t0 > MAX_SPAN:
        raise BadRequest("window too long")
    if t1 - t0 < 1:
        raise BadRequest("window shorter than 1 second")
    return t0, t1


def parse_filter(qs) -> dict:
    out: dict = {}
    p = _one(qs, "project")
    if p is not None:
        if len(p) > 200 or "\x00" in p:
            raise BadRequest("bad project")
        out["project"] = p
    s = _one(qs, "service")
    if s is not None:
        if not SERVICE_RE.match(s):
            raise BadRequest("bad service")
        out["service"] = s.split(",")
    q = _one(qs, "q")
    if q is not None:
        if len(q) > 200 or "\x00" in q:
            raise BadRequest("bad q")
        out["q"] = q
    return out


def parse_view(qs, t0, t1) -> dict:
    """Optional visible window (v0, v1) inside the drawn range, and a selection (s0, s1)."""
    out: dict = {}
    if _one(qs, "v0") is not None or _one(qs, "v1") is not None:
        v0 = _num(qs, "v0", T_MIN, T_MAX)
        v1 = _num(qs, "v1", T_MIN, T_MAX)
        if v1 <= v0 or v0 < t0 - 1 or v1 > t1 + 1:
            raise BadRequest("v0..v1 must lie inside t0..t1")
        out["v0"], out["v1"] = v0, v1
    if _one(qs, "s0") is not None or _one(qs, "s1") is not None:
        s0 = _num(qs, "s0", T_MIN, T_MAX)
        s1 = _num(qs, "s1", T_MIN, T_MAX)
        if s1 <= s0:
            raise BadRequest("s1 must be after s0")
        out["sel"] = (s0, s1)
    return out


def parse_lod(qs) -> str | None:
    v = _one(qs, "lod")
    if v is not None and v not in query.LEVELS:
        raise BadRequest("bad lod")
    return v


def handle_api(con: sqlite3.Connection, path: str, qs: dict, rooms=None) -> dict:
    if path == "/api/meta":
        return query.meta(con, rooms)
    long_wait = _num(qs, "long", 1, 1440, 30.0) * 60
    if path == "/api/bins":
        t0, t1 = parse_window(qs)
        n = _num(qs, "n", 1, 2000, integer=True)
        with_tokens = _one(qs, "tokens") != "0"
        return query.bins(con, t0, t1, n, long_wait, with_tokens=with_tokens, **parse_filter(qs))
    if path == "/api/rows":
        t0, t1 = parse_window(qs)
        width = _num(qs, "width", 200, 4000, integer=True)
        max_rows = _num(qs, "max_rows", 10, 400, 120, integer=True)
        return query.rows(
            con,
            t0,
            t1,
            width,
            long_wait,
            max_rows=max_rows,
            lod=parse_lod(qs),
            rooms=rooms,
            **parse_filter(qs),
            **parse_view(qs, t0, t1),
        )
    if path == "/api/children":
        t0, t1 = parse_window(qs)
        width = _num(qs, "width", 200, 4000, integer=True)
        raw_roots: str = _one(qs, "roots", required=True) or ""
        roots: list[str] = [*raw_roots.split(",")]
        if len(roots) > 50 or not all(SID_RE.match(r) for r in roots):
            raise BadRequest("bad roots")
        return query.children(
            con, roots, t0, t1, width, long_wait, lod=parse_lod(qs), **parse_view(qs, t0, t1)
        )
    raise BadRequest("unknown endpoint")


# ---------------------------------------------------------------- transcript text


def _text(qs, key, limit=300, required=False) -> str | None:
    v = _one(qs, key, required)
    if v is not None and (len(v) > limit or "\x00" in v):
        raise BadRequest(f"bad {key}")
    return v


def _flag(qs, key, default: bool) -> bool:
    v = _one(qs, key)
    if v not in (None, "0", "1"):
        raise BadRequest(f"bad {key}")
    return default if v is None else v == "1"


def _sid(qs) -> str:
    v = _one(qs, "sid", required=True) or ""
    if not SID_RE.match(v):
        raise BadRequest("bad sid")
    return v


def handle_text(con: sqlite3.Connection, path: str, qs: dict, clean=None) -> dict:
    f = parse_filter({k: v for k, v in qs.items() if k in ("project", "service")})
    when = {k: _text(qs, k, 40) for k in ("since", "before") if k in qs}
    if path == "/api/coverage":
        return find.coverage(con)
    if path == "/api/search":
        mode = _one(qs, "mode") or "any-word"
        if mode not in find.MODES:
            raise BadRequest("bad mode")
        return find.search(
            con,
            _text(qs, "q", 1000, required=True) or "",
            mode,
            owner=_flag(qs, "owner", False),
            tools=_flag(qs, "tools", True),
            since=when.get("since"),
            n=_num(qs, "n", 1, 100, 20, integer=True),
            clean=clean,
            **f,
        )
    if path == "/api/recent":
        return find.recent(con, n=_num(qs, "n", 1, 100, 20, integer=True), **f, **when)
    if path == "/api/context":
        return find.context(
            con,
            _sid(qs),
            _num(qs, "seq", 0, 1e9, integer=True),
            _num(qs, "before", 0, 100, 3, integer=True),
            _num(qs, "after", 0, 100, 3, integer=True),
            _flag(qs, "tools", True),
            _num(qs, "chars", 1, 100_000, 1500, integer=True),
            clean,
        )
    return find.page(
        con,
        _sid(qs),
        _num(qs, "start", 0, 1e9, 0, integer=True),
        _num(qs, "limit", 1, 200, 60, integer=True),
        _flag(qs, "tools", True),
        _flag(qs, "back", False),
        clean=clean,
    )


TEXT_PATHS = {f"/api/{x}" for x in ("coverage", "search", "recent", "context", "session")}


# ---------------------------------------------------------------- http


class App:
    def __init__(self, db_path: str, vault=None, read_token="", push_token="", text=False):
        self.read_token, self.push_token = read_token, push_token
        self.text = text or bool(read_token)
        self.write_lock = threading.Lock()
        self.db_path = db_path
        self.vault = vault
        self.cache: OrderedDict = OrderedDict()
        self.lock = threading.Lock()
        self.memo: dict[str, str] = {}

    def stamp(self):
        out = []
        for suffix in ("", "-wal"):
            try:
                st = os.stat(self.db_path + suffix)
                out.append((st.st_mtime_ns, st.st_size))
            except OSError:
                out.append(None)
        return tuple(out)

    def clean(self, items: list[str]) -> list[str]:
        """mask.texts for the short strings of the activity view, which repeat on every zoom."""
        with self.lock:
            got = {t: self.memo[t] for t in items if t in self.memo}
        new = [t for t in items if t not in got]
        got.update(zip(new, mask.texts(new), strict=True))
        with self.lock:
            if len(self.memo) > MEMO_MAX:
                self.memo.clear()
            self.memo.update((t, got[t]) for t in new)
        return [got[t] for t in items]

    def read(self, fn):
        """fn(con) on a read-only connection that gives up after QUERY_SECONDS."""
        con = db.connect(self.db_path, readonly=True)
        end = time.monotonic() + QUERY_SECONDS
        con.set_progress_handler(lambda: time.monotonic() > end, 20_000)
        try:
            return fn(con)
        except sqlite3.OperationalError, BadRequest:
            if time.monotonic() > end:
                raise BadRequest("this query takes too long; narrow it") from None
            raise
        finally:
            con.close()

    def api(self, path: str, qs: dict) -> bytes:
        key = (
            path,
            tuple(sorted((k, tuple(v)) for k, v in qs.items())),
            self.stamp(),
            roomsmod.stamp(self.vault),
        )
        with self.lock:
            hit = self.cache.get(key)
            if hit is not None:
                self.cache.move_to_end(key)
                return hit

        def run(con):
            if not query.have_states(con):
                raise BadRequest("this store has no states table: run `tix states --rebuild`")
            return handle_api(con, path, qs, roomsmod.load_rooms(self.vault))

        out = self.read(run)
        if mask.enabled():
            out = mask.tree(out, self.clean)
        body = json.dumps(out, separators=(",", ":")).encode()
        with self.lock:
            self.cache[key] = body
            while len(self.cache) > CACHE_MAX:
                self.cache.popitem(last=False)
        return body

    def text_api(self, path: str, qs: dict) -> bytes:
        clean = mask.texts if mask.enabled() else None
        out = self.read(lambda con: handle_text(con, path, qs, clean))
        if mask.enabled():
            out = mask.tree(out)
        return json.dumps(out, separators=(",", ":"), ensure_ascii=False).encode(errors="replace")

    def cookie(self) -> str:
        return hmac.new(self.read_token.encode(), b"tix login", hashlib.sha256).hexdigest()

    def may_read(self, headers) -> bool:
        if not self.read_token or _bearer(headers, self.read_token):
            return True
        jar = {}
        for part in headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            jar[k] = v
        return _same(jar.get(COOKIE, ""), self.cookie())

    def may_push(self, headers) -> bool:
        return bool(self.push_token) and _bearer(headers, self.push_token)


COOKIE = "tix_login"
CSP = (
    "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline';"
    " connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self';"
    " frame-ancestors 'none'"
)


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(errors="replace"), b.encode())


def _bearer(headers, token: str) -> bool:
    kind, _, given = headers.get("Authorization", "").partition(" ")
    return kind == "Bearer" and _same(given.strip(), token)


def host_name(value: str) -> str:
    """The host part of a Host header value, lower-cased, without the port."""
    v = value.strip().lower()
    if v.startswith("["):
        return v[: v.find("]") + 1] if "]" in v else ""
    return v.split(":", 1)[0]


def allowed_hosts(bind: str, extra=()) -> frozenset:
    """Host names the viewer answers to: loopback names, the --host address, --allow-host names.
    A browser attack that points a hostile name at this server (DNS rebinding) sends that name
    in Host, so anything else is refused."""
    names = {
        "localhost",
        "127.0.0.1",
        "[::1]",
        host_name(bind) if not bind.startswith("::") else f"[{bind}]",
    }
    names |= {host_name(x) for x in extra}
    return frozenset(n for n in names if n)


def make_handler(app: App, allowed: frozenset | None = None):
    allowed = allowed if allowed is not None else allowed_hosts("127.0.0.1")

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "tix"

        def log_message(self, format, *args):  # quiet: no transcript text in logs anyway
            if os.environ.get("TIX_SERVE_LOG"):
                super().log_message(format, *args)

        def _send(self, code: int, body: bytes, ctype: str, extra=None):
            if len(body) > 1500 and "gzip" in self.headers.get("Accept-Encoding", ""):
                body = gzip.compress(body, 3)
                extra = {**(extra or {}), "Content-Encoding": "gzip"}
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            api = self.path.startswith("/api/")
            self.send_header("Cache-Control", "no-store" if api else "no-cache")
            self.send_header("Content-Security-Policy", CSP)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj, separators=(",", ":")).encode(), "application/json")

        def do_GET(self):
            # A body left unread would be taken for the next request on this connection.
            if (
                self.headers.get("Content-Length", "0") != "0"
                or "Transfer-Encoding" in self.headers
            ):
                self.close_connection = True
            u = urlsplit(self.path)
            try:
                if u.path == "/healthz":
                    return self._send(200, b"ok", "text/plain")
                if host_name(self.headers.get("Host", "")) not in allowed:
                    return self._json(403, {"error": "host not allowed"})
                if u.path == "/api/push":
                    if not app.may_push(self.headers):
                        return self._json(401, {"error": "push token needed"})
                    source = (parse_qs(u.query).get("source") or [""])[0]
                    con = db.connect(app.db_path)
                    try:
                        n = sync.position(con, source)
                        return self._json(200, {"n": n, "quota": sync.quota_digest(con)})
                    finally:
                        con.close()
                if not app.may_read(self.headers):
                    if u.path.startswith("/api/") or u.path.endswith(".js"):
                        return self._json(401, {"error": "token needed"})
                    return self._send(
                        401, (WEB / "login.html").read_bytes(), "text/html; charset=utf-8"
                    )
                if u.path in STATIC:
                    name, ctype = STATIC[u.path]
                    return self._send(200, (WEB / name).read_bytes(), ctype)
                if u.path.startswith("/api/"):
                    try:
                        qs = parse_qs(u.query, keep_blank_values=False, max_num_fields=40)
                    except ValueError:
                        raise BadRequest("too many parameters") from None
                    if u.path in TEXT_PATHS:
                        if not app.text:
                            return self._json(403, {"error": "text needs a read token"})
                        return self._send(200, app.text_api(u.path, qs), "application/json")
                    body = app.api(u.path, qs)
                    return self._send(200, body, "application/json")
                return self._json(404, {"error": "not found"})
            except BadRequest as e:
                return self._json(400, {"error": str(e)})
            except mask.MaskError as e:
                print(f"tix serve: {e}", file=sys.stderr, flush=True)
                return self._json(503, {"error": "secret scan unavailable, nothing sent"})
            except Exception:
                traceback.print_exc(file=sys.stderr)  # details stay on the server
                return self._json(500, {"error": "internal error"})

        def _body(self, limit: int) -> bytes | None:
            """The request body, or None (connection closed) if its length is missing or too big."""
            try:
                n = int(self.headers.get("Content-Length", ""))
            except ValueError:
                n = -1
            if not 0 <= n <= limit:
                self.close_connection = True
                return None
            return self.rfile.read(n)

        def do_POST(self):
            path = urlsplit(self.path).path
            if host_name(self.headers.get("Host", "")) not in allowed:
                self.close_connection = True
                return self._json(403, {"error": "host not allowed"})
            if path == "/login" and app.read_token:
                body = self._body(1000)
                if body is None or not _same(body.decode(errors="replace").strip(), app.read_token):
                    return self._json(401, {"error": "wrong token"})
                attrs = "Path=/; Max-Age=31536000; HttpOnly; Secure; SameSite=Strict"
                cookie = {"Set-Cookie": f"{COOKIE}={app.cookie()}; {attrs}"}
                return self._send(200, b"{}", "application/json", cookie)
            if path == "/api/push":
                if not app.may_push(self.headers):
                    self.close_connection = True
                    return self._json(401, {"error": "push token needed"})
                body = self._body(sync.MAX_BODY)
                if body is None:
                    return self._json(413, {"error": "bad length"})
                try:
                    with app.write_lock:
                        con = db.connect(app.db_path)
                        try:
                            return self._json(200, sync.apply(con, body))
                        finally:
                            con.close()
                except sync.Conflict as e:
                    return self._json(409, {"error": str(e)})
                except sync.SyncError as e:
                    return self._json(400, {"error": str(e)})
                except Exception:
                    traceback.print_exc(file=sys.stderr)
                    return self._json(500, {"error": "internal error"})
            self.close_connection = True
            self._json(405, {"error": "method not allowed"})

        do_PUT = do_DELETE = do_PATCH = do_POST

    return H


def main(db_path, host="127.0.0.1", port=8765, allow_hosts=(), vault=None):
    read, push = (os.environ.get(f"TIX_{k}_TOKEN", "").strip() for k in ("READ", "PUSH"))
    if not read and (push or "TIX_READ_TOKEN" in os.environ):
        sys.exit("tix serve: TIX_READ_TOKEN is empty, so anyone could read this store")
    if push:
        db.connect(db_path).close()  # a new server starts with an empty store
    app = App(
        str(db_path), roomsmod.vault_path(vault), read, push, text=host in ("127.0.0.1", "::1")
    )
    con = db.connect(db_path, readonly=True)
    if not query.have_states(con):
        print("warning: no states table in this store; run `tix states --rebuild`", file=sys.stderr)
    else:
        n = con.execute("SELECT count(*) FROM states").fetchone()[0]
        if n == 0:
            print("warning: states is empty; run `tix states --rebuild`", file=sys.stderr)
    con.close()
    srv = ThreadingHTTPServer(
        (host, port),
        make_handler(app, allowed_hosts(host, allow_hosts)),
    )
    srv.daemon_threads = True
    print(f"tix serve: http://{host}:{srv.server_address[1]}/", file=sys.stderr, flush=True)
    try:  # noqa: SIM105
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
