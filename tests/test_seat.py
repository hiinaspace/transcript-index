import http.client
import json
import os
import shutil
import subprocess
import threading
import time

import pytest

from tix.seat import piconfig, server, store
from tix.seat import wire_openai as wire

BODY = {
    "model": "seat",
    "stream": True,
    "stream_options": {"include_usage": True},
    "max_completion_tokens": 100,
    "messages": [
        {"role": "system", "content": "You are a test harness."},
        {
            "role": "user",
            "content": [{"type": "text", "text": "hi"}, {"type": "image_url", "image_url": {}}],
        },
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "hm",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "read", "arguments": '{"path":"a"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "file text"},
    ],
    "tools": [
        {
            "type": "function",
            "function": {
                "name": "read",
                "description": "Read a file",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
            },
        }
    ],
}
HDRS = {
    "Authorization": "Bearer sk-secret-value",
    "Content-Type": "application/json",
    "X-Api-Key": "k",
}


def parse(body=BODY):
    return wire.parse_request(json.dumps(body), HDRS)


def reassemble(frames):
    """What an OpenAI-style streaming client builds from the SSE frames."""
    text, calls, finish, usage, done = "", {}, None, None, False
    for raw, _ in frames:
        line = raw.decode().strip()
        assert line.startswith("data: ")
        payload = line[6:]
        if payload == "[DONE]":
            done = True
            continue
        o = json.loads(payload)
        if "error" in o:
            return {"error": o["error"]}
        if o.get("usage"):
            usage = o["usage"]
        for ch in o["choices"]:
            d = ch["delta"]
            text += d.get("content") or ""
            for tc in d.get("tool_calls", []):
                c = calls.setdefault(tc["index"], {"id": None, "name": "", "args": ""})
                c["id"] = tc.get("id") or c["id"]
                f = tc.get("function", {})
                c["name"] += f.get("name", "")
                c["args"] += f.get("arguments", "")
            finish = ch["finish_reason"] or finish
    return {
        "text": text,
        "calls": [calls[i] for i in sorted(calls)],
        "finish": finish,
        "usage": usage,
        "done": done,
    }


# ---------------------------------------------------------------- wire parsing


def test_parse_splits_system_tools_messages():
    r = parse()
    assert r["system"] == "You are a test harness."
    assert [m["role"] for m in r["messages"]] == ["user", "assistant", "tool"]
    assert r["messages"][0]["text"] == "hi\n[image_url]"
    assert r["messages"][1]["tool_calls"][0] == {
        "id": "c1",
        "name": "read",
        "arguments": '{"path":"a"}',
    }
    assert r["messages"][1]["extra"] == {"reasoning_content": "hm"}
    assert r["messages"][2]["tool_call_id"] == "c1"
    assert r["tools"][0]["name"] == "read" and r["tools"][0]["parameters"]["required"] == ["path"]
    assert r["params"]["max_completion_tokens"] == 100 and "messages" not in r["params"]
    assert wire.wants_stream(r)


def test_parse_redacts_secrets_and_keeps_raw():
    r = parse()
    flat = json.dumps(r["headers"])
    assert "sk-secret-value" not in flat and r["headers"]["Authorization"].startswith(
        "Bearer [redacted"
    )
    assert r["headers"]["X-Api-Key"].startswith("[redacted")
    assert r["headers"]["Content-Type"] == "application/json"
    assert json.loads(r["raw"]) == BODY


@pytest.mark.parametrize("bad", ["not json", "[]", '{"model":"x"}', '{"messages":[1]}'])
def test_parse_rejects_bad_bodies(bad):
    with pytest.raises(wire.BadRequest):
        wire.parse_request(bad, {})


# ---------------------------------------------------------------- stream encoding


