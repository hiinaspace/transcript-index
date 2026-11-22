"""`tix live daemon`: HTTP ingest of reduced hook events, in-memory state, SSE to browsers.

POST /hook    one reduced (or raw) hook event as JSON; re-reduced here, so extra fields are dropped
GET  /        the page
GET  /events  Server-Sent Events: `snap` on connect, then `session` / `gone` as things change
GET  /state   the same snapshot as JSON (debugging)
Nothing is written to disk unless --record FILE (reduced events, JSONL, for replay).
"""

from __future__ import annotations

import ipaddress
import os
import json
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .state import Config, Machine, reduce

PAGE = Path(__file__).with_name("page.html")
MAX_BODY = 16 * 1024
FLUSH = 0.1
WINDOW = 1800.0
SUB_MAX = 500
MAX_BATCH = 200
LOOPBACK = ("127.0.0.1", "localhost", "::1")
WILDCARD = ("", "0.0.0.0", "::")


def host_allowed(header: str, bind: str, extra=()) -> bool:
    """DNS-rebinding guard: the Host header must name this daemon. Loopback names always; the
    bound address when it is a specific one; any --allow-host name; and, for a wildcard bind,
    any IP literal (a rebinding attacker needs a hostname)."""
    h = (header or "").strip().lower()
    if h.startswith("["):
        name = h[1 : h.index("]")] if "]" in h else h
    elif h.count(":") == 1:
        name = h.split(":")[0]
    else:
        name = h
    if not name:
        return False
    ok = set(LOOPBACK) | {x.lower() for x in extra}
    if bind not in WILDCARD:
        ok.add(bind.lower())
    if name in ok:
        return True
    if bind in WILDCARD:
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            return False
    return False


class Sub:
    def __init__(self):
        self.q: queue.Queue = queue.Queue(maxsize=SUB_MAX)
        self.evicted = threading.Event()


class Hub:
    def __init__(self, cfg: Config, record: str | None = None, bind_host: str = "127.0.0.1",
                 allow_hosts: tuple = (), hook_grace: float = 300.0):
        self.m = Machine(cfg)
        self.hook_grace = hook_grace  # seconds a hook event shuts out tail events for its session
        self.hook_seen: dict[str, float] = {}
        self.tail_dropped = 0
        self.boot = os.urandom(6).hex()  # lets a tailer notice a restarted daemon and resend state
        self.bind_host = bind_host
        self.allow_hosts = tuple(allow_hosts)
        self.lock = threading.Lock()
        self.subs: set[Sub] = set()
        self.touched: set[str] = set()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.rec = open(record, "a", buffering=1) if record else None
        self.events = 0

    def ingest(self, payload) -> bool:
        """One event, or a list of up to MAX_BATCH (the tailer batches). Returns True when any
        event was accepted (dropped tail events count as accepted)."""
        if isinstance(payload, list):
            payload = payload[:MAX_BATCH]
            return any([self._ingest1(p) for p in payload])
        return self._ingest1(payload)

    def _ingest1(self, payload) -> bool:
        e = reduce(payload)
        if e is None:
            return False
        now = time.time()
        with self.lock:
            if e.get("src") == "tail":
                if now - self.hook_seen.get(e["sid"], -1e18) < self.hook_grace:
                    self.tail_dropped += 1
                    return True  # hooks are reporting this session: they win
            else:
                self.hook_seen[e["sid"]] = now
            e["ts"] = self.m._ts(e, now)  # one effective timestamp for state and recording
            self.events += 1
            sid = self.m.apply(e, now)
            if sid:
                self.touched.add(sid)
                self.wake.set()
            if self.rec:
                self.rec.write(json.dumps(e, separators=(",", ":")) + "\n")
        return True

    def snapshot(self) -> dict:
        with self.lock:
            return self.m.snapshot(time.time(), WINDOW)

    def subscribe(self) -> Sub:
        sub = Sub()
        with self.lock:
            self.subs.add(sub)
        return sub

    def unsubscribe(self, sub: Sub) -> None:
        with self.lock:
            self.subs.discard(sub)

    def _put(self, msg: str) -> None:
        for sub in list(self.subs):
            try:
                sub.q.put_nowait(msg)
            except queue.Full:
                self.subs.discard(sub)
                sub.evicted.set()  # its handler ends the stream; EventSource reconnects and resyncs

    def _publish(self, kind: str, data: dict) -> None:
        self._put(f"event: {kind}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n")

    def flush(self, now: float) -> None:
        """Publish the final state of every touched session once (called with no lock held)."""
        with self.lock:
            touched, self.touched = self.touched, set()
            for sid in touched:
                v = self.m.session_view(sid, now, WINDOW)
                if v:
                    self._publish("session", {"now": now, "session": v})
                else:
                    self._publish("gone", {"now": now, "sid": sid})
            if not touched:
                self._put(": ka\n\n")

    def pump(self) -> None:
        last_reap = 0.0
        while not self.stop.is_set():
            self.wake.wait(FLUSH if self.touched else 1.0)
            self.wake.clear()
            time.sleep(FLUSH)  # coalesce bursts
            now = time.time()
            if now - last_reap > 2:
                last_reap = now
                with self.lock:
                    self.touched |= set(self.m.expire(now))
            self.flush(now)


