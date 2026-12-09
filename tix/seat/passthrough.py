"""The upstream "answerer" next to the human one: one handler thread drives a turn through
request hold -> upstream stream -> reply hold, taking actions the page posts in between.

    request_hold   page: send (optionally with an edited body) | answer (by hand)
    streaming      page: stop (hold what has arrived so far)
    reply_hold     page: release (optionally edited) | answer | resend
    upstream_error page: send (retry, optionally edited) | release (pass the error on) | answer | resend

Which of these holds happen depends on the break mode (upstream.MODES). The handler's `tick`
runs between waits; it keeps the harness connection alive and raises Abort when the harness is gone.
"""

from __future__ import annotations

import queue
import threading
import time

from . import upstream


class Abort(Exception):
    """The harness hung up, the server is stopping or the turn timed out."""


def _wait(st, tid, tick) -> dict:
    while True:
        a = st.wait_action(tid, 0.5)
        if a is not None:
            return a
        tick()


def _error_reply(err: dict) -> dict:
    return {
        "text": "",
        "reasoning": "",
        "tool_calls": [],
        "finish_reason": None,
        "delay_ms": 0,
        "error": {
            "status": int(err.get("status") or 502),
            "message": str(err.get("message", "upstream error")),
        },
    }


def _drain(st, tid, stream, tick):
    """Pump the stream into the turn's `partial` (at most about 10 times a second, and always
    once it stalls) until it ends. Stop and `tick` are serviced on a wall-clock cadence, whether
    or not chunks keep arriving. Returns ("done"|"error", payload, stopped)."""
    dirty = False
    last = 0.0
    next_service = 0.0
    while True:
        now = time.monotonic()
        if now >= next_service:
            next_service = now + 0.2
            a = st.wait_action(tid, 0)
            if a is not None and a.get("op") == "stop":
                stream.cancel()
                return "done", {**stream.snapshot(), "done": True}, True
            tick()
        try:
            kind, payload = stream.q.get(timeout=0.2)
        except queue.Empty:
            if dirty:
                st.update(tid, partial=stream.snapshot())
                dirty, last = False, time.monotonic()
            continue
        if kind == "chunk":
            dirty = True
            if time.monotonic() - last > 0.1:
                st.update(tid, partial=stream.snapshot())
                dirty, last = False, time.monotonic()
            continue
        return kind, payload, False


def run(seat, tid: int, tick, mode: str | None = None):
    """Drive one turn. Returns (reply, source, model_reply); `source` is one of model, model-edited,
    human, error. Raises Abort. `mode` overrides the break mode (side requests pass with "free")."""
    st, cfg = seat.store, seat.upstream
    req = st.get(tid)["request"]
    found: list[str] = []
    t = threading.Thread(target=lambda: found.append(cfg.resolve_model()), daemon=True)
    t.start()
    while t.is_alive():  # model discovery can be slow; keep the harness serviced meanwhile
        t.join(0.2)
        tick()
    model = found[0] if found else "default"
    body, notes, toolmap = upstream.build_request(req, model)
    st.update(
        tid,
        upstream={
            "url": cfg.display(),
            "model": model,
            "body": body,
            "view": upstream.view_of(body),
            "notes": notes,
            "sent": None,
            "toolmap": toolmap,
        },
    )
    step = "hold" if upstream.should_hold_request(mode or seat.mode()[0]) else "send"
    edited = False
    while True:
        if step == "hold":
            st.update(tid, phase="request_hold", partial=None)
            a = _wait(st, tid, tick)
            if a["op"] == "answer":
                return a["reply"], "human", None
            if a.get("body") is not None:
                body, edited = a["body"], True
        st.update_upstream(
            tid, sent={"body": body, "view": upstream.view_of(body), "edited": edited}
        )
        st.update(tid, phase="streaming", partial=None)
        stream = upstream.Stream(cfg, body)
        try:
            kind, payload, stopped = _drain(st, tid, stream, tick)
        finally:
            stream.cancel()
        if kind == "error":
            if (mode or seat.mode()[0]) == "free":
                return _error_reply(payload), "error", None
            st.update(
                tid,
                phase="upstream_error",
                partial={**payload["partial"], "error": payload["message"]},
            )
            a = _wait(st, tid, tick)
            if a["op"] == "answer":
                return a["reply"], "human", None
            if a["op"] == "release":
                return _error_reply(payload), "error", None
            if a["op"] == "send":
                if a.get("body") is not None:
                    body, edited = a["body"], True
                step = "send"
            else:  # resend: hold the request again
                step = "hold"
            continue
        mapped, mnotes = upstream.map_reply(upstream.to_reply(payload), toolmap)
        if mnotes:
            st.update_upstream(tid, reply_notes=mnotes)
        if stopped:
            st.update_upstream(tid, stopped=True)
        cur, pattern = seat.mode()
        if not stopped and not upstream.should_hold_reply(mode or cur, pattern, mapped):
            return mapped, "model", None
        st.update(tid, phase="reply_hold", partial=None, model_reply=mapped)
        a = _wait(st, tid, tick)
        if a["op"] == "release":
            if a.get("reply") is not None:
                return a["reply"], "model-edited", mapped
            return mapped, "model", None
        if a["op"] == "answer":
            return a["reply"], "human", mapped
        step = "hold"  # resend
