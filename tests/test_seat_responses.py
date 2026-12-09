import http.client
import json
import os
import shutil
import subprocess
import threading

import pytest

from tix.seat import piconfig, server, store
from tix.seat import wire_responses as wr

HDRS = {
    "Authorization": "Bearer sk-x",
    "Content-Type": "application/json",
    "x-codex-turn-metadata": json.dumps(
        {"agent_name": "/root", "request_kind": "turn", "thread_source": "user"}
    ),
}

BODY = {
    "model": "m",
    "stream": True,
    "tool_choice": "auto",
    "parallel_tool_calls": True,
    "reasoning": {"effort": "medium"},
    "store": False,
    "include": ["reasoning.encrypted_content"],
    "prompt_cache_key": "thread-A",
    "client_metadata": {"thread_id": "thread-A"},
    "input": [
        {
            "type": "message",
            "id": "m1",
            "role": "developer",
            "content": [{"type": "input_text", "text": "base rules"}],
        },
        {
            "type": "message",
            "id": "m2",
            "role": "developer",
            "content": [{"type": "input_text", "text": "skills"}],
        },
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "do it"}]},
        {
            "type": "reasoning",
            "id": "r1",
            "summary": [{"type": "summary_text", "text": "thinking"}],
            "encrypted_content": "abcd",
        },
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "on it"}],
        },
        {
            "type": "function_call",
            "call_id": "c1",
            "name": "exec_command",
            "arguments": '{"cmd":"ls"}',
        },
        {
            "type": "function_call",
            "call_id": "c2",
            "name": "write_stdin",
            "arguments": "{}",
            "namespace": "ns",
        },
        {"type": "function_call_output", "call_id": "c1", "output": "file.txt"},
        {
            "type": "function_call_output",
            "call_id": "c2",
            "output": [{"type": "input_text", "text": "ok"}],
        },
        {
            "type": "custom_tool_call",
            "call_id": "c3",
            "name": "apply_patch",
            "input": "*** Begin Patch\n*** End Patch",
        },
        {"type": "custom_tool_call_output", "call_id": "c3", "output": "Success"},
        {
            "type": "local_shell_call",
            "id": "x",
            "status": "completed",
            "action": {"type": "exec", "command": ["ls"]},
        },
        {"type": "brand_new_item_type", "payload": {"a": 1}},
    ],
    "tools": [
        {
            "type": "function",
            "name": "exec_command",
            "description": "Runs",
            "parameters": {
                "type": "object",
                "properties": {"cmd": {"type": "string"}},
                "required": ["cmd"],
            },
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
            "description": "group",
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
        {"type": "future_tool", "foo": 1},
    ],
}


def parse(body=BODY, headers=HDRS):
    return wr.parse_request(json.dumps(body), headers)


def test_parse_items_never_dropped_and_mapped():
    r = parse()
    assert [p["role"] for p in r["system_parts"]] == ["developer", "developer"] and r[
        "system"
    ].startswith("base rules")
    roles = [(m["role"], m.get("kind")) for m in r["messages"]]
    assert roles == [
        ("user", None),
        ("reasoning", "reasoning"),
        ("assistant", None),
        ("tool", "function_call_output"),
        ("tool", "function_call_output"),
        ("assistant", None),
        ("tool", "custom_tool_call_output"),
        ("item", "local_shell_call"),
        ("item", "brand_new_item_type"),
    ]
    a = r["messages"][2]
    assert [(c["name"], c["kind"], c.get("namespace")) for c in a["tool_calls"]] == [
        ("exec_command", "function", None),
        ("write_stdin", "function", "ns"),
    ]  # merged into the assistant message
    assert r["messages"][5]["tool_calls"][0] == {
        "id": "c3",
        "name": "apply_patch",
        "kind": "custom",
        "arguments": "*** Begin Patch\n*** End Patch",
    }
    assert r["messages"][4]["text"] == "ok" and r["messages"][4]["tool_call_id"] == "c2"
    assert "brand_new_item_type" in r["messages"][8]["text"] and r["messages"][1]["extra"] == {
        "encrypted_content": "4 chars"
    }
    assert r["params"]["reasoning"] == {"effort": "medium"} and "input" not in r["params"]


