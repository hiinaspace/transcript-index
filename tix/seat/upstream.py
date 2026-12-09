"""Pass-through upstream for `tix seat`: an OpenAI-compatible chat-completions server (llama.cpp,
vLLM, ollama `/v1`) that answers instead of the human.

Pure parts, tested without a socket:
  build_request(req, model)  normalized request (store.py) -> (chat body, notes, toolmap)
  map_reply(reply, toolmap)  the model's reply -> the harness-facing reply (names and freeform
                             calls mapped back)
  Acc                        accumulates chat-completions stream chunks
  should_hold_reply(...)     the break-mode decision
Network part: `start_stream` runs one request on a worker thread and yields snapshots on a queue.

Wire mapping (harness side may be chat-completions or Responses; upstream is chat-completions):
  chat-completions harness   the original body is forwarded verbatim except `model` and the stream
                             flags, so nothing is translated or lost.
  Responses harness          instructions and leading developer/system items become one system
                             message; user/assistant/tool items map one to one; a function call
                             becomes a tool call and its output a `tool` message; a namespaced
                             function is sent as `<namespace>__<name>`; a freeform (custom) tool is
                             sent as a function with one string argument `input` (its grammar is
                             appended to the description) and a call to it maps back to a freeform
                             call. Dropped, and listed in `notes`: built-in tool types (web_search,
                             ...), namespace containers (their tools are flattened), reasoning items
                             (encrypted or summary text; chat-completions has no place for them),
                             other item types, image parts (kept only as placeholder text), and
                             request fields with no chat equivalent (store, include,
                             prompt_cache_key, client_metadata, text, ...).
"""

from __future__ import annotations

import fnmatch
import http.client
import json
import os
import queue
import re
import socket
import threading
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import wire_openai

MODES = ("all", "reply", "tool", "free")
MODE_HELP = {
    "all": "break on every request and every reply",
    "reply": "break on replies only",
    "tool": "break only on replies with a tool call",
    "free": "no stops, only record",
}
PASS_PARAMS = (
    "temperature",
    "top_p",
    "top_k",
    "min_p",
    "presence_penalty",
    "frequency_penalty",
    "repeat_penalty",
    "seed",
    "stop",
    "max_tokens",
    "max_completion_tokens",
    "parallel_tool_calls",
)
NAME_BAD = re.compile(r"[^A-Za-z0-9_-]")
PLACEHOLDER = re.compile(r"\[(input_image|image_url|input_file|image|file)\]")
MAX_RESPONSE = 64 * 1024 * 1024


