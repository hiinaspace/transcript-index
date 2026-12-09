"""Side requests (a harness's own housekeeping calls): classification, attaching to the parent
conversation, and the hold / auto / model policies. Synthetic requests only, no real Codex."""

import http.client
import json
import threading

import pytest
from test_seat_upstream import Stub, text_stream, wait_for  # noqa: F401  (stub upstream)

from tix.seat import server, side, store, upstream
from tix.seat import wire_responses as wr

INSTALL = "inst-1"


def msg(role, text):
    t = "output_text" if role == "assistant" else "input_text"
    return {"type": "message", "role": role, "content": [{"type": t, "text": text}]}


def req(
    items,
    thread="T1",
    agent="/root",
    source="user",
    trigger="user",
    install=INSTALL,
    system="rules",
    tools=True,
    subagent=None,
    parent=None,
    extra=None,
    fmt=None,
    memgen=False,
    lite=True,
    tm_extra=None,
):
    """A Responses request shaped like Codex's. `lite` is the responses-lite header Codex sends always."""
    tm = {
        "agent_name": agent,
        "request_kind": "turn",
        "thread_source": source,
        "thread_id": thread,
        "installation_id": install,
        **(tm_extra or {}),
    }
    if trigger is not None:
        tm["turn_trigger"] = trigger
    h = {"x-codex-turn-metadata": json.dumps(tm), **(extra or {})}
    if lite:
        h["x-openai-internal-codex-responses-lite"] = "true"
    if subagent:
        h["x-openai-subagent"] = subagent
    if parent:
        h["x-codex-parent-thread-id"] = parent
    if memgen:
        h["x-openai-memgen-request"] = "true"
    body = {
        "model": "m",
        "stream": True,
        "prompt_cache_key": thread,
        "client_metadata": {"thread_id": thread},
        "input": [
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": system}],
            },
            *items,
        ],
        "tools": [{"type": "function", "name": "exec_command", "parameters": {}}] if tools else [],
    }
    if fmt:
        body["text"] = {"verbosity": "low", "format": fmt}
    return wr.parse_request(json.dumps(body), h)


TITLE_FMT = {
    "type": "json_schema",
    "strict": True,
    "name": "codex_output_schema",
    "schema": {
        "type": "object",
        "properties": {"title": {"type": "string", "minLength": 1, "maxLength": 36}},
        "required": ["title"],
        "additionalProperties": False,
    },
}


# ---------------------------------------------------------------- classification


def test_a_user_turn_is_main_even_with_the_responses_lite_header():
    o = req([msg("user", "hi")])["origin"]
    assert o["role"] == "main" and o["kind"] == "" and o["install"] == INSTALL and o["user_turn"]


@pytest.mark.parametrize(
    "kw,kind,why",
    [
        (
            {
                "subagent": "memory_consolidation",
                "source": "memory_consolidation",
                "trigger": "memory_consolidation",
            },
            "memory_consolidation",
            "x-openai-subagent",
        ),
        ({"subagent": "review"}, "review", "x-openai-subagent"),
        ({"subagent": "subagent:other"}, "other", "x-openai-subagent"),
        ({"source": "thread_title", "trigger": None}, "thread_title", "thread_source"),
        ({"source": "some_future_kind", "trigger": None}, "some_future_kind", "thread_source"),
        ({"trigger": "background_job", "tools": False}, "background_job", "turn_trigger"),
        ({"memgen": True}, "memgen", "x-openai-memgen-request"),
        ({"tm_extra": {"subagent_kind": "guardian"}}, "guardian", "x-openai-subagent"),
    ],
)
def test_side_signals_and_the_kind_string_is_shown_as_sent(kw, kind, why):
    o = req([msg("user", "x")], **kw)["origin"]
    assert (o["role"], o["kind"], o["why"]) == ("side", kind, why)


def test_codex_exec_turn_with_tools_is_main():
    # `codex exec` marks the user's own turn with turn_trigger "exec"
    o = req([msg("user", "x")], trigger="exec")["origin"]
    assert o["role"] == "main" and o["has_tools"]


def test_real_subagent_is_not_a_side_request_and_keeps_its_parent():
    o = req(
        [msg("user", "x")], subagent="thread_spawn", agent="/root/worker", parent="T1", trigger=None
    )["origin"]
    assert (o["role"], o["kind"], o["parent_ref"]) == ("subagent", "thread_spawn", "T1")
    # without the header, a thread below /root is still one
    assert req([msg("user", "x")], agent="/root/worker")["origin"]["role"] == "subagent"
    assert req([msg("user", "x")], source="subagent")["origin"]["role"] == "subagent"


def test_tools_inside_additional_tools_items_count():
    r = wr.parse_request(
        json.dumps({"input": [{"type": "additional_tools", "tools": []}, msg("user", "x")]}), {}
    )
    assert (
        r["origin"]["has_tools"] and not req([msg("user", "x")], tools=False)["origin"]["has_tools"]
    )


