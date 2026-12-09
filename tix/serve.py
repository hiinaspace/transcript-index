"""`tix serve`: a local read-only web viewer over the `states` table.

Stdlib `http.server`, one read-only SQLite connection per request, JSON endpoints, static page
from tix/web. No endpoint takes SQL from the client: every parameter is parsed, range-checked
and bound. Bad input answers 400 with a fixed message; anything unexpected answers 500 with
"internal error" and the details go to the server's stderr only.

  GET /api/meta                         data extent, project names, services, rooms, level thresholds
  GET /api/bins?t0&t1&n[&long&project&service&q&tokens=0]
  GET /api/rows?t0&t1&width[&v0&v1&s0&s1&lod&long&project&service&q&max_rows]
  GET /api/children?roots=SID,SID&t0&t1&width[&v0&v1&s0&s1&lod&long]

`lod` pins a level (coarse | medium | fine); otherwise the level follows seconds per pixel of
t0..t1 over `width`. `s0&s1` is a time selection: rows get `sw` / `sa`, wall and agent seconds
of activity inside it. Rooms come from `<vault>/desk/rooms/*.md` (see tix/rooms.py).
"""

from __future__ import annotations

import gzip
import json
import math
import os
import re
import sqlite3
import sys
import threading
import traceback
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import db, query
from . import rooms as roomsmod
from .query import BadRequest

WEB = Path(__file__).parent / "web"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
T_MIN, T_MAX = 946684800.0, 4102444800.0  # 2000-01-01 .. 2100-01-01
MAX_SPAN = 20 * 365 * 86400.0
SERVICE_RE = re.compile(r"^[a-z0-9\-]{1,30}(,[a-z0-9\-]{1,30}){0,9}$")
SID_RE = re.compile(r"^[A-Za-z0-9:_.\-]{1,200}$")
CACHE_MAX = 64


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


# ---------------------------------------------------------------- http


class App:
    def __init__(self, db_path: str, vault=None):
        self.db_path = db_path
        self.vault = vault
        self.cache: OrderedDict = OrderedDict()
        self.lock = threading.Lock()

    def stamp(self):
        out = []
        for suffix in ("", "-wal"):
            try:
                st = os.stat(self.db_path + suffix)
                out.append((st.st_mtime_ns, st.st_size))
            except OSError:
                out.append(None)
        return tuple(out)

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
        con = db.connect(self.db_path, readonly=True)
        try:
            if not query.have_states(con):
                raise BadRequest("this store has no states table: run `tix states --rebuild`")
            body = json.dumps(
                handle_api(con, path, qs, roomsmod.load_rooms(self.vault)), separators=(",", ":")
            ).encode()
        finally:
            con.close()
        with self.lock:
            self.cache[key] = body
            while len(self.cache) > CACHE_MAX:
                self.cache.popitem(last=False)
        return body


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
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj, separators=(",", ":")).encode(), "application/json")

        def do_GET(self):
            u = urlsplit(self.path)
            try:
                if host_name(self.headers.get("Host", "")) not in allowed:
                    return self._json(403, {"error": "host not allowed"})
                if u.path in STATIC:
                    name, ctype = STATIC[u.path]
                    return self._send(200, (WEB / name).read_bytes(), ctype)
                if u.path.startswith("/api/"):
                    try:
                        qs = parse_qs(u.query, keep_blank_values=False, max_num_fields=40)
                    except ValueError:
                        raise BadRequest("too many parameters") from None
                    body = app.api(u.path, qs)
                    return self._send(200, body, "application/json")
                return self._json(404, {"error": "not found"})
            except BadRequest as e:
                return self._json(400, {"error": str(e)})
            except Exception:
                traceback.print_exc(file=sys.stderr)  # details stay on the server
                return self._json(500, {"error": "internal error"})

        def do_POST(self):
            if host_name(self.headers.get("Host", "")) not in allowed:
                return self._json(403, {"error": "host not allowed"})
            self._json(405, {"error": "method not allowed"})

        do_PUT = do_DELETE = do_PATCH = do_POST

    return H


def main(db_path, host="127.0.0.1", port=8765, allow_hosts=(), vault=None):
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
        make_handler(
            App(str(db_path), roomsmod.vault_path(vault)), allowed_hosts(host, allow_hosts)
        ),
    )
    srv.daemon_threads = True
    print(f"tix serve: http://{host}:{srv.server_address[1]}/", file=sys.stderr, flush=True)
    try:  # noqa: SIM105
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