def make_handler(hub: Hub):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *a):  # quiet
            pass

        def _host_ok(self) -> bool:  # DNS-rebinding guard
            return host_allowed(self.headers.get("Host") or "", hub.bind_host, hub.allow_hosts)

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path != "/hook" or not self._host_ok():
                return self._send(404, b"", "text/plain")
            media = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if media != "application/json":
                return self._send(415, b"", "text/plain")  # forces a CORS preflight from browsers
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n < 0:
                    return self._send(400, b"", "text/plain")
                if n > MAX_BODY:
                    return self._send(413, b"", "text/plain")
                ok = hub.ingest(json.loads(self.rfile.read(n)))
            except Exception:
                ok = False
            try:
                self.send_response(204 if ok else 400)
                self.send_header("Content-Length", "0")
                self.send_header("X-Tix-Boot", hub.boot)
                self.end_headers()
            except OSError:
                pass  # forwarder already hung up

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, b"", "text/plain")
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if path == "/state":
                return self._send(
                    200, json.dumps(hub.snapshot()).encode(), "application/json"
                )
            if path == "/healthz":
                return self._send(200, f"ok events={hub.events}\n".encode(), "text/plain")
            if path == "/events":
                return self._sse()
            self._send(404, b"", "text/plain")

        def _sse(self):
            sub = hub.subscribe()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                snap = json.dumps(hub.snapshot(), separators=(",", ":"))
                self.wfile.write(f"retry: 1500\nevent: snap\ndata: {snap}\n\n".encode())
                self.wfile.flush()
                idle = 0
                while not hub.stop.is_set() and not sub.evicted.is_set():
                    try:
                        msg = sub.q.get(timeout=1)
                        idle = 0
                    except queue.Empty:
                        idle += 1
                        if idle < 15:
                            continue
                        idle, msg = 0, ": ka\n\n"
                    if sub.evicted.is_set():
                        break
                    self.wfile.write(msg.encode())
                    self.wfile.flush()
            except (OSError, ValueError):
                pass
            finally:
                hub.unsubscribe(sub)

    return H


def serve(host: str, port: int, cfg: Config, record: str | None = None,
          allow_hosts: tuple = (), hook_grace: float = 300.0) -> None:
    hub = Hub(cfg, record, bind_host=host, allow_hosts=allow_hosts, hook_grace=hook_grace)
    srv = ThreadingHTTPServer((host, port), make_handler(hub))
    srv.daemon_threads = True
    threading.Thread(target=hub.pump, daemon=True).start()
    if host not in LOOPBACK:
        print(
            f"warning: bound to {host}: anyone on that network can read session ids, cwd basenames "
            "and tool labels, and post events; there is no authentication",
            flush=True,
        )
    print(f"tix live: http://{host}:{port}/  (POST /hook, GET /events)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        hub.stop.set()
        srv.server_close()