# ---------------------------------------------------------------- attaching to the parent


def test_side_requests_attach_to_the_main_thread_of_the_same_installation():
    st = store.Store()
    a = st.add_turn(req([msg("user", "one")], thread="T1"))
    other = st.add_turn(req([msg("user", "elsewhere")], thread="X1", install="inst-2"))
    title = st.add_turn(
        req(
            [msg("user", "one"), msg("user", "title")],
            thread="TT",
            source="thread_title",
            trigger=None,
            system="title rules",
        )
    )
    mem = st.add_turn(
        req(
            [msg("user", "consolidate")],
            thread="MM",
            subagent="memory_consolidation",
            source="memory_consolidation",
            trigger="memory_consolidation",
            tools=False,
            system="m",
        )
    )
    s = {x["id"]: x for x in st.summaries()}
    assert s[title]["role"] == s[mem]["role"] == "side" and s[a]["role"] == "main"
    assert s[title]["parent"] == "T1" and s[mem]["parent"] == "T1"  # inst-1's thread, not inst-2's
    assert (
        s[title]["side"]["kind"] == "thread_title"
        and s[mem]["side"]["kind"] == "memory_consolidation"
    )
    # later user turns stay in the one thread; the sides do not start or join conversations
    b = st.add_turn(
        req([msg("user", "one"), msg("assistant", "a"), msg("user", "two")], thread="T1")
    )
    assert (
        st.turn(b)["thread"] == "T1" and st.turn(b)["prev_id"] == a and st.turn(b)["role"] == "main"
    )
    assert s[other]["parent"] is None and s[other]["role"] == "main"


def test_explicit_parent_reference_wins_over_recency():
    st = store.Store()
    st.add_turn(req([msg("user", "one")], thread="T1"))
    st.add_turn(req([msg("user", "two")], thread="T2"))  # the most recent main thread
    r = st.add_turn(
        req([msg("user", "x")], thread="R1", subagent="review", parent="T1", trigger=None)
    )
    assert st.turn(r)["parent"] == "T1" and st.turn(r)["role"] == "side"
    # a ref to another side request resolves to that side request's parent
    r2 = st.add_turn(
        req([msg("user", "y")], thread="R2", subagent="review", parent="R1", trigger=None)
    )
    assert st.turn(r2)["parent"] == "T1"


def test_subagent_is_its_own_thread_tagged_with_its_parent():
    st = store.Store()
    st.add_turn(req([msg("user", "one")], thread="T1"))
    s = st.add_turn(
        req(
            [msg("user", "research")],
            thread="SUB",
            subagent="thread_spawn",
            agent="/root/w",
            parent="T1",
            trigger=None,
        )
    )
    t = st.turn(s)
    assert (t["role"], t["side"], t["parent"], t["thread"]) == ("subagent", None, "T1", "SUB")


def test_side_request_that_arrives_first_is_adopted_by_the_next_main_thread():
    st = store.Store()
    t = st.add_turn(req([msg("user", "x")], thread="TT", source="thread_title", trigger=None))
    assert st.turn(t)["role"] == "side" and st.turn(t)["parent"] is None
    st.add_turn(req([msg("user", "one")], thread="T1"))
    assert st.turn(t)["parent"] == "T1"
    # but another installation's thread does not adopt it
    st3 = store.Store()
    t3 = st3.add_turn(
        req([msg("user", "x")], thread="TT", source="thread_title", trigger=None, install="inst-1")
    )
    st3.add_turn(req([msg("user", "one")], thread="T1", install="inst-2"))
    assert st3.turn(t3)["parent"] is None


# ---------------------------------------------------------------- unknown kinds


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_unknown_kind_fallback_needs_no_tools_a_new_thread_and_an_active_main_thread():
    clock = Clock()
    st = store.Store(clock)
    st.add_turn(req([msg("user", "one")], thread="T1"))
    # no signal at all, no tools, a thread id not seen, another thread active: a side request of unknown kind
    u = st.add_turn(
        req([msg("user", "do a thing")], thread="U1", trigger=None, tools=False, system="other")
    )
    t = st.turn(u)
    assert t["role"] == "side" and t["side"]["kind"] == "unknown" and t["parent"] == "T1"
    # with tools it is a conversation
    assert (
        st.turn(st.add_turn(req([msg("user", "a")], thread="C2", trigger=None, system="s2")))[
            "role"
        ]
        == "main"
    )
    # an explicit user turn is never guessed away
    assert (
        st.turn(st.add_turn(req([msg("user", "b")], thread="C3", tools=False, system="s3")))["role"]
        == "main"
    )
    # a thread seen before is not a new one
    assert (
        st.turn(
            st.add_turn(
                req(
                    [msg("user", "do a thing"), msg("assistant", "k"), msg("user", "more")],
                    thread="U1",
                    trigger=None,
                    tools=False,
                    system="other",
                )
            )
        )["role"]
        == "side"
    )


