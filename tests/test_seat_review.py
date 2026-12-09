"""Regression tests for the outside review of the seat (origin check, stop/hold, redaction, wire details)."""

import gzip
import http.client
import json
import threading
import time
from typing import Any

import pytest
from test_seat_upstream import (  # noqa: F401
    R_BODY,
    Harness,
    Stub,
    api,
    chat_body,
    make_seat,
    phase,
    stub,
    text_stream,
    tool_stream,
    wait_for,
)

from tix.seat import passthrough, piconfig, server, store, upstream
from tix.seat import wire_openai as wo
from tix.seat import wire_responses as wr


def raw_post(seat, path, body: bytes, headers):
    c = http.client.HTTPConnection("127.0.0.1", seat.port, timeout=10)
    c.request("POST", path, body=body, headers=headers)
    r = c.getresponse()
    return r.status, r.read()


# ---- P1 origin on the model routes
def test_model_routes_reject_foreign_origin_but_accept_no_origin():
    seat = server.Seat()
    srv = server.start(seat, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        for path, body in (("/v1/chat/completions", chat_body()), ("/v1/responses", R_BODY)):
            st, _ = raw_post(
                seat,
                path,
                json.dumps(body).encode(),
                {"Content-Type": "application/json", "Origin": "http://evil.example"},
            )
            assert st == 403
        assert seat.store.get(1) is None
        Harness(seat, "/v1/chat/completions", chat_body())  # no Origin: still a turn
        wait_for(lambda: seat.store.get(1), "turn created")
    finally:
        seat.stop.set()
        srv.shutdown()


# ---- P1 stop and chunk flood
def test_stop_is_serviced_while_chunks_keep_arriving_and_holds_in_free_mode(stub):  # noqa: F811
    frames = [
        {
            "id": "c",
            "object": "chat.completion.chunk",
            "model": "m",
            "choices": [{"index": 0, "delta": {"content": "x"}, "finish_reason": None}],
        }
    ] * 400
    stub.scenarios = [{"frames": frames, "delay": 0.02}]  # a chunk every 20 ms for 8 s
    seat, srv = make_seat(stub, mode="free")
    try:
        h = Harness(seat, "/v1/chat/completions", chat_body())
        phase(seat, 1, "streaming")
        wait_for(lambda: (seat.store.get(1)["partial"] or {}).get("text"), "partial text")
        t0 = time.monotonic()
        assert api(seat, "/api/turn/1/stop", {})[0] == 200
        t = phase(seat, 1, "reply_hold", t=3)  # free mode, but an explicit Stop holds
        assert time.monotonic() - t0 < 3 and t["upstream"]["stopped"] is True
        api(seat, "/api/turn/1/release", {})
        h.result()
    finally:
        seat.stop.set()
        srv.shutdown()


def test_chunk_flood_keeps_keepalive_ticking():
    class Q:
        def __init__(self):
            self.n = 0

        def get(self, timeout):
            time.sleep(0.01)
            self.n += 1
            if self.n > 120:
                return "done", {}
            return "chunk", None

    class S:
        def wait_action(self, tid, t):
            return None

        def update(self, *a, **k):
            pass

    class Str:
        q = Q()

        def snapshot(self):
            return {}

    ticks = []
    passthrough._drain(S(), 1, Str(), lambda: ticks.append(1))
    assert len(ticks) >= 3


# ---- P1 side hold policy with an upstream in free mode
def test_side_hold_policy_holds_the_request_even_in_free_mode(stub):  # noqa: F811
    seat, srv = make_seat(stub, mode="free")
    seat._side = "hold"
    try:
        Harness(seat, "/v1/responses", R_BODY, {"x-openai-subagent": "review"})
        t = phase(seat, 1, "request_hold")
        assert t["side"] and not stub.seen
    finally:
        seat.stop.set()
        srv.shutdown()


# ---- P1 header redaction
def test_cookie_and_api_key_values_are_fully_redacted():
    out = wo.redact_headers(
        {
            "Cookie": "session=abc; other=def",
            "x-api-key": "sk-secret value",
            "Authorization": "Bearer tok",
            "Proxy-Authorization": "weird secret",
        }
    )
    flat = json.dumps(out)
    for leak in ("session", "abc", "sk-secret", "tok", "weird", "secret"):
        assert leak not in flat
    assert out["Authorization"].startswith("Bearer [redacted")


# ---- P2 decoded size
def test_decoded_request_size_is_bounded(monkeypatch):
    monkeypatch.setattr(server, "MAX_BODY", 1 << 20)
    seat = server.Seat()
    srv = server.start(seat, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        bomb = gzip.compress(b" " * (4 << 20))
        assert len(bomb) < 1 << 20
        st, _ = raw_post(
            seat,
            "/v1/chat/completions",
            bomb,
            {"Content-Type": "application/json", "Content-Encoding": "gzip"},
        )
        assert st == 413 and seat.store.get(1) is None
    finally:
        seat.stop.set()
        srv.shutdown()


# ---- P2 credentials in upstream error text
def test_upstream_key_is_scrubbed_from_error_text(stub, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SEAT_TEST_KEY", "sk-very-secret-123")
    stub.scenarios = [{"status": 401, "message": "bad key sk-very-secret-123 given"}]
    seat, srv = make_seat(stub, mode="free", key_env="SEAT_TEST_KEY")
    try:
        h = Harness(seat, "/v1/chat/completions", chat_body())
        h.result()
        assert b"sk-very-secret" not in h.data
        assert "sk-very-secret" not in json.dumps(seat.store.get(1))
    finally:
        seat.stop.set()
        srv.shutdown()


# ---- P2 cancel with Connection: close responses
def test_cancel_stops_the_reader_of_a_connection_close_response(stub):  # noqa: F811
    gate = threading.Event()
    stub.scenarios = [{"frames": text_stream("abcdefghij")["frames"], "hold_at": 2, "gate": gate}]
    cfg = upstream.Config(stub.url, "m", "", timeout=30)
    s = upstream.Stream(cfg, {"messages": []})
    wait_for(lambda: s.acc.chunks >= 2, "two chunks")
    s.cancel()
    s.t.join(3)
    gate.set()
    assert not s.t.is_alive()


# ---- P2 prefix matching does not merge side and main
def test_side_request_does_not_join_the_parents_thread():
    from test_seat_side import msg, req

    st = store.Store()
    a = st.add_turn(req([msg("user", "hi")]))
    b = st.add_turn(
        req(
            [msg("user", "hi"), msg("assistant", "yo"), msg("user", "more")],
            thread="T2",
            subagent="review",
        )
    )
    assert st.turn(a)["thread"] != st.turn(b)["thread"]


# ---- P2 wire details
def test_chat_release_keeps_reasoning():
    reply = {
        "text": "t",
        "reasoning": "because",
        "tool_calls": [],
        "finish_reason": "stop",
        "delay_ms": 0,
        "error": None,
    }
    kw: dict[str, Any] = dict(model="m", rid="r", created=1)
    assert wo.reply_json(reply, **kw)["choices"][0]["message"]["reasoning_content"] == "because"
    frames = b"".join(f for f, _ in wo.encode_reply(reply, **kw))
    assert b'"reasoning_content":"because"' in frames


def test_responses_stream_uses_one_sequence():
    kw: dict[str, Any] = dict(model="m", rid="r", created=1)
    ka = [wr.keepalive(n=i, **kw) for i in range(3)]
    reply = {
        "text": "t",
        "reasoning": "",
        "tool_calls": [],
        "finish_reason": "stop",
        "delay_ms": 0,
        "error": None,
    }
    evs = [json.loads(b.split(b"data: ", 1)[1]) for b in ka]
    evs += [
        json.loads(f.split(b"data: ", 1)[1]) for f, _ in wr.encode_reply(reply, seq_start=3, **kw)
    ]
    assert [e["sequence_number"] for e in evs] == list(range(len(evs)))
    assert [e["type"] for e in evs].count("response.created") == 1 and evs[0][
        "type"
    ] == "response.created"
    alone = [json.loads(f.split(b"data: ", 1)[1])["type"] for f, _ in wr.encode_reply(reply, **kw)]
    assert alone[:2] == ["response.created", "response.in_progress"]


def test_nonstreaming_responses_reports_incomplete():
    r = {
        "text": "t",
        "reasoning": "",
        "tool_calls": [],
        "finish_reason": "length",
        "delay_ms": 0,
        "error": None,
    }
    j = wr.reply_json(r, model="m", rid="r", created=1)
    assert j["status"] == "incomplete" and j["incomplete_details"] == {
        "reason": "max_output_tokens"
    }


def test_second_choice_is_not_blended_in():
    a = upstream.Acc()
    a.feed(
        {
            "choices": [
                {"index": 0, "delta": {"content": "one"}},
                {"index": 1, "delta": {"content": "TWO"}},
            ]
        }
    )
    assert a.snapshot()["text"] == "one"


def test_partial_tool_call_without_a_name_keeps_the_turn_list_working():
    a = upstream.Acc()
    a.feed({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1"}]}}]})
    reply = upstream.to_reply(a.snapshot())
    assert reply["tool_calls"][0]["name"] == ""
    st = store.Store()
    tid = st.add_turn(wo.parse_request(json.dumps(chat_body()), {}))
    st.answer(tid, reply)
    st._summary(st.turn(tid))


def test_malformed_edited_request_is_rejected_before_send(stub):  # noqa: F811
    seat, srv = make_seat(stub)
    try:
        Harness(seat, "/v1/chat/completions", chat_body())
        phase(seat, 1, "request_hold")
        bad = {"messages": [{"role": "assistant", "tool_calls": ["nope"]}]}
        assert api(seat, "/api/turn/1/send", {"body": bad})[0] == 400
        assert seat.store.get(1)["phase"] == "request_hold"
        api(seat, "/api/turn/1/reply", {"text": "bye"})
    finally:
        seat.stop.set()
        srv.shutdown()


def test_model_discovery_does_not_starve_keepalives(stub, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server, "KEEPALIVE", 0.2)
    monkeypatch.setattr(
        upstream.Config, "resolve_model", lambda self: time.sleep(1.5) or "stub-model"
    )
    seat, srv = make_seat(stub)
    try:
        h = Harness(seat, "/v1/chat/completions", chat_body())
        seen: list[int] = []

        def upstream_resolved():
            t = seat.store.get(1)
            if t and t["upstream"]:
                seen.append(h.data.count(b": waiting"))
                return True
            return seen

        wait_for(upstream_resolved, "upstream resolved")
        assert seen[0] >= 3
        api(seat, "/api/turn/1/reply", {"text": "bye"})
    finally:
        seat.stop.set()
        srv.shutdown()


# ---- P3 config dirs
def test_config_paths_are_absolute_quoted_and_checked(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    r = piconfig.write("my dir/cfg", 9999)  # ty: ignore[invalid-argument-type]  # str accepted on purpose
    assert r["dir"] == str(tmp_path / "my dir" / "cfg") and "'" in r["command"]
    c = piconfig.write_codex(tmp_path / "a b", 9999)
    assert "CODEX_HOME='" in c["interactive"]
    link = tmp_path / "evil"
    link.symlink_to(tmp_path / "a b")
    with pytest.raises(SystemExit):
        piconfig.write(link, 9999)
    open_dir = tmp_path / "open"
    open_dir.mkdir()
    open_dir.chmod(0o777)
    with pytest.raises(SystemExit):
        piconfig.write(open_dir, 9999)
    target = tmp_path / "victim.txt"
    target.write_text("keep")
    ok = tmp_path / "ok"
    piconfig.write(ok, 9999)
    (ok / "models.json").unlink()
    (ok / "models.json").symlink_to(target)
    piconfig.write(ok, 9999)
    assert target.read_text() == "keep"