def test_parse_tool_kinds():
    r = parse()
    kinds = [(t["label"], t["kind"]) for t in r["tools"]]
    assert kinds == [
        ("exec_command", "function"),
        ("apply_patch", "custom"),
        ("ns", "namespace"),
        ("ns.write_stdin", "function"),
        ("web_search", "web_search"),
        ("future_tool", "future_tool"),
    ]
    assert r["tools"][1]["format"]["syntax"] == "lark"
    assert r["tools"][2]["callable"] is False and r["tools"][3]["namespace"] == "ns"
    assert store.sizes(r)["tools_chars"] > 0


def test_conv_key_and_label_and_string_input():
    r = parse()
    assert r["conv"] == "thread-A" and r["conv_label"] == "/root turn user"
    r2 = wr.parse_request(json.dumps({"input": "hello", "model": "m"}), {})
    assert r2["messages"] == [{"role": "user", "text": "hello"}] and r2["conv"] == ""
    for bad in ("nope", "{}", '{"input": 5}'):
        with pytest.raises(wr.BadRequest):
            wr.parse_request(bad, {})


def test_headers_redacted():
    assert "sk-x" not in json.dumps(parse()["headers"])


def events(frames):
    out = []
    for raw, _ in frames:
        head, data = raw.decode().strip().split("\n", 1)
        t = head.removeprefix("event: ")
        o = json.loads(data.removeprefix("data: "))
        assert o["type"] == t
        out.append(o)
    assert [o["sequence_number"] for o in out] == list(range(len(out)))
    return out


def test_encode_full_reply_shapes_and_order():
    reply = {
        "reasoning": "hmm",
        "text": "hi there",
        "tool_calls": [
            {"name": "exec_command", "arguments": {"cmd": "ls"}},
            {"name": "apply_patch", "kind": "custom", "arguments": "PATCH"},
            {"name": "write_stdin", "namespace": "ns", "arguments": "{bad"},
        ],
        "delay_ms": 0,
    }
    ev = events(
        wr.encode_reply(
            reply, model="m", rid="resp1", created=5, request_tokens=7, id_prefix="call_3"
        )
    )
    types = [e["type"] for e in ev]
    assert types[0] == "response.created" and types[-1] == "response.completed"
    done = [e["item"] for e in ev if e["type"] == "response.output_item.done"]
    assert [i["type"] for i in done] == [
        "reasoning",
        "message",
        "function_call",
        "custom_tool_call",
        "function_call",
    ]
    assert done[1]["content"][0]["text"] == "hi there" and done[0]["summary"][0]["text"] == "hmm"
    assert done[2]["call_id"] == "call_3_1" and json.loads(done[2]["arguments"]) == {"cmd": "ls"}
    assert (
        done[3]["input"] == "PATCH"
        and done[4]["arguments"] == "{bad"
        and done[4]["namespace"] == "ns"
    )
    assert (
        "".join(e["delta"] for e in ev if e["type"] == "response.output_text.delta") == "hi there"
    )
    final = ev[-1]["response"]
    assert (
        final["output"] == done
        and final["usage"]["input_tokens"] == 7
        and final["status"] == "completed"
    )