def test_unknown_kind_fallback_waits_for_activity_to_be_over():
    clock = Clock()
    st = store.Store(clock)
    a = st.add_turn(req([msg("user", "one")], thread="T1"))
    st.answer(a, {"text": "k"})
    clock.t += store.ACTIVE_S + 1  # nothing active any more: a new conversation
    u = st.add_turn(
        req([msg("user", "fresh")], thread="U1", trigger=None, tools=False, system="other")
    )
    assert st.turn(u)["role"] == "main"
    # a waiting request keeps its thread active however old
    clock.t += 500
    w = st.add_turn(req([msg("user", "three")], thread="T3", system="s3"))
    clock.t += 500
    v = st.add_turn(req([msg("user", "q")], thread="U2", trigger=None, tools=False, system="s4"))
    assert st.turn(w)["state"] == "waiting" and st.turn(v)["role"] == "side"


# ---------------------------------------------------------------- canned replies


def test_canned_title_fits_the_schema():
    r = side.canned(req([msg("user", "x")], source="thread_title", trigger=None, fmt=TITLE_FMT))
    d = json.loads(r["text"])
    assert set(d) == {"title"} and 1 <= len(d["title"]) <= 36 and r["tool_calls"] == []


def test_canned_for_schemas_in_general_and_for_plain_requests():
    sch = {
        "type": "json_schema",
        "schema": {
            "type": "object",
            "required": ["n", "ok", "tags", "who", "s"],
            "properties": {
                "n": {"type": "integer", "minimum": 3},
                "ok": {"type": "boolean"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "who": {"enum": ["a", "b"]},
                "s": {"type": "string", "minLength": 15},
            },
        },
    }
    d = json.loads(side.canned(req([msg("user", "x")], fmt=sch))["text"])
    assert (
        d["n"] == 3
        and d["ok"] is False
        and d["tags"] == []
        and d["who"] == "a"
        and len(d["s"]) == 15
    )
    r = side.canned(req([msg("user", "x")], subagent="memory_consolidation"))
    assert r["text"] and not r["tool_calls"] and not r["error"]


# ---------------------------------------------------------------- policies on a live server


def hdr(**kw):
    r = req([msg("user", "x")], **kw)
    return {k: v for k, v in r["headers"].items() if k.startswith("x-")} | {
        "Content-Type": "application/json"
    }


def body(items, thread, fmt=None, system="rules", tools=True):
    b = {
        "model": "m",
        "stream": True,
        "prompt_cache_key": thread,
        "client_metadata": {"thread_id": thread},
        "input": [
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": system}],
            },
            *items,
        ],
        "tools": [{"type": "function", "name": "exec_command", "parameters": {}}] if tools else [],
    }
    if fmt:
        b["text"] = {"format": fmt}
    return b


class Client(threading.Thread):
    def __init__(self, seat, headers, b):
        super().__init__(daemon=True)
        self.seat, self.headers, self.b = seat, headers, json.dumps(b)
        self.status, self.data = None, b""
        self.start()

    def run(self):
        c = http.client.HTTPConnection("127.0.0.1", self.seat.port, timeout=20)
        c.request("POST", "/v1/responses", body=self.b, headers=self.headers)
        r = c.getresponse()
        self.status, self.data = r.status, r.read()

    def result(self):
        self.join(15)
        assert not self.is_alive()
        return self