def test_encode_text_and_tool_calls_roundtrip():
    reply = {
        "text": "ok then",
        "tool_calls": [
            {"name": "read", "arguments": {"path": "x y"}},
            {"name": "bash", "arguments": '{"command": "ls"'},
        ],
        "delay_ms": 0,
    }
    out = reassemble(
        wire.encode_reply(
            reply, model="seat", rid="r", created=1, request_tokens=10, id_prefix="call_7"
        )
    )
    assert out["done"] and out["text"] == "ok then" and out["finish"] == "tool_calls"
    assert [c["name"] for c in out["calls"]] == ["read", "bash"]
    assert [c["id"] for c in out["calls"]] == ["call_7_1", "call_7_2"]
    assert json.loads(out["calls"][0]["args"]) == {"path": "x y"}
    assert out["calls"][1]["args"] == '{"command": "ls"'  # malformed text passes through verbatim
    assert out["usage"]["prompt_tokens"] == 10 and out["usage"]["completion_tokens"] > 0


def test_encode_typed_mode_chunks_with_pauses_and_same_result():
    reply = {
        "text": "abcdefghij",
        "tool_calls": [{"name": "read", "arguments": {"path": "p" * 40}}],
        "delay_ms": 20,
    }
    frames = list(wire.encode_reply(reply, model="m", rid="r", created=1))
    assert sum(1 for _, p in frames if p > 0) > 6
    out = reassemble(frames)
    assert out["text"] == "abcdefghij" and json.loads(out["calls"][0]["args"]) == {"path": "p" * 40}


def test_encode_instant_mode_has_no_pauses():
    frames = list(
        wire.encode_reply({"text": "hello", "delay_ms": 0}, model="m", rid="r", created=1)
    )
    assert all(p == 0 for _, p in frames)


def test_encode_empty_and_finish_override_and_error():
    out = reassemble(
        wire.encode_reply({"text": "", "tool_calls": []}, model="m", rid="r", created=1)
    )
    assert out["text"] == "" and out["calls"] == [] and out["finish"] == "stop" and out["done"]
    out = reassemble(
        wire.encode_reply({"text": "x", "finish_reason": "length"}, model="m", rid="r", created=1)
    )
    assert out["finish"] == "length"
    out = reassemble(
        wire.encode_reply(
            {"error": {"status": 429, "message": "slow"}}, model="m", rid="r", created=1
        )
    )
    assert out["error"]["code"] == 429


def test_reply_json_nonstreaming():
    j = wire.reply_json(
        {"text": "t", "tool_calls": [{"name": "read", "arguments": {"a": 1}}]},
        model="m",
        rid="r",
        created=1,
    )
    ch = j["choices"][0]
    assert ch["finish_reason"] == "tool_calls" and ch["message"]["content"] == "t"
    assert json.loads(ch["message"]["tool_calls"][0]["function"]["arguments"]) == {"a": 1}


# ---------------------------------------------------------------- store lifecycle


def test_store_turn_lifecycle_and_diff():
    st = store.Store()
    r1 = parse()
    t1 = st.add_turn(r1)
    assert st.turn(t1)["state"] == "waiting" and st.turn(t1)["new_from"] == 0
    assert st.waiting_ids() == [1]
    assert st.answer(1, {"text": "x", "tool_calls": []}) and not st.answer(1, {"text": "y"})
    assert st.turn(1)["state"] == "answered"
    body2 = json.loads(json.dumps(BODY))
    body2["messages"].append({"role": "assistant", "content": "done"})
    body2["messages"].append({"role": "user", "content": "more"})
    t2 = st.add_turn(parse(body2))
    assert st.turn(t2)["new_from"] == 3 and not st.turn(t2)["prefix_changed"]
    body3 = json.loads(json.dumps(body2))
    body3["messages"][1]["content"] = "edited"
    t3 = st.add_turn(parse(body3))
    assert st.turn(t3)["prefix_changed"] and st.turn(t3)["new_from"] == 0
    assert st.abandon(t2) and not st.abandon(t2) and not st.answer(t2, {"text": "late"})
    assert [s["state"] for s in st.summaries()] == ["answered", "abandoned", "waiting"]
    assert not st.answer(99, {"text": "x"})


def test_store_wait_answer_timeout_and_wakeup():
    st = store.Store()
    tid = st.add_turn(parse())
    assert st.wait_answer(tid, 0.05) is None
    threading.Timer(0.05, lambda: st.answer(tid, {"text": "hi"})).start()
    assert st.wait_answer(tid, 3)["text"] == "hi"