@dataclass
class Config:
    url: str
    model: str = ""
    key_env: str = ""
    timeout: float = 600.0  # seconds without a byte from the upstream before giving up
    _discovered: str = field(default="", repr=False)

    def __post_init__(self):
        u = urlsplit(self.url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError(f"upstream URL must be http(s)://host[:port]/v1, got {self.url!r}")
        if self.key_env and not os.environ.get(self.key_env):
            raise ValueError(f"environment variable {self.key_env} is not set")

    def key(self) -> str:
        return os.environ.get(self.key_env, "") if self.key_env else ""

    def display(self) -> str:
        u = urlsplit(self.url)
        assert u.hostname is not None  # checked in __post_init__
        host = u.hostname + (f":{u.port}" if u.port else "")
        return f"{u.scheme}://{host}{u.path.rstrip('/')}"

    def info(self) -> dict:
        return {
            "url": self.display(),
            "model": self.model,
            "key_env": self.key_env,
            "has_key": bool(self.key()),
        }

    def connect(self):
        u = urlsplit(self.url)
        assert u.hostname is not None  # checked in __post_init__
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        return cls(u.hostname, u.port, timeout=self.timeout)

    def path(self, tail: str) -> str:
        u = urlsplit(self.url)
        return u.path.rstrip("/") + tail + (f"?{u.query}" if u.query else "")

    def resolve_model(self) -> str:
        """The configured model, else the first one the upstream lists, else a placeholder."""
        if self.model:
            return self.model
        if not self._discovered:
            try:
                c = self.connect()
                hdr = {"Authorization": f"Bearer {self.key()}"} if self.key() else {}
                c.request("GET", self.path("/models"), headers=hdr)
                r = c.getresponse()
                data = json.loads(r.read(1 << 20)) if r.status == 200 else {}
                c.close()
                self._discovered = str((data.get("data") or [{}])[0].get("id") or "")
            except OSError, ValueError, http.client.HTTPException:
                self._discovered = ""
        return self._discovered or "default"


# ---------------------------------------------------------------- request translation


def _fn_name(name: str, ns: str) -> str:
    return NAME_BAD.sub("_", f"{ns}__{name}" if ns else name)[:64] or "tool"


class _Names:
    """Stable, unique upstream function names for (namespace, name, kind)."""

    def __init__(self):
        self.by_key: dict[tuple, str] = {}
        self.map: dict[str, dict] = {}

    def get(self, name: str, ns: str, kind: str) -> str:
        k = (ns, name, kind)
        if k not in self.by_key:
            base = cand = _fn_name(name, ns)
            i = 2
            while cand in self.map:
                cand = f"{base[:60]}_{i}"
                i += 1
            self.by_key[k] = cand
            self.map[cand] = {"name": name, "namespace": ns, "kind": kind}
        return self.by_key[k]


def _custom_description(t: dict) -> str:
    d = (t.get("description") or "").rstrip()
    d += (
        "\n\nFreeform tool: pass the complete raw input as the single string argument `input`, "
        "exactly as the tool expects it, with no JSON escaping of your own."
    )
    f = t.get("format") or {}
    if isinstance(f, dict) and f.get("definition"):
        d += f"\n\nInput grammar ({f.get('syntax') or f.get('type') or 'text'}):\n{f['definition']}"
    return d


def build_request(req: dict, model: str) -> tuple[dict, list[str], dict]:
    """Chat-completions body for a normalized request, human-readable notes on everything that
    was changed or dropped, and the upstream-name -> {name, namespace, kind} map."""
    notes: list[str] = []
    if req.get("wire") == "openai-chat":
        try:
            body = json.loads(req["raw"])
        except ValueError:
            body = {"messages": [], "tools": []}
        if body.get("model") != model:
            notes.append(f"model {body.get('model')!r} replaced by {model!r}")
        body["model"] = model
        if body.get("stream") is not True:
            notes.append("stream forced on")
        body["stream"] = True
        so = body.get("stream_options")
        body["stream_options"] = {**(so if isinstance(so, dict) else {}), "include_usage": True}
        return body, notes, {}

    names = _Names()
    msgs: list[dict] = []
    if req.get("system"):
        msgs.append({"role": "system", "content": req["system"]})
        if len(req.get("system_parts") or []) > 1:
            notes.append(
                f"{len(req['system_parts'])} system/developer parts joined into one system message"
            )
    dropped_reasoning = 0
    dropped_items: list[str] = []
    midsys = 0
    placeholders = 0
    for m in req["messages"]:
        role, text = m.get("role"), m.get("text") or ""
        placeholders += len(PLACEHOLDER.findall(text))
        if role == "reasoning":
            dropped_reasoning += 1
        elif role == "item":
            dropped_items.append(str(m.get("kind") or "item"))
        elif role == "tool":
            msgs.append(
                {"role": "tool", "tool_call_id": m.get("tool_call_id", ""), "content": text}
            )
        elif role == "assistant":
            out: dict = {"role": "assistant", "content": text or None}
            calls = []
            for c in m.get("tool_calls") or []:
                kind = c.get("kind") or "function"
                args = c.get("arguments", "")
                if kind == "custom":
                    args = json.dumps(
                        {"input": args if isinstance(args, str) else json.dumps(args)}
                    )
                elif not isinstance(args, str):
                    args = json.dumps(args)
                calls.append(
                    {
                        "id": c.get("id") or f"call_{len(calls) + 1}",
                        "type": "function",
                        "function": {
                            "name": names.get(c.get("name", ""), c.get("namespace", ""), kind),
                            "arguments": args,
                        },
                    }
                )
            if calls:
                out["tool_calls"] = calls
            msgs.append(out)
        elif role in ("developer", "system"):
            midsys += 1
            msgs.append({"role": "user", "content": f"[{role} message]\n{text}"})
        else:
            msgs.append({"role": "user", "content": text})
    if dropped_reasoning:
        notes.append(
            f"{dropped_reasoning} reasoning item(s) dropped (no chat-completions equivalent; "
            "encrypted content cannot be replayed)"
        )
    if dropped_items:
        notes.append("dropped item type(s): " + ", ".join(sorted(set(dropped_items))))
    if midsys:
        notes.append(
            f"{midsys} developer/system message(s) after the first turn sent as user messages"
        )
    if placeholders:
        notes.append(f"{placeholders} image/file part(s) sent as placeholder text only")

    tools = []
    for t in req.get("tools") or []:
        kind = t.get("kind")
        label = t.get("label") or t.get("name")
        if kind == "function":
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": names.get(t["name"], t.get("namespace", ""), "function"),
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters") or {"type": "object", "properties": {}},
                    },
                }
            )
        elif kind == "custom":
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": names.get(t["name"], t.get("namespace", ""), "custom"),
                        "description": _custom_description(t),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "input": {
                                    "type": "string",
                                    "description": "the complete freeform input",
                                }
                            },
                            "required": ["input"],
                        },
                    },
                }
            )
            notes.append(
                f"freeform tool {label} sent as a function with one string argument `input`"
            )
        elif kind == "namespace":
            n = sum(1 for x in req["tools"] if x.get("namespace") == t.get("name"))
            notes.append(
                f"namespace {t.get('name')} flattened: its {n} tool(s) are sent as {t.get('name')}__<name>"
            )
        else:
            notes.append(f"built-in tool dropped: {label} ({kind})")
    params = req.get("params") or {}
    body: dict = {
        "model": model,
        "messages": msgs,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if tools:
        body["tools"] = tools
    sent = {"stream"}
    for k in PASS_PARAMS:
        if k in params:
            body[k] = params[k]
            sent.add(k)
    if "max_output_tokens" in params:
        body["max_tokens"] = params["max_output_tokens"]
        sent.add("max_output_tokens")
        notes.append("max_output_tokens sent as max_tokens")
    tc = params.get("tool_choice")
    if isinstance(tc, str) and tc in ("auto", "none", "required"):
        if tools or tc == "none":
            body["tool_choice"] = tc
        sent.add("tool_choice")
    eff = (
        (params.get("reasoning") or {}).get("effort")
        if isinstance(params.get("reasoning"), dict)
        else None
    )
    if eff:
        body["reasoning_effort"] = eff
        sent.add("reasoning")
        notes.append("reasoning.effort sent as reasoning_effort")
    lost = sorted(k for k in params if k not in sent)
    if lost:
        notes.append("request fields not sent (no chat-completions equivalent): " + ", ".join(lost))
    return body, notes, names.map


def view_of(body: dict) -> dict:
    """The page's structured view of an upstream body (same shape as a normalized request)."""
    try:
        return wire_openai.parse_request(json.dumps(body), {})
    except wire_openai.BadRequest:
        return wire_openai.parse_request('{"messages": []}', {})


# ---------------------------------------------------------------- reply translation


def map_reply(reply: dict, toolmap: dict) -> tuple[dict, list[str]]:
    """The harness-facing reply for an upstream reply, with names, namespaces and freeform calls
    mapped back. Returns (reply, notes)."""
    notes = []
    calls = []
    for c in reply.get("tool_calls", []):
        info = toolmap.get(c.get("name", ""))
        out = dict(c)
        if info:
            out["name"] = info["name"]
            if info["namespace"]:
                out["namespace"] = info["namespace"]
            if info["kind"] == "custom":
                out["kind"] = "custom"
                a = c.get("arguments", "")
                try:
                    v = json.loads(a) if isinstance(a, str) else a
                except ValueError:
                    v = None
                if isinstance(v, dict) and isinstance(v.get("input"), str):
                    out["arguments"] = v["input"]
                else:
                    out["arguments"] = a if isinstance(a, str) else json.dumps(a)
                    notes.append(
                        f"freeform call {info['name']} had no string `input`; raw arguments passed on"
                    )
            else:
                out["kind"] = "function"
        calls.append(out)
    return {**reply, "tool_calls": calls}, notes


def tool_matches(pattern: str, call: dict) -> bool:
    """Glob over the tool name (also tried as namespace.name); bare text matches as a substring."""
    if not pattern.strip():
        return True
    name = call.get("name", "")
    full = f"{call['namespace']}.{name}" if call.get("namespace") else name
    for pat in (p.strip() for p in pattern.split(",") if p.strip()):
        if not any(c in pat for c in "*?["):
            pat = f"*{pat}*"
        if fnmatch.fnmatchcase(name.lower(), pat.lower()) or fnmatch.fnmatchcase(
            full.lower(), pat.lower()
        ):
            return True
    return False


def should_hold_request(mode: str) -> bool:
    return mode == "all"


def should_hold_reply(mode: str, pattern: str, reply: dict) -> bool:
    if mode in ("all", "reply"):
        return True
    if mode == "tool":
        return any(tool_matches(pattern, c) for c in reply.get("tool_calls", []))
    return False


# ---------------------------------------------------------------- stream accumulation


class Acc:
    """Accumulates chat-completions chunks (and a whole non-streaming response) into a reply."""

    def __init__(self):
        self.text = ""
        self.reasoning = ""
        self.calls: dict[int, dict] = {}
        self.finish: str | None = None
        self.usage: dict | None = None
        self.model = ""
        self.chunks = 0

    def feed(self, obj: dict) -> None:
        self.chunks += 1
        self.model = obj.get("model") or self.model
        if isinstance(obj.get("usage"), dict):
            self.usage = obj["usage"]
        for ch in obj.get("choices") or []:
            if ch.get("index", 0) != 0:  # n > 1: keep the first choice, not a blend of all
                continue
            d = ch.get("delta") or ch.get("message") or {}
            if isinstance(d.get("content"), str):
                self.text += d["content"]
            for k in ("reasoning_content", "reasoning"):
                if isinstance(d.get(k), str):
                    self.reasoning += d[k]
            for i, c in enumerate(d.get("tool_calls") or []):
                idx = c.get("index", i)
                cur = self.calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                if c.get("id"):
                    cur["id"] = c["id"]
                fn = c.get("function") or {}
                if fn.get("name"):
                    cur["name"] += fn["name"]
                if isinstance(fn.get("arguments"), str):
                    cur["arguments"] += fn["arguments"]
            if ch.get("finish_reason"):
                self.finish = ch["finish_reason"]

    def snapshot(self, done: bool = False) -> dict:
        fr = (
            self.finish
            if self.finish in ("stop", "tool_calls", "length", "content_filter")
            else None
        )
        return {
            "text": self.text,
            "reasoning": self.reasoning,
            "tool_calls": [
                {k: v for k, v in c.items() if v != "" or k in ("name", "arguments")}
                for _, c in sorted(self.calls.items())
            ],
            "finish_reason": fr,
            "upstream_finish": self.finish,
            "usage": self.usage,
            "model": self.model,
            "chunks": self.chunks,
            "done": done,
            "delay_ms": 0,
            "error": None,
        }


def to_reply(snap: dict) -> dict:
    return {
        "text": snap["text"],
        "reasoning": snap["reasoning"],
        "tool_calls": snap["tool_calls"],
        "finish_reason": snap["finish_reason"],
        "delay_ms": 0,
        "error": None,
    }


# ---------------------------------------------------------------- network


class Stream:
    """One upstream request on a worker thread. `q` yields ("chunk", None) for each chunk received
    (read the reply so far with `snapshot()`), then exactly one ("done", snapshot) or
    ("error", {status, message, partial})."""

    def __init__(self, cfg: Config, body: dict):
        self.cfg = cfg
        self.body = body
        self.lock = threading.Lock()
        self.acc = Acc()
        self.q: queue.Queue = queue.Queue()
        self.conn = None
        self.sock = None
        self.cancelled = threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def _scrub(self, text: str) -> str:
        k = self.cfg.key()
        return text.replace(k, "[redacted key]") if k else text

    def snapshot(self) -> dict:
        with self.lock:
            return self.acc.snapshot()

    def cancel(self) -> None:
        self.cancelled.set()
        try:
            sock = self.sock or (
                self.conn.sock if self.conn else None
            )  # the response owns it after getresponse()
            if sock:
                sock.shutdown(socket.SHUT_RDWR)  # wakes a reader blocked in recv
        except OSError:
            pass
        try:
            if self.conn:
                self.conn.close()
        except OSError:
            pass

    def _run(self):
        acc = self.acc
        try:
            self._request(acc)
        except Exception as e:  # noqa: BLE001  (everything becomes an error event)
            if self.cancelled.is_set():
                self.q.put(("done", acc.snapshot(done=True)))
            else:
                msg = self._scrub(f"{type(e).__name__}: {e}")
                self.q.put(
                    ("error", {"status": 502, "message": msg[:600], "partial": acc.snapshot()})
                )

    def _request(self, acc: Acc):
        cfg = self.cfg
        self.conn = cfg.connect()
        hdr = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
        if cfg.key():
            hdr["Authorization"] = "Bearer " + cfg.key()
        self.conn.request(
            "POST", cfg.path("/chat/completions"), body=json.dumps(self.body).encode(), headers=hdr
        )
        self.sock = self.conn.sock
        r = self.conn.getresponse()
        if r.status != 200:
            raw = r.read(65536).decode("utf-8", "replace")
            try:
                j = json.loads(raw)
                e = j.get("error", j)
                raw = e.get("message", raw) if isinstance(e, dict) else str(e)
            except ValueError:
                pass
            self.q.put(
                (
                    "error",
                    {
                        "status": r.status,
                        "message": self._scrub(f"upstream HTTP {r.status}: {raw[:600]}"),
                        "partial": acc.snapshot(),
                    },
                )
            )
            return
        if "event-stream" not in (r.getheader("Content-Type") or ""):
            with self.lock:
                acc.feed(json.loads(r.read(MAX_RESPONSE)))
            self.q.put(("done", acc.snapshot(done=True)))
            return
        saw_done = False
        while True:
            line = r.readline()
            if not line or self.cancelled.is_set():
                break
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                saw_done = True
                break
            obj = json.loads(data)
            if isinstance(obj, dict) and obj.get("error"):
                e = obj["error"]
                m = e.get("message", e) if isinstance(e, dict) else e
                self.q.put(
                    (
                        "error",
                        {
                            "status": 502,
                            "message": self._scrub(f"upstream error in stream: {str(m)[:600]}"),
                            "partial": acc.snapshot(),
                        },
                    )
                )
                return
            with self.lock:
                acc.feed(obj)
            self.q.put(("chunk", None))
        if not saw_done and acc.finish is None:
            self.q.put(
                (
                    "error",
                    {
                        "status": 502,
                        "message": "upstream closed the stream before it finished",
                        "partial": acc.snapshot(),
                    },
                )
            )
            return
        self.q.put(("done", acc.snapshot(done=True)))
