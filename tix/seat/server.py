"""HTTP side of `tix seat`: the fake model endpoint, the page API, and script mode.

Model endpoint (wire adapter + store):
  POST /v1/chat/completions   OpenAI chat (pi)      } park a turn until the page (or script)
  POST /v1/responses          OpenAI Responses (Codex) } answers it
  GET  /v1/models             one model, so tools that list models stay happy
Page API (same-origin JSON, Host and Origin checked):
  GET  /                      the debugger page
  GET  /api/info              {model, port, pi_command, config_dir}
  GET  /api/turns?since=V&wait=S   long-poll: {version, turns: [summaries]}
  GET  /api/turn/N            one turn in full
  POST /api/turn/N/reply      {text, tool_calls, finish_reason, delay_ms, error}   (answer by hand)
  With --upstream (see passthrough.py):
  POST /api/turn/N/send       {body?}   forward to the model, optionally an edited chat body
  POST /api/turn/N/release    {reply?}  let the held reply (optionally edited) go to the harness
  POST /api/turn/N/resend     go back to the request hold
  POST /api/turn/N/stop       stop the upstream stream, holding what has arrived
  POST /api/mode              {mode, pattern}
  POST /api/side              {policy}  what to do with side requests (hold, auto, model; see side.py)
Loopback only by default; Host must be a loopback name (DNS-rebinding guard, same as tix serve).
"""

from __future__ import annotations

import json
import os
import select
import shlex
import socket
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from ..serve import allowed_hosts, host_name
from . import passthrough, side, upstream, wire_responses
from . import store as store_mod
from . import wire_openai as wire

WIRES = {wire.PATH: wire, wire_responses.PATH: wire_responses}

WEB = Path(__file__).parent / "web"
MAX_BODY = 64 * 1024 * 1024
MAX_REPLY = 1024 * 1024
FINISH = {None, "", "stop", "tool_calls", "length", "content_filter"}
KEEPALIVE = 5.0
MAX_SEND = 16 * 1024 * 1024


ACTIONS = {  # page action -> turn phases that accept it
    "send": ("request_hold", "upstream_error"),
    "release": ("reply_hold", "upstream_error"),
    "resend": ("reply_hold", "upstream_error"),
    "stop": ("streaming",),
    "answer": ("request_hold", "reply_hold", "upstream_error"),
}
ENDPOINTS = ("reply", "send", "release", "resend", "stop")
wire_openai_BadRequest = wire.BadRequest  # noqa: N816  (both adapters raise this one)


def _decode_body(raw: bytes, encoding: str) -> bytes:
    enc = encoding.strip().lower()
    if enc in ("", "identity"):
        return raw
    if enc == "gzip":
        import zlib

        d = zlib.decompressobj(wbits=31)
        out = d.decompress(raw, MAX_BODY + 1)
    elif enc == "zstd":
        from compression import zstd

        out = zstd.ZstdDecompressor().decompress(raw, MAX_BODY + 1)
    else:
        raise ValueError(f"unsupported Content-Encoding {enc}")
    if len(out) > MAX_BODY:
        raise TooLarge("decoded request body is too large")
    return out


class BadReply(ValueError):
    pass


class TooLarge(ValueError):
    pass


def clean_reply(d) -> dict:
    """Validate a reply posted by the page or listed in a script; return the normalized dict."""
    if not isinstance(d, dict):
        raise BadReply("reply must be an object")
    err = d.get("error")
    if err is not None:
        if not isinstance(err, dict):
            raise BadReply("error must be an object")
        status = err.get("status", 500)
        if not isinstance(status, int) or not 400 <= status <= 599:
            raise BadReply("error.status must be 400..599")
        return {
            "error": {"status": status, "message": str(err.get("message", "error"))[:1000]},
            "text": "",
            "reasoning": "",
            "tool_calls": [],
            "finish_reason": None,
            "delay_ms": 0,
        }
    text = d.get("text", "")
    if not isinstance(text, str):
        raise BadReply("text must be a string")
    calls = []
    for c in d.get("tool_calls", []) or []:
        if not isinstance(c, dict) or not isinstance(c.get("name"), str):
            raise BadReply("each tool call needs a name")
        a = c.get("arguments", {})
        if not isinstance(a, str | dict | list):
            raise BadReply("arguments must be a JSON-text string or an object")
        call = {"name": c["name"], "arguments": a}
        if c.get("kind") in ("function", "custom"):
            call["kind"] = c["kind"]
        if isinstance(c.get("namespace"), str) and c["namespace"]:
            call["namespace"] = c["namespace"]
        if isinstance(c.get("id"), str) and c["id"]:
            call["id"] = c["id"]
        calls.append(call)
    fr = d.get("finish_reason")
    if fr not in FINISH:
        raise BadReply("finish_reason not one of stop, tool_calls, length, content_filter")
    delay = d.get("delay_ms", 0)
    if not isinstance(delay, int | float) or isinstance(delay, bool) or not 0 <= delay <= 5000:
        raise BadReply("delay_ms must be 0..5000")
    reasoning = d.get("reasoning", "")
    if not isinstance(reasoning, str):
        raise BadReply("reasoning must be a string")
    return {
        "text": text,
        "reasoning": reasoning,
        "tool_calls": calls,
        "finish_reason": fr or None,
        "delay_ms": int(delay),
        "error": None,
    }