def test_store_wait_version_wakes_on_new_turn():
    st = store.Store()
    v, _ = st.wait_version(-1, 0)
    threading.Timer(0.05, lambda: st.add_turn(parse())).start()
    v2, turns = st.wait_version(v, 3)
    assert v2 != v and len(turns) == 1
    assert st.wait_version(v2, 0.05)[0] == v2


def test_sizes_are_counted():
    sz = store.sizes(parse())
    assert (
        sz["system_chars"] == len("You are a test harness.")
        and sz["tools_chars"] > 0
        and sz["approx_tokens"] > 0
    )


# ---------------------------------------------------------------- reply validation


def test_clean_reply_validation():
    assert (
        server.clean_reply({"text": "a", "tool_calls": [{"name": "x", "arguments": "{bad"}]})[
            "tool_calls"
        ][0]["arguments"]
        == "{bad"
    )
    for bad in (
        {"text": 1},
        {"tool_calls": [{"arguments": {}}]},
        {"finish_reason": "weird"},
        {"delay_ms": 99999},
        {"error": {"status": 200}},
        [],
        {"tool_calls": [{"name": "x", "arguments": 5}]},
    ):
        with pytest.raises(server.BadReply):
            server.clean_reply(bad)


# ---------------------------------------------------------------- live server


