"""Pass-through tests: a scripted chat-completions stub stands in for the model. No network, no real model."""

import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tix.seat import server, upstream
from tix.seat import wire_openai as wo
from tix.seat import wire_responses as wr

# ---------------------------------------------------------------- the stub model


def sse(obj) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


def chunk(delta, finish=None, **kw):
    return {
        "id": "c",
        "object": "chat.completion.chunk",
        "model": "stub-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        **kw,
    }


def text_stream(text="hello from the model", reasoning=""):
    out = [chunk({"role": "assistant", "content": ""})]
    if reasoning:
        out += [
            chunk({"reasoning_content": reasoning[:4]}),
            chunk({"reasoning_content": reasoning[4:]}),
        ]
    out += [
        chunk({"content": text[:5]}),
        chunk({"content": text[5:]}),
        chunk({}, "stop"),
        {
            "id": "c",
            "choices": [],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        },
    ]
    return {"frames": out}


def tool_stream(name="read", args='{"path":"a.txt"}', cid="call_up_1"):
    return {
        "frames": [
            chunk(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": cid,
                            "type": "function",
                            "function": {"name": name, "arguments": ""},
                        }
                    ],
                }
            ),
            chunk({"tool_calls": [{"index": 0, "function": {"arguments": args[:6]}}]}),
            chunk({"tool_calls": [{"index": 0, "function": {"arguments": args[6:]}}]}),
            chunk({}, "tool_calls"),
        ]
    }