class Seat:
    def __init__(
        self,
        *,
        model="seat",
        port=0,
        answer_timeout=3600.0,
        config_dir="",
        allow_hosts=(),
        bind="127.0.0.1",
        log=None,
        upstream_cfg=None,
        mode="all",
        pattern="",
        side_policy=None,
    ):
        self.store = store_mod.Store()
        self.model = model
        self.port = port
        self.answer_timeout = answer_timeout
        self.config_dir = os.path.abspath(config_dir) if config_dir else ""
        self.allowed = allowed_hosts(bind, allow_hosts)
        self.log = log or (lambda m: print(m, file=sys.stderr, flush=True))
        self.stop = threading.Event()
        self.boot = uuid.uuid4().hex[:8]
        self.upstream = upstream_cfg
        self._mode = (mode, pattern)
        self._side = side_policy or side.default_policy(bool(upstream_cfg))
        if self._side not in side.POLICIES or (self._side == "model" and not upstream_cfg):
            raise BadReply("side policy must be hold or auto, or model with --upstream")

    def side_policy(self) -> str:
        return self._side

    def set_side(self, policy: str) -> None:
        if policy not in side.POLICIES or (policy == "model" and not self.upstream):
            raise BadReply("side policy must be hold or auto, or model with --upstream")
        self._side = policy
        self.store.touch()

    def mode(self) -> tuple[str, str]:
        return self._mode

    def set_mode(self, mode: str, pattern: str = "") -> None:
        if mode not in upstream.MODES:
            raise BadReply(f"mode must be one of {', '.join(upstream.MODES)}")
        self._mode = (mode, pattern.strip()[:200])
        self.store.touch()

    def info(self) -> dict:
        cmd = (
            (
                f"PI_CODING_AGENT_DIR={shlex.quote(self.config_dir)} PI_OFFLINE=1 PI_SKIP_VERSION_CHECK=1 "
                f"PI_TELEMETRY=0 pi --provider seat --model {self.model}"
            )
            if self.config_dir
            else ""
        )
        return {
            "model": self.model,
            "port": self.port,
            "boot": self.boot,
            "config_dir": self.config_dir,
            "pi_command": cmd,
            "upstream": self.upstream.info() if self.upstream else None,
            "mode": self._mode[0],
            "pattern": self._mode[1],
            "modes": upstream.MODE_HELP,
            "side": self._side,
            "sides": [p for p in side.POLICIES if p != "model" or self.upstream],
        }


class ScriptAnswerer(threading.Thread):
    """Answers turns in order from a list of reply dicts; no human needed (used by tests)."""

    def __init__(self, seat: Seat, replies: list):
        super().__init__(daemon=True)
        self.seat = seat
        self.replies = [clean_reply(r) for r in replies]
        self.used = 0

    def run(self):
        st = self.seat.store
        version = -1
        while not self.seat.stop.is_set():
            version, _ = st.wait_version(version, 0.2)
            for tid in st.waiting_ids():
                if (st.get(tid) or {}).get("side") and self.seat.side_policy() != "hold":
                    continue  # the handler answers side requests itself
                if self.used < len(self.replies):
                    r = self.replies[self.used]
                    self.used += 1
                else:
                    r = clean_reply({"text": "(script exhausted)"})
                st.answer(tid, r)