def serve(seat):
    srv = server.start(seat, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return srv


@pytest.fixture
def plain():
    seat = server.Seat()
    srv = serve(seat)
    yield seat
    seat.stop.set()
    srv.shutdown()
    srv.server_close()


def title_call(seat, thread="TT"):
    return Client(
        seat,
        hdr(thread=thread, source="thread_title", trigger=None),
        body([msg("user", "make a title")], thread, fmt=TITLE_FMT, system="title"),
    )


def test_default_policy_without_upstream_is_auto_and_records_what_was_sent_and_returned(plain):
    assert plain.side_policy() == "auto"
    Client(plain, hdr(), body([msg("user", "hello")], "T1"))
    wait_for(lambda: plain.store.get(1), "main turn")
    c = title_call(plain).result()
    assert c.status == 200 and b'\\"title\\"' in c.data or b'"title"' in c.data
    t = plain.store.get(2)
    assert (
        t["state"] == "answered"
        and t["source"] == "auto"
        and t["role"] == "side"
        and t["parent"] == "T1"
    )
    assert json.loads(t["reply"]["text"])["title"]
    assert plain.store.get(1)["state"] == "waiting"  # the real turn is still the human's
    assert plain.store.waiting_ids() == [1]  # nothing else waits for input


def test_hold_policy_waits_like_any_turn_and_switching_to_auto_releases_it(plain):
    plain.set_side("hold")
    c = title_call(plain)
    wait_for(lambda: plain.store.get(1), "side turn")
    assert plain.store.get(1)["state"] == "waiting" and plain.store.get(1)["role"] == "side"
    # answer by hand works, as ever
    other = title_call(plain, "TT2")
    wait_for(lambda: plain.store.get(2), "second side turn")
    plain.set_side("auto")
    c.result()
    other.result()
    assert plain.store.get(1)["source"] == "auto" and plain.store.get(2)["source"] == "auto"


def test_the_page_sets_the_policy_and_info_reports_it(plain):
    cn = http.client.HTTPConnection("127.0.0.1", plain.port, timeout=5)
    cn.request(
        "POST",
        "/api/side",
        body=json.dumps({"policy": "hold"}),
        headers={"Content-Type": "application/json"},
    )
    r = cn.getresponse()
    r.read()
    assert r.status == 200 and plain.side_policy() == "hold"
    cn.request("GET", "/api/info")
    info = json.loads(cn.getresponse().read())
    assert info["side"] == "hold" and info["sides"] == ["auto", "hold"]
    for bad in ("model", "nonsense"):  # model needs an upstream
        cn.request(
            "POST",
            "/api/side",
            body=json.dumps({"policy": bad}),
            headers={"Content-Type": "application/json"},
        )
        r = cn.getresponse()
        r.read()
        assert r.status == 400
    cn.request(
        "POST",
        "/api/side",
        body=json.dumps({"policy": "auto"}),
        headers={"Content-Type": "application/json", "Origin": "http://evil.example"},
    )
    r = cn.getresponse()
    r.read()
    assert r.status == 403 and plain.side_policy() == "hold"


def test_policy_model_needs_an_upstream_and_defaults_with_one():
    with pytest.raises(server.BadReply):
        server.Seat(side_policy="model")
    stub = Stub()
    try:
        cfg = upstream.Config(stub.url, "", "", timeout=5)
        assert server.Seat(upstream_cfg=cfg).side_policy() == "model"
        assert server.Seat(upstream_cfg=cfg, side_policy="hold").side_policy() == "hold"
    finally:
        stub.close()


def test_policy_model_forwards_side_requests_without_stopping_in_any_break_mode():
    stub = Stub()
    stub.scenarios = [text_stream('{"title":"From upstream"}')]
    cfg = upstream.Config(stub.url, "", "", timeout=5)
    seat = server.Seat(upstream_cfg=cfg, mode="all")  # break on everything
    srv = serve(seat)
    try:
        c = title_call(seat).result()
        assert c.status == 200 and b"From upstream" in c.data
        t = seat.store.turn(1)
        assert t["state"] == "answered" and t["source"] == "model" and t["role"] == "side"
        assert len(stub.seen) == 1
        # a user turn still stops at the request hold under the same mode
        Client(seat, hdr(), body([msg("user", "hello")], "T1"))
        wait_for(
            lambda: (seat.store.get(2) or {}).get("phase") == "request_hold", "main request hold"
        )
        assert len(stub.seen) == 1
    finally:
        seat.stop.set()
        srv.shutdown()
        srv.server_close()
        stub.close()


def test_policy_auto_with_an_upstream_never_contacts_it():
    stub = Stub()
    cfg = upstream.Config(stub.url, "", "", timeout=5)
    seat = server.Seat(upstream_cfg=cfg, side_policy="auto")
    srv = serve(seat)
    try:
        c = title_call(seat).result()
        assert c.status == 200 and seat.store.turn(1)["source"] == "auto" and stub.seen == []
    finally:
        seat.stop.set()
        srv.shutdown()
        srv.server_close()
        stub.close()


def test_script_answerer_leaves_side_requests_to_the_policy(plain):
    server.ScriptAnswerer(plain, [{"text": "first"}, {"text": "second"}]).start()
    Client(plain, hdr(), body([msg("user", "hello")], "T1")).result()
    t = title_call(plain).result()
    assert plain.store.get(1)["reply"]["text"] == "first"
    assert plain.store.get(2)["source"] == "auto" and t.status == 200
    Client(
        plain, hdr(), body([msg("user", "hello"), msg("assistant", "k"), msg("user", "more")], "T1")
    ).result()
    assert (
        plain.store.get(3)["reply"]["text"] == "second"
    )  # the script was not spent on the side call


def test_chat_wire_requests_are_never_side_requests(plain):
    from tix.seat import wire_openai

    r = wire_openai.parse_request(json.dumps({"messages": [{"role": "user", "content": "hi"}]}), {})
    st = store.Store()
    t = st.add_turn(r)
    assert st.turn(t)["role"] == "main" and st.turn(t)["side"] is None