class Stub:
    """Serves scripted scenarios in order; records every request it receives."""

    def __init__(self):
        self.scenarios: list[dict] = []
        self.seen: list[dict] = []
        stub = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def do_GET(self):
                b = json.dumps({"data": [{"id": "stub-model"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stub.seen.append(
                    {"path": self.path, "body": body, "auth": self.headers.get("Authorization")}
                )
                sc = stub.scenarios.pop(0) if stub.scenarios else text_stream("(stub exhausted)")
                if sc.get("status"):
                    b = json.dumps({"error": {"message": sc.get("message", "boom")}}).encode()
                    self.send_response(sc["status"])
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                try:
                    for i, f in enumerate(sc["frames"]):
                        if sc.get("hold_at") == i:
                            sc["gate"].wait(10)
                        self.wfile.write(sse(f))
                        self.wfile.flush()
                        time.sleep(sc.get("delay", 0))
                    if sc.get("error_after") is not None:
                        self.wfile.write(sse({"error": {"message": "mid-stream failure"}}))
                    elif sc.get("truncate"):
                        pass
                    else:
                        self.wfile.write(b"data: [DONE]\n\n")
                except OSError:
                    pass

        class Quiet(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass

        self.srv = Quiet(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(
            target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/v1"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def stub():
    s = Stub()
    yield s
    s.close()


def make_seat(stub, mode="all", pattern="", key_env=""):
    cfg = upstream.Config(stub.url, "", key_env, timeout=5)
    seat = server.Seat(upstream_cfg=cfg, mode=mode, pattern=pattern)
    srv = server.start(seat, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return seat, srv


@pytest.fixture
def seat_all(stub):
    seat, srv = make_seat(stub)
    yield seat
    seat.stop.set()
    srv.shutdown()
    srv.server_close()


# ---------------------------------------------------------------- helpers


def api(seat, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", seat.port, timeout=10)
    if body is None:
        c.request("GET", path, headers=headers or {})
    else:
        c.request(
            "POST",
            path,
            body=json.dumps(body),
            headers={"Content-Type": "application/json", **(headers or {})},
        )
    r = c.getresponse()
    data = r.read()
    return r.status, (json.loads(data) if data[:1] in (b"{", b"[") else data)


class Harness(threading.Thread):
    """A harness client: posts one model request and collects the whole response."""

    def __init__(self, seat, path, body, headers=None, read_timeout=15):
        super().__init__(daemon=True)
        self.seat, self.path, self.body = seat, path, body
        self.headers = {"Content-Type": "application/json", **(headers or {})}
        self.timeout = read_timeout
        self.status, self.data, self.chunks = None, b"", []
        self.start()

    def run(self):
        c = http.client.HTTPConnection("127.0.0.1", self.seat.port, timeout=self.timeout)
        try:
            c.request("POST", self.path, body=json.dumps(self.body), headers=self.headers)
            r = c.getresponse()
            self.status = r.status
            while True:
                line = r.readline()
                if not line:
                    break
                self.data += line
                self.chunks.append(line)
        except OSError as e:
            self.error = e

    def result(self, t=15):
        self.join(t)
        assert not self.is_alive(), "harness request never finished"
        return self


def wait_for(fn, what="condition", t=10.0):
    end = time.monotonic() + t
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def phase(seat, tid, ph, t=10.0):
    wait_for(lambda: (seat.store.get(tid) or {}).get("phase") == ph, f"turn {tid} phase {ph}", t)
    return seat.store.get(tid)


def chat_body(text="hi", **kw):
    return {
        "model": "seat",
        "stream": True,
        "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": text}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read",
                    "description": "d",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }
        ],
        "temperature": 0.5,
        **kw,
    }


def chat_text(data: bytes) -> str:
    out = ""
    for ln in data.decode().splitlines():
        if ln.startswith("data: {"):
            for ch in json.loads(ln[6:]).get("choices", []):
                out += ch["delta"].get("content") or ""
    return out


# ---------------------------------------------------------------- the Responses -> chat mapping

R_BODY = {
    "model": "gpt-x",
    "stream": True,
    "tool_choice": "auto",
    "parallel_tool_calls": True,
    "store": False,
    "reasoning": {"effort": "high"},
    "include": ["reasoning.encrypted_content"],
    "prompt_cache_key": "k",
    "max_output_tokens": 500,
    "text": {"verbosity": "low"},
    "input": [
        {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": "rules"}],
        },
        {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": "more rules"}],
        },
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "do it"}]},
        {"type": "reasoning", "id": "r", "summary": [], "encrypted_content": "zzzz"},
        {
            "type": "function_call",
            "call_id": "c1",
            "name": "exec_command",
            "arguments": '{"cmd":"ls"}',
        },
        {"type": "function_call_output", "call_id": "c1", "output": "a.txt"},
        {"type": "custom_tool_call", "call_id": "c2", "name": "apply_patch", "input": "PATCH-TEXT"},
        {"type": "custom_tool_call_output", "call_id": "c2", "output": "Success"},
        {
            "type": "function_call",
            "call_id": "c3",
            "name": "write_stdin",
            "arguments": "{}",
            "namespace": "ns",
        },
        {"type": "function_call_output", "call_id": "c3", "output": "ok"},
        {"type": "local_shell_call", "id": "x", "action": {}},
        {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": "late note"}],
        },
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "next"},
                {"type": "input_image", "image_url": "x"},
            ],
        },
    ],
    "tools": [
        {
            "type": "function",
            "name": "exec_command",
            "description": "Runs",
            "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
        },
        {
            "type": "custom",
            "name": "apply_patch",
            "description": "Patch",
            "format": {"type": "grammar", "syntax": "lark", "definition": "start: x"},
        },
        {
            "type": "namespace",
            "name": "ns",
            "description": "g",
            "tools": [
                {
                    "type": "function",
                    "name": "write_stdin",
                    "description": "w",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
        },
        {"type": "web_search", "external_web_access": False},
    ],
}


def r_request(body=None):
    return wr.parse_request(json.dumps(body or R_BODY), {"Authorization": "Bearer dummy"})


def test_build_request_from_responses():
    body, notes, tmap = upstream.build_request(r_request(), "m")
    assert (
        body["model"] == "m"
        and body["stream"] is True
        and body["stream_options"] == {"include_usage": True}
    )
    m = body["messages"]
    assert m[0] == {"role": "system", "content": "rules\n\nmore rules"}
    assert [x["role"] for x in m] == [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
        "assistant",
        "tool",
        "user",
        "user",
    ]
    assert m[2]["tool_calls"][0]["function"] == {
        "name": "exec_command",
        "arguments": '{"cmd":"ls"}',
    }
    assert m[3] == {"role": "tool", "tool_call_id": "c1", "content": "a.txt"}
    assert json.loads(m[4]["tool_calls"][0]["function"]["arguments"]) == {"input": "PATCH-TEXT"}
    assert m[6]["tool_calls"][0]["function"]["name"] == "ns__write_stdin"
    assert m[8]["content"].startswith("[developer message]") and "late note" in m[8]["content"]
    names = [t["function"]["name"] for t in body["tools"]]
    assert names == ["exec_command", "apply_patch", "ns__write_stdin"]
    patch = body["tools"][1]["function"]
    assert patch["parameters"]["required"] == ["input"] and "start: x" in patch["description"]
    assert (
        body["max_tokens"] == 500
        and body["reasoning_effort"] == "high"
        and body["tool_choice"] == "auto"
    )
    assert body["parallel_tool_calls"] is True
    for k in (
        "store",
        "include",
        "prompt_cache_key",
        "text",
        "input",
        "reasoning",
        "max_output_tokens",
    ):
        assert k not in body
    joined = "\n".join(notes)
    assert "web_search" in joined and "1 reasoning item" in joined and "local_shell_call" in joined
    assert "freeform tool apply_patch" in joined and "namespace ns flattened" in joined
    assert "placeholder" in joined and "store" in joined and "prompt_cache_key" in joined
    assert tmap["apply_patch"] == {"name": "apply_patch", "namespace": "", "kind": "custom"}
    assert tmap["ns__write_stdin"] == {"name": "write_stdin", "namespace": "ns", "kind": "function"}


def test_map_reply_back():
    _, _, tmap = upstream.build_request(r_request(), "m")
    rep = {
        "text": "t",
        "reasoning": "r",
        "finish_reason": "tool_calls",
        "tool_calls": [
            {
                "id": "u1",
                "name": "apply_patch",
                "arguments": '{"input": "*** Begin Patch\\n*** End Patch"}',
            },
            {"id": "u2", "name": "ns__write_stdin", "arguments": "{}"},
            {"id": "u3", "name": "mystery", "arguments": "{}"},
            {"id": "u4", "name": "apply_patch", "arguments": "not json"},
        ],
    }
    out, notes = upstream.map_reply(rep, tmap)
    c = out["tool_calls"]
    assert (c[0]["name"], c[0]["kind"], c[0]["arguments"]) == (
        "apply_patch",
        "custom",
        "*** Begin Patch\n*** End Patch",
    )
    assert (c[1]["name"], c[1]["namespace"], c[1]["kind"]) == ("write_stdin", "ns", "function")
    assert c[2]["name"] == "mystery" and "kind" not in c[2]
    assert c[3]["arguments"] == "not json" and len(notes) == 1
    # and the harness-facing reply encodes as Responses items
    ev = b"".join(f for f, _ in wr.encode_reply(out, model="m", rid="r", created=1)).decode()
    assert '"type":"custom_tool_call"' in ev and '"namespace":"ns"' in ev


def test_tool_name_collisions_get_unique_names():
    b = json.loads(json.dumps(R_BODY))
    b["tools"] = [
        {"type": "function", "name": "a.b", "parameters": {}},
        {"type": "function", "name": "a b", "parameters": {}},
    ]
    body, _, tmap = upstream.build_request(r_request(b), "m")
    assert [t["function"]["name"] for t in body["tools"]] == ["a_b", "a_b_2"] and tmap["a_b_2"][
        "name"
    ] == "a b"


def test_chat_harness_body_is_forwarded_verbatim():
    req = wo.parse_request(json.dumps(chat_body(extra_field={"x": 1})), {})
    body, notes, tmap = upstream.build_request(req, "m")
    assert body["messages"] == chat_body()["messages"] and body["tools"] == chat_body()["tools"]
    assert body["extra_field"] == {"x": 1} and body["temperature"] == 0.5 and tmap == {}
    assert (
        body["model"] == "m"
        and body["stream_options"] == {"include_usage": True}
        and "model 'seat' replaced" in notes[0]
    )


def test_acc_reasoning_and_tool_call_chunks():
    a = upstream.Acc()
    for f in (
        text_stream("abcdefgh", reasoning="thinking")["frames"]
        + tool_stream("read", '{"path":"zz"}')["frames"][1:]
    ):
        a.feed(f)
    s = a.snapshot(done=True)
    assert (
        s["text"] == "abcdefgh" and s["reasoning"] == "thinking" and s["usage"]["total_tokens"] == 7
    )
    assert s["tool_calls"][0]["arguments"] == '{"path":"zz"}'


def test_break_mode_decisions():
    text, call = (
        {"tool_calls": []},
        {"tool_calls": [{"name": "bash"}, {"name": "write_stdin", "namespace": "ns"}]},
    )
    assert upstream.should_hold_request("all") and not upstream.should_hold_request("reply")
    assert upstream.should_hold_reply("all", "", text) and upstream.should_hold_reply(
        "reply", "", text
    )
    assert not upstream.should_hold_reply("tool", "", text) and upstream.should_hold_reply(
        "tool", "", call
    )
    assert upstream.should_hold_reply("tool", "ba*", call) and upstream.should_hold_reply(
        "tool", "stdin", call
    )
    assert upstream.should_hold_reply("tool", "ns.write*", call) and upstream.should_hold_reply(
        "tool", "nope, bash", call
    )
    assert not upstream.should_hold_reply("tool", "edit", call) and not upstream.should_hold_reply(
        "free", "", call
    )


def test_config_validation_and_display(monkeypatch):
    with pytest.raises(ValueError):
        upstream.Config("ftp://x/v1")
    monkeypatch.delenv("SEAT_TEST_KEY", raising=False)
    with pytest.raises(ValueError):
        upstream.Config("http://example.invalid/v1", key_env="SEAT_TEST_KEY")
    monkeypatch.setenv("SEAT_TEST_KEY", "sk-very-secret")
    c = upstream.Config("http://user:pw@example.invalid:8080/v1/", key_env="SEAT_TEST_KEY")
    assert c.display() == "http://example.invalid:8080/v1" and "sk-very-secret" not in json.dumps(
        c.info()
    )
    assert "pw" not in c.display()


# ---------------------------------------------------------------- live: breakpoints


def test_request_hold_send_reply_hold_release(stub, seat_all, monkeypatch):
    stub.scenarios = [text_stream("hello from the model", reasoning="pondering")]
    h = Harness(seat_all, "/v1/chat/completions", chat_body())
    t = phase(seat_all, 1, "request_hold")
    assert stub.seen == []  # nothing leaves before the human says so
    assert (
        t["upstream"]["body"]["messages"][1]["content"] == "hi"
        and t["upstream"]["model"] == "stub-model"
    )
    assert api(seat_all, "/api/turn/1/release", {})[0] == 409  # wrong phase
    assert api(seat_all, "/api/turn/1/send", {})[0] == 200
    t = phase(seat_all, 1, "reply_hold")
    assert (
        stub.seen[0]["body"]["model"] == "stub-model" and stub.seen[0]["body"]["temperature"] == 0.5
    )
    assert (
        t["model_reply"]["text"] == "hello from the model"
        and t["model_reply"]["reasoning"] == "pondering"
    )
    assert h.is_alive()  # the harness has seen nothing yet
    assert chat_text(h.data) == ""
    assert api(seat_all, "/api/turn/1/release", {})[0] == 200
    h.result()
    assert chat_text(h.data) == "hello from the model"
    t = seat_all.store.get(1)
    assert (
        t["state"] == "answered"
        and t["source"] == "model"
        and t["model_reply"]["text"] == t["reply"]["text"]
    )
    assert (
        t["upstream"]["sent"]["body"] == t["upstream"]["body"]
        and t["upstream"]["sent"]["edited"] is False
    )


def test_edit_request_then_send(stub, seat_all):
    stub.scenarios = [text_stream("ok")]
    h = Harness(seat_all, "/v1/chat/completions", chat_body())
    t = phase(seat_all, 1, "request_hold")
    edited = json.loads(json.dumps(t["upstream"]["body"]))
    edited["messages"][0]["content"] = "edited system"
    edited["temperature"] = 0.0
    edited["tools"] = []
    assert api(seat_all, "/api/turn/1/send", {"body": {"no": "messages"}})[0] == 400
    assert api(seat_all, "/api/turn/1/send", {"body": edited})[0] == 200
    phase(seat_all, 1, "reply_hold")
    sent = stub.seen[0]["body"]
    assert (
        sent["messages"][0]["content"] == "edited system"
        and sent["temperature"] == 0.0
        and sent["tools"] == []
    )
    t = seat_all.store.get(1)
    assert (
        t["upstream"]["sent"]["edited"] is True and t["upstream"]["body"]["temperature"] == 0.5
    )  # original kept
    api(seat_all, "/api/turn/1/release", {})
    h.result()


def test_edit_reply_before_release(stub, seat_all):
    stub.scenarios = [tool_stream("read", '{"path":"a.txt"}')]
    h = Harness(seat_all, "/v1/chat/completions", chat_body())
    phase(seat_all, 1, "request_hold")
    api(seat_all, "/api/turn/1/send", {})
    t = phase(seat_all, 1, "reply_hold")
    rep = t["model_reply"]
    assert rep["tool_calls"][0]["name"] == "read" and rep["tool_calls"][0]["id"] == "call_up_1"
    rep = json.loads(json.dumps(rep))
    rep["text"] = "editing the call"
    rep["tool_calls"][0]["name"] = "write"
    rep["tool_calls"][0]["arguments"] = '{"path":"b.txt"}'
    assert api(seat_all, "/api/turn/1/release", {"reply": {"text": 5}})[0] == 400
    assert api(seat_all, "/api/turn/1/release", {"reply": rep})[0] == 200
    h.result()
    d = h.data.decode()
    assert '"name":"write"' in d and "b.txt" in d and "a.txt" not in d and "editing the call" in d
    t = seat_all.store.get(1)
    assert t["source"] == "model-edited" and t["model_reply"]["tool_calls"][0]["name"] == "read"


def test_discard_reply_and_answer_by_hand(stub, seat_all):
    stub.scenarios = [text_stream("model words")]
    h = Harness(seat_all, "/v1/chat/completions", chat_body())
    phase(seat_all, 1, "request_hold")
    api(seat_all, "/api/turn/1/send", {})
    phase(seat_all, 1, "reply_hold")
    assert api(seat_all, "/api/turn/1/reply", {"text": "my own words"})[0] == 200
    h.result()
    assert chat_text(h.data) == "my own words"
    t = seat_all.store.get(1)
    assert t["source"] == "human" and t["model_reply"]["text"] == "model words"


def test_answer_myself_at_request_hold_never_contacts_upstream(stub, seat_all):
    h = Harness(seat_all, "/v1/chat/completions", chat_body())
    phase(seat_all, 1, "request_hold")
    assert api(seat_all, "/api/turn/1/reply", {"text": "by hand"})[0] == 200
    h.result()
    assert chat_text(h.data) == "by hand" and stub.seen == []


def test_resend_goes_back_to_request_hold(stub, seat_all):
    stub.scenarios = [text_stream("first"), text_stream("second")]
    h = Harness(seat_all, "/v1/chat/completions", chat_body())
    phase(seat_all, 1, "request_hold")
    api(seat_all, "/api/turn/1/send", {})
    phase(seat_all, 1, "reply_hold")
    assert api(seat_all, "/api/turn/1/resend", {})[0] == 200
    phase(seat_all, 1, "request_hold")
    api(seat_all, "/api/turn/1/send", {})
    wait_for(lambda: seat_all.store.get(1)["model_reply"]["text"] == "second", "second reply")
    phase(seat_all, 1, "reply_hold")
    api(seat_all, "/api/turn/1/release", {})
    h.result()
    assert chat_text(h.data) == "second" and len(stub.seen) == 2


def test_mode_reply_skips_request_hold(stub):
    seat, srv = make_seat(stub, mode="reply")
    try:
        stub.scenarios = [text_stream("fast")]
        h = Harness(seat, "/v1/chat/completions", chat_body())
        phase(seat, 1, "reply_hold")
        assert len(stub.seen) == 1
        api(seat, "/api/turn/1/release", {})
        assert chat_text(h.result().data) == "fast"
    finally:
        seat.stop.set()
        srv.shutdown()


def test_mode_free_records_without_stopping(stub):
    seat, srv = make_seat(stub, mode="free")
    try:
        stub.scenarios = [text_stream("through")]
        h = Harness(seat, "/v1/chat/completions", chat_body())
        assert chat_text(h.result().data) == "through"
        t = seat.store.get(1)
        assert (
            t["state"] == "answered"
            and t["source"] == "model"
            and t["upstream"]["sent"] is not None
        )
    finally:
        seat.stop.set()
        srv.shutdown()


def test_mode_tool_holds_only_matching_tool_calls(stub):
    seat, srv = make_seat(stub, mode="tool", pattern="bash")
    try:
        stub.scenarios = [text_stream("plain"), tool_stream("read"), tool_stream("bash", "{}")]
        assert (
            chat_text(Harness(seat, "/v1/chat/completions", chat_body("one")).result().data)
            == "plain"
        )
        h = Harness(
            seat, "/v1/chat/completions", chat_body("two")
        ).result()  # read does not match "bash"
        assert '"name":"read"' in h.data.decode()
        h = Harness(seat, "/v1/chat/completions", chat_body("three"))
        phase(seat, 3, "reply_hold")
        assert h.is_alive()
        api(seat, "/api/turn/3/release", {})
        assert '"name":"bash"' in h.result().data.decode()
    finally:
        seat.stop.set()
        srv.shutdown()


def test_mode_can_change_from_the_page(stub, seat_all):
    assert api(seat_all, "/api/info")[1]["mode"] == "all"
    assert api(seat_all, "/api/mode", {"mode": "nonsense"})[0] == 400
    assert api(seat_all, "/api/mode", {"mode": "tool", "pattern": " edit* "})[0] == 200
    i = api(seat_all, "/api/info")[1]
    assert i["mode"] == "tool" and i["pattern"] == "edit*" and i["upstream"]["model"] == ""


def test_midstream_error_is_held_then_forwarded(stub, seat_all):
    stub.scenarios = [
        {
            **text_stream("partial words"),
            "frames": text_stream("partial words")["frames"][:3],
            "error_after": 3,
        }
    ]
    h = Harness(seat_all, "/v1/chat/completions", chat_body())
    phase(seat_all, 1, "request_hold")
    api(seat_all, "/api/turn/1/send", {})
    t = phase(seat_all, 1, "upstream_error")
    assert "mid-stream failure" in t["partial"]["error"] and t["partial"]["text"].startswith(
        "partia"
    )
    assert api(seat_all, "/api/turn/1/release", {})[0] == 200
    h.result()
    assert "mid-stream failure" in h.data.decode() and chat_text(h.data) == ""
    assert seat_all.store.get(1)["source"] == "error"


def test_upstream_http_error_then_retry(stub, seat_all):
    stub.scenarios = [{"status": 503, "message": "overloaded"}, text_stream("recovered")]
    h = Harness(seat_all, "/v1/chat/completions", chat_body())
    phase(seat_all, 1, "request_hold")
    api(seat_all, "/api/turn/1/send", {})
    t = phase(seat_all, 1, "upstream_error")
    assert "503" in t["partial"]["error"] and "overloaded" in t["partial"]["error"]
    api(seat_all, "/api/turn/1/send", {})  # retry as is, no second request hold
    phase(seat_all, 1, "reply_hold")
    api(seat_all, "/api/turn/1/release", {})
    assert chat_text(h.result().data) == "recovered" and len(stub.seen) == 2


def test_truncated_stream_is_an_error_and_free_mode_forwards_it(stub):
    seat, srv = make_seat(stub, mode="free")
    try:
        stub.scenarios = [{"frames": text_stream("cut")["frames"][:3], "truncate": True}]
        h = Harness(seat, "/v1/chat/completions", chat_body()).result()
        assert "closed the stream" in h.data.decode()
        assert seat.store.get(1)["source"] == "error"
    finally:
        seat.stop.set()
        srv.shutdown()


def test_slow_stream_shows_partial_and_can_be_stopped(stub, seat_all):
    gate = threading.Event()
    frames = text_stream("abcdefghij")["frames"]
    stub.scenarios = [{"frames": frames, "hold_at": 2, "gate": gate}]
    h = Harness(seat_all, "/v1/chat/completions", chat_body())
    phase(seat_all, 1, "request_hold")
    api(seat_all, "/api/turn/1/send", {})
    t = phase(seat_all, 1, "streaming")
    wait_for(
        lambda: (seat_all.store.get(1)["partial"] or {}).get("text") == "abcde",
        "first piece shown while stalled",
    )
    assert api(seat_all, "/api/turn/1/release", {})[0] == 409
    api(seat_all, "/api/turn/1/stop", {})
    t = phase(seat_all, 1, "reply_hold")
    assert t["upstream"]["stopped"] is True and t["model_reply"]["text"] == "abcde"
    gate.set()
    api(seat_all, "/api/turn/1/release", {})
    h.result()


def test_slow_stream_completes_when_unstopped(stub, seat_all):
    stub.scenarios = [{**text_stream("slow and steady"), "delay": 0.05}]
    h = Harness(seat_all, "/v1/chat/completions", chat_body())
    phase(seat_all, 1, "request_hold")
    api(seat_all, "/api/turn/1/send", {})
    t = phase(seat_all, 1, "reply_hold")
    assert t["model_reply"]["text"] == "slow and steady"
    api(seat_all, "/api/turn/1/release", {})
    h.result()


# ---------------------------------------------------------------- live: Responses harness through chat upstream


def test_responses_harness_freeform_tool_roundtrip(stub, seat_all):
    stub.scenarios = [
        tool_stream("apply_patch", json.dumps({"input": "*** Begin Patch\n*** End Patch\n"}))
    ]
    hdr = {
        "x-codex-turn-metadata": json.dumps(
            {"agent_name": "/root", "request_kind": "turn", "thread_source": "user"}
        )
    }
    h = Harness(seat_all, "/v1/responses", R_BODY, hdr)
    t = phase(seat_all, 1, "request_hold")
    assert any("web_search" in n for n in t["upstream"]["notes"])
    api(seat_all, "/api/turn/1/send", {})
    t = phase(seat_all, 1, "reply_hold")
    assert t["model_reply"]["tool_calls"][0]["kind"] == "custom"
    api(seat_all, "/api/turn/1/release", {})
    h.result()
    sent = stub.seen[0]["body"]
    assert [x["function"]["name"] for x in sent["tools"]] == [
        "exec_command",
        "apply_patch",
        "ns__write_stdin",
    ]
    items = [json.loads(ln[6:]) for ln in h.data.decode().splitlines() if ln.startswith("data: ")]
    done = [i["item"] for i in items if i["type"] == "response.output_item.done"]
    assert (
        done[0]["type"] == "custom_tool_call"
        and done[0]["input"] == "*** Begin Patch\n*** End Patch\n"
    )
    assert done[0]["name"] == "apply_patch" and items[-1]["type"] == "response.completed"


# ---------------------------------------------------------------- live: holds must not make the harness give up


@pytest.mark.parametrize(
    "path,body,marker",
    [
        ("/v1/responses", R_BODY, b"event: response.in_progress"),
        ("/v1/chat/completions", chat_body(), b": waiting for the model"),
    ],
)
def test_keepalive_bytes_flow_during_a_hold(stub, seat_all, monkeypatch, path, body, marker):
    monkeypatch.setattr(server, "KEEPALIVE", 0.2)
    stub.scenarios = [text_stream("late")]
    h = Harness(seat_all, path, body)
    phase(seat_all, 1, "request_hold")
    wait_for(lambda: h.data.count(marker) >= 3, "keepalives during the request hold")
    api(seat_all, "/api/turn/1/send", {})
    phase(seat_all, 1, "reply_hold")
    n = h.data.count(marker)
    wait_for(lambda: h.data.count(marker) >= n + 2, "keepalives during the reply hold")
    api(seat_all, "/api/turn/1/release", {})
    h.result()
    assert b"late" in h.data


def test_harness_hanging_up_during_a_hold_abandons_the_turn(stub, seat_all):
    c = http.client.HTTPConnection("127.0.0.1", seat_all.port, timeout=5)
    c.request(
        "POST",
        "/v1/chat/completions",
        body=json.dumps(chat_body()),
        headers={"Content-Type": "application/json"},
    )
    r = c.getresponse()
    assert r.status == 200
    phase(seat_all, 1, "request_hold")
    r.close()
    c.close()
    wait_for(lambda: seat_all.store.get(1)["state"] == "abandoned", "abandon")
    assert api(seat_all, "/api/turn/1/send", {})[0] == 409


# ---------------------------------------------------------------- secrets and access


def test_key_comes_from_env_and_never_reaches_the_page(stub, monkeypatch):
    monkeypatch.setenv("SEAT_TEST_KEY", "sk-very-secret-value")
    seat, srv = make_seat(stub, mode="free", key_env="SEAT_TEST_KEY")
    try:
        stub.scenarios = [text_stream("x")]
        Harness(
            seat, "/v1/chat/completions", chat_body(), {"Authorization": "Bearer harness-dummy"}
        ).result()
        assert stub.seen[0]["auth"] == "Bearer sk-very-secret-value"
        everything = json.dumps(
            [api(seat, "/api/info")[1], api(seat, "/api/turns")[1], api(seat, "/api/turn/1")[1]]
        )
        assert "sk-very-secret-value" not in everything and "harness-dummy" not in everything
        assert api(seat, "/api/info")[1]["upstream"] == {
            "url": upstream.Config(stub.url).display(),
            "model": "",
            "key_env": "SEAT_TEST_KEY",
            "has_key": True,
        }
    finally:
        seat.stop.set()
        srv.shutdown()


def test_page_actions_check_host_and_origin(stub, seat_all):
    Harness(seat_all, "/v1/chat/completions", chat_body())
    phase(seat_all, 1, "request_hold")
    for path in ("/api/turn/1/send", "/api/mode", "/api/turn/1/reply"):
        assert (
            api(seat_all, path, {"mode": "free", "text": "x"}, {"Host": "evil.example"})[0] == 403
        )
        assert (
            api(seat_all, path, {"mode": "free", "text": "x"}, {"Origin": "http://evil.example"})[0]
            == 403
        )
    assert seat_all.mode()[0] == "all" and seat_all.store.get(1)["phase"] == "request_hold"


def test_upstream_actions_404_without_upstream():
    seat = server.Seat()
    srv = server.start(seat, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        assert api(seat, "/api/turn/1/send", {})[0] == 404
        assert api(seat, "/api/info")[1]["upstream"] is None
    finally:
        seat.stop.set()
        srv.shutdown()


def test_script_and_upstream_are_exclusive(tmp_path):
    with pytest.raises(SystemExit):
        server.main(
            script=str(tmp_path / "x.json"),
            upstream_cfg=upstream.Config("http://example.invalid/v1"),
        )


def test_codex_config_has_idle_backstop(tmp_path):
    from tix.seat import piconfig

    piconfig.write_codex(tmp_path / "c", 9999)
    assert "stream_idle_timeout_ms = 3600000" in (tmp_path / "c" / "config.toml").read_text()