@pytest.fixture
def live():
    seat = server.Seat(config_dir="/tmp/x")
    srv = server.start(seat, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield seat
    seat.stop.set()
    srv.shutdown()
    srv.server_close()


def call(seat, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", seat.port, timeout=10)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


def answer_later(seat, reply, tid=1):
    def go():
        for _ in range(200):
            if seat.store.waiting_ids():
                seat.store.answer(tid, server.clean_reply(reply))
                return
            time.sleep(0.02)

    threading.Thread(target=go, daemon=True).start()


def test_live_streaming_roundtrip(live):
    answer_later(live, {"text": "yo", "tool_calls": [{"name": "read", "arguments": {"path": "q"}}]})
    status, data = call(live, "POST", "/v1/chat/completions", json.dumps(BODY), HDRS)
    assert status == 200
    frames = [
        (f.encode() + b"\n\n", 0) for f in data.decode().split("\n\n") if f.startswith("data:")
    ]
    out = reassemble(frames)
    assert out["text"] == "yo" and out["calls"][0]["name"] == "read" and out["done"]
    t = live.store.get(1)
    assert t["state"] == "answered" and t["request"]["headers"]["Authorization"].find("secret") < 0


def test_live_nonstreaming_and_error(live):
    b = dict(BODY, stream=False)
    answer_later(live, {"text": "plain"})
    status, data = call(live, "POST", "/v1/chat/completions", json.dumps(b), HDRS)
    assert status == 200 and json.loads(data)["choices"][0]["message"]["content"] == "plain"
    answer_later(live, {"error": {"status": 429, "message": "slow down"}}, tid=2)
    status, data = call(live, "POST", "/v1/chat/completions", json.dumps(b), HDRS)
    assert status == 429 and "slow down" in data.decode()


def test_live_client_hangup_marks_abandoned(live):
    s = socket_to(live)
    body = json.dumps(BODY).encode()
    s.sendall(
        b"POST /v1/chat/completions HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
        + f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    for _ in range(100):
        if live.store.waiting_ids():
            break
        time.sleep(0.02)
    s.close()
    for _ in range(100):
        if live.store.get(1)["state"] == "abandoned":
            break
        time.sleep(0.05)
    assert live.store.get(1)["state"] == "abandoned"


def socket_to(seat):
    import socket

    return socket.create_connection(("127.0.0.1", seat.port), timeout=5)


def test_live_page_api_and_guards(live):
    assert call(live, "GET", "/")[0] == 200
    info = json.loads(call(live, "GET", "/api/info")[1])
    assert info["pi_command"].startswith("PI_CODING_AGENT_DIR=/tmp/x") and info["boot"]
    assert call(live, "GET", "/api/info", headers={"Host": "evil.example"})[0] == 403
    live.store.add_turn(parse())
    post = lambda body, **h: call(  # noqa: E731
        live, "POST", "/api/turn/1/reply", body, {"Content-Type": "application/json", **h}
    )  # noqa: E731
    assert post('{"text":"x"}', Origin="http://evil.example")[0] == 403
    assert post("not json")[0] == 400
    assert post('{"finish_reason":"nope"}')[0] == 400
    assert (
        call(live, "POST", "/api/turn/1/reply", '{"text":"x"}', {"Content-Type": "text/plain"})[0]
        == 415
    )
    assert post('{"text":"x"}', Origin=f"http://127.0.0.1:{live.port}")[0] == 200
    assert post('{"text":"x"}')[0] == 409
    assert call(live, "GET", "/api/turn/9")[0] == 404
    d = json.loads(call(live, "GET", "/api/turn/1")[1])
    assert d["state"] == "answered" and d["reply"]["text"] == "x"
    v = json.loads(call(live, "GET", "/api/turns?since=-1&wait=0")[1])
    assert v["turns"][0]["reply"] == "text"


def test_script_answerer(live):
    server.ScriptAnswerer(
        live, [{"text": "one"}, {"tool_calls": [{"name": "read", "arguments": {}}]}]
    ).start()
    for i in (1, 2, 3):
        live.store.add_turn(parse())
        assert live.store.wait_answer(i, 5) is not None
    assert [s["reply"] for s in live.store.summaries()] == ["text", "read", "text"]
    assert live.store.get(3)["reply"]["text"] == "(script exhausted)"


# ---------------------------------------------------------------- pi config + real pi loop

PI = os.environ.get("TIX_SEAT_PI")


def test_piconfig_writes_isolated_dir(tmp_path):
    r = piconfig.write(tmp_path / "cfg", 9999)
    m = json.loads((tmp_path / "cfg" / "models.json").read_text())
    p = m["providers"]["seat"]
    assert p["baseUrl"] == "http://127.0.0.1:9999/v1" and p["api"] == "openai-completions"
    assert (
        p["apiKey"] == "seat-dummy-key"
        and f"PI_CODING_AGENT_DIR={tmp_path / 'cfg'}" in r["command"]
    )


@pytest.mark.skipif(
    not (PI and shutil.which(PI) or PI and os.path.exists(PI)),
    reason="set TIX_SEAT_PI to a pi binary to run the real-harness loop",
)
def test_pi_print_mode_full_loop(tmp_path, live):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    home.mkdir()
    (work / "notes.txt").write_text("alpha\nbeta\n")
    piconfig.write(tmp_path / "cfg", live.port)
    server.ScriptAnswerer(
        live,
        [
            {
                "text": "Reading it.",
                "tool_calls": [{"name": "read", "arguments": {"path": "notes.txt"}}],
            },
            {"text": "It says alpha then beta."},
        ],
    ).start()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "PI_CODING_AGENT_DIR": str(tmp_path / "cfg"),
        "PI_OFFLINE": "1",
        "PI_SKIP_VERSION_CHECK": "1",
        "PI_TELEMETRY": "0",
    }
    assert PI is not None
    p = subprocess.run(
        [
            PI,
            "--provider",
            "seat",
            "--model",
            "seat",
            "--no-session",
            "-p",
            "what is in notes.txt?",
        ],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert p.returncode == 0, p.stderr
    assert "It says alpha then beta." in p.stdout
    turns = [live.store.get(i) for i in (1, 2)]
    assert live.store.get(3) is None
    assert [m["role"] for m in turns[0]["request"]["messages"]] == ["user"]
    assert {t["name"] for t in turns[0]["request"]["tools"]} >= {"read", "bash", "edit", "write"}
    msgs = turns[1]["request"]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool"]
    assert msgs[1]["tool_calls"][0]["name"] == "read" and "alpha\nbeta" in msgs[2]["text"]
    assert turns[1]["new_from"] == 1