def test_encode_typed_mode_and_empty_and_incomplete_and_error():
    ev = list(wr.encode_reply({"text": "abcdefgh", "delay_ms": 10}, model="m", rid="r", created=1))
    assert sum(1 for _, p in ev if p) >= 3
    ev = events(wr.encode_reply({"text": ""}, model="m", rid="r", created=1))
    assert [e["type"] for e in ev][-1] == "response.completed" and ev[-1]["response"][
        "output"
    ] == []
    ev = events(
        wr.encode_reply({"text": "x", "finish_reason": "length"}, model="m", rid="r", created=1)
    )
    assert (
        ev[-1]["type"] == "response.incomplete"
        and ev[-1]["response"]["incomplete_details"]["reason"] == "max_output_tokens"
    )
    ev = events(
        wr.encode_reply(
            {"error": {"status": 429, "message": "slow"}}, model="m", rid="r", created=1
        )
    )
    assert [e["type"] for e in ev] == ["response.failed"] and ev[0]["response"]["error"][
        "message"
    ] == "slow"


def test_reply_json():
    j = wr.reply_json(
        {"text": "t", "tool_calls": [{"name": "x", "arguments": {}}]}, model="m", rid="r", created=1
    )
    assert [i["type"] for i in j["output"]] == ["message", "function_call"]


def test_store_diff_is_per_conversation():
    st = store.Store()
    a = parse()
    b = json.loads(json.dumps(BODY))
    b["prompt_cache_key"] = "thread-B"
    b["client_metadata"] = {"thread_id": "thread-B"}
    b["input"] = b["input"][:3] + [{"type": "message", "role": "user", "content": "side question"}]
    st.add_turn(a)
    t2 = st.add_turn(parse(b))  # other thread: its own history, no diff against thread A
    assert st.turn(t2)["prev_id"] is None and st.turn(t2)["new_from"] == 0
    c = json.loads(json.dumps(BODY))
    c["input"] = c["input"] + [{"type": "message", "role": "user", "content": "next"}]
    t3 = st.add_turn(parse(c))  # thread A again: diff against turn 1, not turn 2
    assert st.turn(t3)["prev_id"] == 1 and st.turn(t3)["new_from"] == len(a["messages"])
    assert {s["conv"] for s in st.summaries()} == {"thread-A", "thread-B"}


# ---------------------------------------------------------------- live server


