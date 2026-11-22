"""`tix live daemon`: HTTP ingest of reduced hook events, in-memory state, SSE to browsers.

POST /hook    one reduced (or raw) hook event as JSON; re-reduced here, so extra fields are dropped
GET  /        the page
GET  /events  Server-Sent Events: `snap` on connect, then `session` / `gone` as things change
GET  /state   the same snapshot as JSON (debugging)
Nothing is written to disk unless --record FILE (reduced events, JSONL, for replay).
"""

from __future__ import annotations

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


class Hub:
    def __init__(self, cfg: Config, record: str | None = None):
        self.m = Machine(cfg)
        self.lock = threading.Lock()
        self.subs: set[queue.Queue] = set()
        self.dirty: set[str] = set()
        self.gone: set[str] = set()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.rec = open(record, "a", buffering=1) if record else None
        self.events = 0

    def ingest(self, payload: dict) -> bool:
        e = reduce(payload)
        if e is None:
            return False
        now = time.time()
        with self.lock:
            self.events += 1
            sid = self.m.apply(e, now)
            if sid:
                (self.dirty if sid in self.m.sessions else self.gone).add(sid)
                self.wake.set()
            if self.rec:
                self.rec.write(json.dumps(e, separators=(",", ":")) + "\n")
        return True

    def snapshot(self) -> dict:
        with self.lock:
            return self.m.snapshot(time.time(), WINDOW)

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=500)
        with self.lock:
            self.subs.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            self.subs.discard(q)

    def _publish(self, kind: str, data: dict) -> None:
        msg = f"event: {kind}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
        for q in list(self.subs):
            try:
                q.put_nowait(msg)
            except queue.Full:
                self.subs.discard(q)  # slow reader: drop it, the page reconnects and resyncs

    def pump(self) -> None:
        last_reap = 0.0
        while not self.stop.is_set():
            self.wake.wait(FLUSH if self.dirty or self.gone else 1.0)
            self.wake.clear()
            time.sleep(FLUSH)  # coalesce bursts
            now = time.time()
            with self.lock:
                if now - last_reap > 2:
                    last_reap = now
                    for sid in self.m.expire(now):
                        (self.dirty if sid in self.m.sessions else self.gone).add(sid)
                dirty, gone = self.dirty, self.gone
                self.dirty, self.gone = set(), set()
                for sid in dirty:
                    v = self.m.session_view(sid, now, WINDOW)
                    if v:
                        self._publish("session", {"now": now, "session": v})
                for sid in gone:
                    self._publish("gone", {"now": now, "sid": sid})
                if not dirty and not gone:
                    self._publish_keepalive()

    def _publish_keepalive(self) -> None:
        for q in list(self.subs):
            try:
                q.put_nowait(": ka\n\n")
            except queue.Full:
                self.subs.discard(q)


def make_handler(hub: Hub):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *a):  # quiet
            pass

        def _host_ok(self) -> bool:  # DNS-rebinding guard
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
            return host in ("127.0.0.1", "localhost", "::1")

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
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                return self._send(415, b"", "text/plain")  # forces a CORS preflight from browsers
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > MAX_BODY:
                    return self._send(413, b"", "text/plain")
                ok = hub.ingest(json.loads(self.rfile.read(n)))
            except Exception:
                ok = False
            try:
                self._send(204 if ok else 400, b"", "text/plain")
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
            q = hub.subscribe()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                snap = json.dumps(hub.snapshot(), separators=(",", ":"))
                self.wfile.write(f"retry: 1500\nevent: snap\ndata: {snap}\n\n".encode())
                self.wfile.flush()
                while not hub.stop.is_set():
                    try:
                        msg = q.get(timeout=15)
                    except queue.Empty:
                        msg = ": ka\n\n"
                    self.wfile.write(msg.encode())
                    self.wfile.flush()
            except (OSError, ValueError):
                pass
            finally:
                hub.unsubscribe(q)

    return H


def serve(host: str, port: int, cfg: Config, record: str | None = None) -> None:
    hub = Hub(cfg, record)
    srv = ThreadingHTTPServer((host, port), make_handler(hub))
    srv.daemon_threads = True
    threading.Thread(target=hub.pump, daemon=True).start()
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(f"warning: {host} is not loopback; this daemon has no authentication", flush=True)
    print(f"tix live: http://{host}:{port}/  (POST /hook, GET /events)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        hub.stop.set()
        srv.server_close()