def make_handler(seat: Seat):
    st = seat.store

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "tix-seat"

        def log_message(self, format, *args):
            pass

        # -- helpers
        def _send(self, code, body: bytes, ctype="application/json", extra=()):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code, obj):
            self._send(code, json.dumps(obj).encode())

        def _host_ok(self) -> bool:
            if host_name(self.headers.get("Host", "")) not in seat.allowed:
                self._json(403, {"error": "host not allowed"})
                return False
            return True

        def _origin_ok(self) -> bool:
            o = self.headers.get("Origin")
            if o and host_name(urlsplit(o).netloc) not in seat.allowed:
                self._json(403, {"error": "origin not allowed"})
                return False
            return True

        def _body(self, limit) -> bytes | None:
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = -1
            if n < 0 or n > limit:
                self._json(413, {"error": "bad or too large body"})
                self.close_connection = True
                return None
            return self.rfile.read(n)

        def _client_gone(self) -> bool:
            try:
                r, _, _ = select.select([self.connection], [], [], 0)
                return bool(r) and self.connection.recv(1, socket.MSG_PEEK) == b""
            except OSError:
                return True

        # -- routes
        def do_GET(self):
            if not self._host_ok():
                return
            try:
                u = urlsplit(self.path)
                if u.path in ("/", "/index.html"):
                    return self._send(
                        200, (WEB / "index.html").read_bytes(), "text/html; charset=utf-8"
                    )
                if u.path == "/v1/models":
                    return self._json(
                        200,
                        {
                            "object": "list",
                            "data": [{"id": seat.model, "object": "model", "owned_by": "seat"}],
                        },
                    )
                if u.path == "/api/info":
                    return self._json(200, seat.info())
                if u.path == "/api/turns":
                    qs = parse_qs(u.query)
                    since = int((qs.get("since") or ["-1"])[0])
                    wait = min(max(float((qs.get("wait") or ["0"])[0]), 0.0), 30.0)
                    v, turns = st.wait_version(since, wait)
                    return self._json(200, {"version": v, "boot": seat.boot, "turns": turns})
                if u.path.startswith("/api/turn/"):
                    t = st.get(int(u.path.rsplit("/", 1)[1]))
                    return self._json(200, t) if t else self._json(404, {"error": "no such turn"})
                seat.log(f"seat: unhandled GET {u.path}")
                self._json(404, {"error": "not found"})
            except ValueError, IndexError:
                self._json(400, {"error": "bad request"})
            except BrokenPipeError, ConnectionResetError:
                pass

        def do_POST(self):
            if not self._host_ok():
                return
            path = urlsplit(self.path).path
            try:
                if path in WIRES:
                    return self._model_call(WIRES[path])
                if path in ("/api/mode", "/api/side") or (
                    path.startswith("/api/turn/") and path.rsplit("/", 1)[1] in ENDPOINTS
                ):
                    return self._page_action(path)
                seat.log(f"seat: unhandled POST {path}")
                self._json(404, {"error": "not found"})
            except ValueError, IndexError:
                self._json(400, {"error": "bad request"})
            except BrokenPipeError, ConnectionResetError:
                pass

        def _page_action(self, path):
            if not self._origin_ok():
                return
            if "json" not in self.headers.get("Content-Type", ""):
                return self._json(415, {"error": "json only"})
            raw = self._body(MAX_SEND)
            if raw is None:
                return
            try:
                data = json.loads(raw or b"{}")
                if not isinstance(data, dict):
                    raise BadReply("body must be an object")
                if path == "/api/side":
                    seat.set_side(str(data.get("policy", "")))
                    return self._json(200, {"ok": True})
                if path == "/api/mode":
                    seat.set_mode(str(data.get("mode", "")), str(data.get("pattern", "")))
                    return self._json(200, {"ok": True})
                tid, op = int(path.split("/")[3]), path.rsplit("/", 1)[1]
                if op == "reply":
                    reply = clean_reply(data)
                    if not seat.upstream:
                        return (
                            self._json(200, {"ok": True})
                            if st.answer(tid, reply)
                            else self._json(409, {"error": "turn is not waiting"})
                        )
                    action = {"op": "answer", "reply": reply}
                elif not seat.upstream:
                    return self._json(404, {"error": "no upstream configured"})
                elif op == "send":
                    b = data.get("body")
                    if b is not None and (
                        not isinstance(b, dict) or not isinstance(b.get("messages"), list)
                    ):
                        raise BadReply(
                            "body must be a chat-completions object with a messages list"
                        )
                    if b is not None:
                        try:
                            upstream.view_of(b)
                        except AttributeError, TypeError, KeyError, ValueError:
                            raise BadReply("body has a malformed message or tool call") from None
                    action = {"op": "send", "body": b}
                elif op == "release":
                    action = {
                        "op": "release",
                        "reply": clean_reply(data["reply"])
                        if data.get("reply") is not None
                        else None,
                    }
                else:
                    action = {"op": op}
            except (BadReply, ValueError, KeyError) as e:
                return self._json(400, {"error": str(e)})
            if not st.post_action(tid, action, ACTIONS[action["op"]]):
                return self._json(
                    409, {"error": f"turn is not in a phase that accepts {action['op']}"}
                )
            self._json(200, {"ok": True})

        # -- the model endpoint
        def _model_call(self, wire):
            if not self._origin_ok():  # harness clients send no Origin; a web page always does
                return
            raw = self._body(MAX_BODY)
            if raw is None:
                return
            try:
                raw = _decode_body(raw, self.headers.get("Content-Encoding", ""))
                req = wire.parse_request(raw.decode("utf-8", "replace"), self.headers)
            except TooLarge as e:
                self.close_connection = True
                return self._json(
                    413, {"error": {"message": str(e), "type": "invalid_request_error"}}
                )
            except (wire_openai_BadRequest, OSError, ValueError) as e:
                return self._json(
                    400, {"error": {"message": str(e), "type": "invalid_request_error"}}
                )
            tid = st.add_turn(req, client=self.client_address[0])
            is_side = bool(st.turn(tid)["side"])
            streaming = wire.wants_stream(req)
            rid = "chatcmpl-seat-" + uuid.uuid4().hex[:12]
            if streaming:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
            reply = None
            source, model_reply = "human", None
            deadline = time.monotonic() + seat.answer_timeout
            last_ka = time.monotonic()
            created = int(time.time())
            ka_sent = 0

            def tick():
                nonlocal last_ka, ka_sent
                if seat.stop.is_set() or time.monotonic() > deadline or self._client_gone():
                    raise passthrough.Abort
                if streaming and time.monotonic() - last_ka > KEEPALIVE:
                    self.wfile.write(
                        wire.keepalive(model=seat.model, rid=rid, created=created, n=ka_sent)
                    )
                    ka_sent += 1
                    self.wfile.flush()
                    last_ka = time.monotonic()

            def auto_answer() -> dict | None:
                r = side.canned(req, (st.turn(tid)["side"] or {}).get("kind", ""))
                return r if st.answer(tid, r, "auto") else st.turn(tid)["reply"]

            try:
                policy = seat.side_policy() if is_side else None
                if policy in ("auto", "model") and not (policy == "model" and seat.upstream):
                    reply, source = auto_answer(), "auto"
                elif seat.upstream:
                    try:
                        reply, source, model_reply = passthrough.run(
                            seat, tid, tick, {"model": "free", "hold": "all"}.get(policy)
                        )
                    except passthrough.Abort:
                        st.abandon(tid)
                    else:
                        st.answer(tid, reply, source, model_reply)
                else:
                    while reply is None:
                        reply = st.wait_answer(tid, 0.5)
                        if reply is not None:
                            break
                        try:
                            tick()
                        except passthrough.Abort:
                            st.abandon(tid)
                            break
                        if is_side and seat.side_policy() != "hold":
                            reply, source = auto_answer(), "auto"
                if reply is None:
                    if not streaming:
                        self._json(504, {"error": {"message": "seat: no answer"}})
                    return
                kw = dict(
                    model=seat.model,
                    rid=rid,
                    created=created,
                    request_tokens=st.turn(tid)["sizes"]["approx_tokens"],
                    id_prefix=f"call_{tid}",
                )
                if streaming:
                    kw["seq_start"] = ka_sent
                    for frame, pause in wire.encode_reply(reply, **kw):
                        self.wfile.write(frame)
                        self.wfile.flush()
                        if pause:
                            time.sleep(pause)
                elif reply.get("error"):
                    e = reply["error"]
                    self._json(
                        e["status"], {"error": {"message": e["message"], "type": "seat_error"}}
                    )
                else:
                    self._json(200, wire.reply_json(reply, **kw))
            except BrokenPipeError, ConnectionResetError, OSError:
                st.abandon(tid)

    return H


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start(seat: Seat, host="127.0.0.1", port=0) -> Server:
    """Bind and return the server (not yet serving); tests call this directly."""
    srv = Server((host, port), make_handler(seat))
    seat.port = srv.server_address[1]
    return srv


def main(
    host="127.0.0.1",
    port=8791,
    script=None,
    allow_hosts=(),
    config_dir="",
    model="seat",
    answer_timeout=3600.0,
    upstream_cfg=None,
    mode="all",
    pattern="",
    side_policy=None,
):
    if script and upstream_cfg:
        raise SystemExit("tix seat: --script and --upstream are exclusive")
    seat = Seat(
        model=model,
        port=port,
        answer_timeout=answer_timeout,
        config_dir=config_dir,
        allow_hosts=allow_hosts,
        bind=host,
        upstream_cfg=upstream_cfg,
        mode=mode,
        pattern=pattern,
        side_policy=side_policy,
    )
    srv = start(seat, host, port)
    if upstream_cfg:
        print(f"tix seat: upstream {upstream_cfg.display()}, break mode {mode!r}", file=sys.stderr)
    if script:
        replies = json.loads(Path(script).read_text())
        ScriptAnswerer(seat, replies).start()
        print(f"tix seat: scripted, {len(replies)} replies", file=sys.stderr)
    print(
        f"tix seat: page http://{host}:{seat.port}/  model endpoint http://{host}:{seat.port}/v1",
        file=sys.stderr,
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        seat.stop.set()
        srv.server_close()