@pytest.fixture
def live():
    seat = server.Seat()
    srv = server.start(seat, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield seat
    seat.stop.set()
    srv.shutdown()
    srv.server_close()


def post(seat, path, body, headers):
    c = http.client.HTTPConnection("127.0.0.1", seat.port, timeout=10)
    c.request("POST", path, body=body, headers=headers)
    r = c.getresponse()
    return r.status, r.read()


def test_live_responses_stream_and_compressed_body(live):
    from compression import zstd

    server.ScriptAnswerer(
        live,
        [
            {
                "text": "yo",
                "tool_calls": [{"name": "apply_patch", "kind": "custom", "arguments": "P"}],
            }
        ],
    ).start()
    body = zstd.compress(json.dumps(BODY).encode())
    st, data = post(live, "/v1/responses", body, {**HDRS, "Content-Encoding": "zstd"})
    assert st == 200
    types = [
        ln.removeprefix("event: ") for ln in data.decode().split("\n") if ln.startswith("event: ")
    ]
    assert types[0] == "response.created" and types[-1] == "response.completed"
    assert live.store.get(1)["request"]["conv"] == "thread-A"


def test_live_responses_nonstream_and_bad_encoding(live):
    server.ScriptAnswerer(live, [{"text": "plain"}]).start()
    b = dict(BODY, stream=False)
    st, data = post(live, "/v1/responses", json.dumps(b), HDRS)
    assert st == 200 and json.loads(data)["output"][0]["content"][0]["text"] == "plain"
    st, _ = post(live, "/v1/responses", b"x", {**HDRS, "Content-Encoding": "br"})
    assert st == 400


def test_clean_reply_new_fields():
    r = server.clean_reply(
        {
            "reasoning": "r",
            "tool_calls": [{"name": "a", "kind": "custom", "namespace": "n", "arguments": "x"}],
        }
    )
    assert r["reasoning"] == "r" and r["tool_calls"][0] == {
        "name": "a",
        "arguments": "x",
        "kind": "custom",
        "namespace": "n",
    }
    with pytest.raises(server.BadReply):
        server.clean_reply({"reasoning": 3})


def test_codex_config_is_isolated(tmp_path):
    r = piconfig.write_codex(tmp_path / "ch", 9998)
    t = (tmp_path / "ch" / "config.toml").read_text()
    assert 'base_url = "http://127.0.0.1:9998/v1"' in t and 'wire_api = "responses"' in t
    assert (
        not (tmp_path / "ch" / "auth.json").exists() and "SEAT_API_KEY=seat-dummy-key" in r["exec"]
    )
    assert f"CODEX_HOME={tmp_path / 'ch'}" in r["interactive"]


# ---------------------------------------------------------------- real codex loop

CODEX = os.environ.get("TIX_SEAT_CODEX")


@pytest.mark.skipif(
    not (CODEX and (shutil.which(CODEX) or os.path.exists(CODEX))),
    reason="set TIX_SEAT_CODEX to a codex binary to run the real-harness loop",
)
def test_codex_exec_full_loop(tmp_path, live):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    home.mkdir()
    ch = tmp_path / "codexhome"
    piconfig.write_codex(ch, live.port)
    server.ScriptAnswerer(
        live,
        [
            {
                "text": "Looking.",
                "tool_calls": [
                    {"name": "exec_command", "arguments": {"cmd": "echo seat-was-here"}}
                ],
            },
            {
                "tool_calls": [
                    {
                        "name": "apply_patch",
                        "kind": "custom",
                        "arguments": "*** Begin Patch\n*** Add File: hello.txt\n+hello from the seat\n*** End Patch\n",
                    }
                ]
            },
            {"text": "Created hello.txt."},
        ],
    ).start()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "CODEX_HOME": str(ch),
        "SEAT_API_KEY": "seat-dummy-key",
    }
    assert CODEX is not None
    p = subprocess.run(
        [CODEX, "exec", "--skip-git-repo-check", "-s", "workspace-write", "make hello.txt"],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert p.returncode == 0, p.stderr
    assert "Created hello.txt." in p.stdout
    assert (work / "hello.txt").read_text() == "hello from the seat\n"
    t = [live.store.get(i) for i in (1, 2, 3)]
    assert live.store.get(4) is None
    assert any(
        x["kind"] == "custom" and x["name"] == "apply_patch" for x in t[0]["request"]["tools"]
    )
    m2 = t[1]["request"]["messages"]
    assert m2[-1]["role"] == "tool" and "seat-was-here" in m2[-1]["text"]
    m3 = t[2]["request"]["messages"]
    assert (
        m3[-1]["kind"] == "custom_tool_call_output" and m3[-2]["tool_calls"][0]["kind"] == "custom"
    )
    assert t[2]["new_from"] == len(m2) and len({x["request"]["conv"] for x in t}) == 1


# ---------------------------------------------------------------- thread coalescing (synthetic requests)


def _msg(role, text):
    t = "output_text" if role == "assistant" else "input_text"
    return {"type": "message", "role": role, "content": [{"type": t, "text": text}]}


def _req(
    items, thread="T1", agent="/root", source="user", system="rules", key=None, extra_headers=None
):
    meta = json.dumps(
        {"agent_name": agent, "request_kind": "turn", "thread_source": source, "thread_id": thread}
    )
    body = {
        "model": "m",
        "stream": True,
        "prompt_cache_key": thread if key is None else key,
        "client_metadata": {"thread_id": thread} if key is None else {},
        "input": [
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": system}],
            },
            *items,
        ],
        "tools": [],
    }
    return wr.parse_request(
        json.dumps(body), {"x-codex-turn-metadata": meta, **(extra_headers or {})}
    )


def test_thread_stable_across_user_turns_and_diff_spans_them():
    st = store.Store()
    h1 = [_msg("user", "one")]
    h2 = [*h1, _msg("assistant", "a1"), _msg("user", "two")]
    h3 = [*h2, _msg("assistant", "a2"), _msg("user", "three")]
    ids = [st.add_turn(_req(h, thread="T1")) for h in (h1, h2, h3)]
    assert {s["conv"] for s in st.summaries()} == {"T1"}
    assert st.turn(ids[2])["new_from"] == len(h2) and st.turn(ids[2])["prev_id"] == ids[1]


def test_changing_thread_ids_still_one_thread_when_each_request_extends_the_last():
    st = store.Store()
    h1 = [_msg("user", "one")]
    h2 = [*h1, _msg("assistant", "a1"), _msg("user", "two")]
    h3 = [*h2, _msg("assistant", "a2"), _msg("user", "three")]
    ids = [st.add_turn(_req(h, thread=f"turn-{i}")) for i, h in enumerate((h1, h2, h3))]
    assert {s["conv"] for s in st.summaries()} == {"turn-0"}
    assert st.turn(ids[1])["new_from"] == len(h1) and st.turn(ids[2])["new_from"] == len(h2)
    assert not st.turn(ids[2])["prefix_changed"]
    # the new id stays mapped to the thread for later requests that no longer extend (compaction)
    t4 = st.add_turn(_req([_msg("user", "summary")], thread="turn-2"))
    assert st.turn(t4)["thread"] == "turn-0" and st.turn(t4)["prefix_changed"]


def test_side_requests_and_subagents_and_other_conversations_stay_separate():
    st = store.Store()
    h1 = [_msg("user", "one")]
    st.add_turn(_req(h1, thread="T1"))
    # title generation: own thread, own lane and system text, even if it quotes the user message
    st.add_turn(
        _req(
            h1 + [_msg("user", "make a title")],
            thread="TT",
            source="thread_title",
            system="title rules",
        )
    )
    # subagent that forked the parent's history: same system and prefix, different agent
    st.add_turn(_req(h1 + [_msg("user", "go research")], thread="SUB", agent="/root/worker"))
    # an unrelated conversation that happens to start with the same words
    st.add_turn(_req(h1, thread="T2"))
    # same-lane side request with the same system text but a different history
    st.add_turn(_req([_msg("user", "other")], thread="T3"))
    assert [s["conv"] for s in st.summaries()] == ["T1", "TT", "SUB", "T2", "T3"]
    assert all(s["prev_id"] is None for s in map(st.turn, range(1, 6)))


def test_keyless_responses_requests_are_threaded_by_prefix_and_retry():
    st = store.Store()
    h1 = [_msg("user", "one")]
    h2 = [*h1, _msg("assistant", "a"), _msg("user", "two")]
    a = st.add_turn(_req(h1, thread="", key=""))
    b = st.add_turn(_req(h2, thread="", key=""))
    c = st.add_turn(_req([_msg("user", "different")], thread="", key=""))
    assert st.turn(a)["thread"] == st.turn(b)["thread"] != st.turn(c)["thread"]
    # a retry of an abandoned request is the same thread; an identical live request is not merged
    st.abandon(c)
    d = st.add_turn(_req([_msg("user", "different")], thread="", key=""))
    assert st.turn(d)["thread"] == st.turn(c)["thread"]
    e = st.add_turn(_req([_msg("user", "different")], thread="", key=""))
    assert st.turn(e)["thread"] != st.turn(d)["thread"]


def test_key_falls_back_to_session_id_last():
    r = wr.parse_request(json.dumps({"input": "x", "client_metadata": {"session_id": "S9"}}), {})
    assert r["conv"] == "S9"
    r = wr.parse_request(
        json.dumps(
            {"input": "x", "prompt_cache_key": "P", "client_metadata": {"session_id": "S9"}}
        ),
        {},
    )
    assert r["conv"] == "P"
