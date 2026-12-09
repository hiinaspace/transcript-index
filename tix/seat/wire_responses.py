"""Wire adapter: OpenAI Responses API (`POST /v1/responses`, SSE), as spoken by Codex CLI.

Same two jobs as wire_openai, same normalized shapes (see store.py), with these differences:
  * the request is a list of typed *items*, not just chat messages. Messages, function calls,
    custom (freeform) tool calls, their outputs and reasoning items map to the normalized
    messages; any other item type is kept as a generic `role: "item"` message holding its JSON,
    never dropped.
  * leading developer/system messages (and `instructions`, if sent) become `system_parts`.
  * tools may be `function`, `custom` (freeform, e.g. apply_patch), `namespace` (a group of
    function tools, flattened here with a `namespace` field) or built-in types (web_search, ...).
    Non-callable kinds are listed with their raw JSON.
  * `conv` is a stable conversation key (thread id / prompt cache key) so concurrent threads can
    be told apart; `conv_label` names the thread kind where the client says so.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

from .wire_openai import BadRequest, redact_headers

PATH = "/v1/responses"
TEXT_PARTS = {"input_text", "output_text", "text", "summary_text", "reasoning_text"}


def _parts_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for p in content:
            if isinstance(p, dict) and p.get("type") in TEXT_PARTS:
                out.append(str(p.get("text", "")))
            elif isinstance(p, dict):
                out.append(f"[{p.get('type', 'part')}]")
            else:
                out.append(str(p))
        return "\n".join(out)
    if isinstance(content, dict):
        return json.dumps(content, indent=2)
    return str(content)


def _tool(t: dict, ns: str = "") -> dict:
    kind = t.get("type", "")
    name = t.get("name", "") or kind
    base = {
        "name": name,
        "label": f"{ns}.{name}" if ns else name,
        "kind": kind or "unknown",
        "description": t.get("description", ""),
        "parameters": t.get("parameters") or {},
        "raw": t,
    }
    if ns:
        base["namespace"] = ns
    if kind == "custom":
        base["format"] = t.get("format")
    elif kind not in ("function", ""):
        base["description"] = (
            t.get("description") or "built-in or unrecognised tool type (not callable here)"
        )
    return base


def _tools(raw_tools) -> list[dict]:
    out = []
    for t in raw_tools or []:
        if not isinstance(t, dict):
            out.append(
                {
                    "name": "?",
                    "label": "?",
                    "kind": "unknown",
                    "description": str(t),
                    "parameters": {},
                    "raw": t,
                }
            )
        elif t.get("type") == "namespace":
            out.append(
                {
                    **_tool({**t, "type": "namespace"}),
                    "description": t.get("description", ""),
                    "callable": False,
                }
            )
            for c in t.get("tools") or []:
                out.append(_tool(c, t.get("name", "")))
        else:
            out.append(_tool(t))
    return out


def _meta(body: dict, headers):
    """(client_metadata, lower-cased headers, parsed x-codex-turn-metadata) of a request."""
    cm = body.get("client_metadata")
    meta: dict = cm if isinstance(cm, dict) else {}
    lower = {k.lower(): v for k, v in dict(headers).items()}
    try:
        tm = json.loads(
            meta.get("x-codex-turn-metadata") or lower.get("x-codex-turn-metadata") or "{}"
        )
    except ValueError:
        tm = {}
    return meta, lower, tm if isinstance(tm, dict) else {}


def _conv(body: dict, headers) -> tuple[str, str, str]:
    """(thread key, label, lane). The key is Codex's thread id, which it keeps for a whole
    conversation across user turns; the lane (agent name and thread source, e.g. a title
    side request) keeps unrelated threads from being merged by the prefix fallback in the store."""
    meta, lower, tm = _meta(body, headers)
    key = (
        meta.get("thread_id")
        or lower.get("thread-id")
        or body.get("prompt_cache_key")
        or meta.get("session_id")
        or lower.get("session-id")
        or ""
    )
    bits = [tm.get("agent_name"), tm.get("request_kind"), tm.get("thread_source")]
    label = " ".join(str(b) for b in bits if b)
    return str(key), label, f"{tm.get('agent_name', '')}|{tm.get('thread_source', '')}"


def _text(v) -> str:
    return v.strip() if isinstance(v, str) else ""


def origin_of(body: dict, headers) -> dict:
    """What kind of request this is, from what Codex sends (not from a list of known names).

    role: "main" (a conversation the user is having), "side" (housekeeping the user never sees:
    a title, memory consolidation, review, ...) or "subagent" (a real agent thread spawned by the
    multi-agent tool, which does its own work and is shown as its own thread).
      kind  the string Codex used, shown as is
      why   which signal said so
    Signals: the x-openai-subagent header (or client_metadata, or `subagent_kind` in the turn
    metadata), thread_source other than "user", turn_trigger other than "user", the memgen
    header, an agent_name below /root. `x-openai-internal-codex-responses-lite` is NOT one: Codex
    sends it on every request, the user's own included."""
    meta, lower, tm = _meta(body, headers)
    sub = _text(
        lower.get("x-openai-subagent") or meta.get("x-openai-subagent") or tm.get("subagent_kind")
    )
    sub = sub.removeprefix("subagent:")
    source, trigger, agent = (
        _text(tm.get("thread_source")),
        _text(tm.get("turn_trigger")),
        _text(tm.get("agent_name")),
    )
    parent = _text(
        lower.get("x-codex-parent-thread-id")
        or meta.get("x-codex-parent-thread-id")
        or tm.get("parent_thread_id")
    )
    install = _text(
        tm.get("installation_id")
        or meta.get("x-codex-installation-id")
        or lower.get("x-codex-installation-id")
    )
    raw_items = body.get("input")
    items: list = raw_items if isinstance(raw_items, list) else []
    has_tools = bool(body.get("tools")) or any(
        isinstance(i, dict) and i.get("type") == "additional_tools" for i in items
    )
    role, kind, why = "main", "", ""
    if sub == "thread_spawn":
        role, kind, why = "subagent", sub, "x-openai-subagent"
    elif sub:
        role, kind, why = "side", sub, "x-openai-subagent"
    elif source in ("subagent", "thread_spawn"):
        role, kind, why = "subagent", source, "thread_source"
    elif source not in ("", "user"):
        role, kind, why = "side", source, "thread_source"
    elif trigger not in ("", "user") and not has_tools:
        # `codex exec` sends turn_trigger "exec" on the user's own turn, with tools; a trigger
        # alone marks housekeeping only when the request carries no tools.
        role, kind, why = "side", trigger, "turn_trigger"
    elif _text(lower.get("x-openai-memgen-request")).lower() == "true":
        role, kind, why = "side", "memgen", "x-openai-memgen-request"
    elif agent.count("/") > 1:
        role, kind, why = "subagent", agent, "agent_name"
    return {
        "role": role,
        "kind": kind,
        "why": why,
        "parent_ref": parent,
        "install": install,
        "has_tools": has_tools,
        "user_turn": trigger == "user",
    }


def parse_request(body_text: str, headers) -> dict:
    try:
        body = json.loads(body_text)
    except ValueError as e:
        raise BadRequest(f"body is not JSON: {e}") from None
    if not isinstance(body, dict) or "input" not in body:
        raise BadRequest("body has no input")
    items = body["input"]
    if isinstance(items, str):
        items = [{"type": "message", "role": "user", "content": items}]
    if not isinstance(items, list):
        raise BadRequest("input is not a list")
    parts: list[dict] = []
    if isinstance(body.get("instructions"), str) and body["instructions"]:
        parts.append({"role": "instructions", "text": body["instructions"]})
    messages: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            messages.append({"role": "item", "kind": "unknown", "text": json.dumps(it)})
            continue
        ty = it.get("type") or ("message" if "role" in it else "unknown")
        if ty == "message":
            role = str(it.get("role", ""))
            text = _parts_text(it.get("content"))
            if role in ("developer", "system") and not messages:
                parts.append({"role": role, "text": text})
                continue
            m = {"role": role, "text": text}
            if it.get("phase"):
                m["extra"] = {"phase": it["phase"]}
            messages.append(m)
        elif ty in ("function_call", "custom_tool_call"):
            call = {
                "id": it.get("call_id", ""),
                "name": it.get("name", ""),
                "arguments": it.get("arguments") if ty == "function_call" else it.get("input", ""),
                "kind": "function" if ty == "function_call" else "custom",
            }
            if it.get("namespace"):
                call["namespace"] = it["namespace"]
            if messages and messages[-1]["role"] == "assistant" and "kind" not in messages[-1]:
                messages[-1].setdefault("tool_calls", []).append(call)
            else:
                messages.append({"role": "assistant", "text": "", "tool_calls": [call]})
        elif ty in ("function_call_output", "custom_tool_call_output"):
            messages.append(
                {
                    "role": "tool",
                    "text": _parts_text(it.get("output")),
                    "kind": ty,
                    "tool_call_id": it.get("call_id", ""),
                }
            )
        elif ty == "reasoning":
            m = {
                "role": "reasoning",
                "kind": "reasoning",
                "text": _parts_text(it.get("summary")) or _parts_text(it.get("content")),
            }
            if it.get("encrypted_content"):
                m["extra"] = {"encrypted_content": f"{len(str(it['encrypted_content']))} chars"}
            messages.append(m)
        else:
            messages.append({"role": "item", "kind": ty, "text": json.dumps(it, indent=2)})
    params = {k: v for k, v in body.items() if k not in ("input", "tools", "instructions", "model")}
    conv, label, lane = _conv(body, headers)
    return {
        "wire": "openai-responses",
        "model": body.get("model", ""),
        "system": "\n\n".join(p["text"] for p in parts),
        "system_parts": parts,
        "tools": _tools(body.get("tools")),
        "messages": messages,
        "params": params,
        "headers": redact_headers(dict(headers)),
        "raw": body_text,
        "conv": conv,
        "conv_label": label,
        "lane": lane,
        "origin": origin_of(body, headers),
    }


def wants_stream(request: dict) -> bool:
    return bool(request["params"].get("stream"))


def _args_text(a) -> str:
    return a if isinstance(a, str) else json.dumps(a, separators=(",", ":"))


def _chunks(s: str, n: int):
    return [s[i : i + n] for i in range(0, len(s), n)] or [""]


def _usage(request_tokens: int, reply: dict) -> dict:
    out = (
        len(reply.get("text") or "")
        + len(reply.get("reasoning") or "")
        + sum(
            len(c.get("name", "")) + len(_args_text(c.get("arguments", "")))
            for c in reply.get("tool_calls", [])
        )
    )
    c = (out + 3) // 4
    return {
        "input_tokens": request_tokens,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": c,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": request_tokens + c,
    }


def _items(reply: dict, rid: str, id_prefix: str) -> list[dict]:
    """The completed output items of a reply, in the order the model emits them."""
    items = []
    if reply.get("reasoning"):
        items.append(
            {
                "type": "reasoning",
                "id": f"rs_{rid}",
                "summary": [{"type": "summary_text", "text": reply["reasoning"]}],
            }
        )
    if reply.get("text"):
        items.append(
            {
                "type": "message",
                "id": f"msg_{rid}",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": reply["text"], "annotations": []}],
            }
        )
    for i, c in enumerate(reply.get("tool_calls", [])):
        cid = c.get("id") or f"{id_prefix}_{i + 1}"
        if c.get("kind") == "custom":
            it = {
                "type": "custom_tool_call",
                "id": f"ctc_{rid}_{i}",
                "call_id": cid,
                "name": c.get("name", ""),
                "input": _args_text(c.get("arguments", "")),
                "status": "completed",
            }
        else:
            it = {
                "type": "function_call",
                "id": f"fc_{rid}_{i}",
                "call_id": cid,
                "name": c.get("name", ""),
                "arguments": _args_text(c.get("arguments", "")),
                "status": "completed",
            }
            if c.get("namespace"):
                it["namespace"] = c["namespace"]
        items.append(it)
    return items


def _response(rid, model, created, status, output=(), usage=None, extra=None) -> dict:
    r = {
        "id": rid,
        "object": "response",
        "created_at": created,
        "status": status,
        "model": model,
        "output": list(output),
        "parallel_tool_calls": True,
        "error": None,
        "incomplete_details": None,
    }
    if usage:
        r["usage"] = usage
    r.update(extra or {})
    return r


def keepalive(*, model: str, rid: str, created: int, n: int = 0) -> bytes:
    """A real `response.in_progress` event. SSE comments do not work for Codex: its stream idle
    timeout is reset only by events the SSE parser yields, and comments never reach it.
    The n-th keepalive is sequence number n; the first one opens the stream (`response.created`)."""
    typ = "response.created" if n == 0 else "response.in_progress"
    return (
        f"event: {typ}\ndata: ".encode()
        + json.dumps(
            {
                "type": typ,
                "sequence_number": n,
                "response": _response(rid, model, created, "in_progress"),
            },
            separators=(",", ":"),
        ).encode()
        + b"\n\n"
    )


def encode_reply(
    reply: dict,
    *,
    model: str,
    rid: str,
    created: int,
    request_tokens: int = 0,
    id_prefix: str = "call",
    seq_start: int = 0,
) -> Iterator[tuple[bytes, float]]:
    """`seq_start` is the number of keepalive events already sent (the first was response.created)."""
    delay = max(0, int(reply.get("delay_ms") or 0)) / 1000.0
    piece = 3 if delay else 10**9
    seq = [seq_start]

    def ev(typ, **kw) -> bytes:
        kw["type"] = typ
        kw["sequence_number"] = seq[0]
        seq[0] += 1
        return (
            f"event: {typ}\ndata: ".encode()
            + json.dumps(kw, separators=(",", ":")).encode()
            + b"\n\n"
        )

    if reply.get("error"):
        e = reply["error"]
        yield (
            ev(
                "response.failed",
                response=_response(
                    rid,
                    model,
                    created,
                    "failed",
                    extra={
                        "error": {
                            "code": str(e.get("status", 500)),
                            "message": str(e.get("message", "error")),
                        }
                    },
                ),
            ),
            0.0,
        )
        return
    if seq_start == 0:
        yield ev("response.created", response=_response(rid, model, created, "in_progress")), 0.0
    yield ev("response.in_progress", response=_response(rid, model, created, "in_progress")), 0.0
    items = _items(reply, rid, id_prefix)
    for oi, it in enumerate(items):
        t = it["type"]
        if t == "reasoning":
            yield ev("response.output_item.added", output_index=oi, item={**it, "summary": []}), 0.0
            yield (
                ev(
                    "response.reasoning_summary_part.added",
                    item_id=it["id"],
                    output_index=oi,
                    summary_index=0,
                    part={"type": "summary_text", "text": ""},
                ),
                0.0,
            )
            for p in _chunks(it["summary"][0]["text"], piece):
                yield (
                    ev(
                        "response.reasoning_summary_text.delta",
                        item_id=it["id"],
                        output_index=oi,
                        summary_index=0,
                        delta=p,
                    ),
                    delay,
                )
            yield (
                ev(
                    "response.reasoning_summary_text.done",
                    item_id=it["id"],
                    output_index=oi,
                    summary_index=0,
                    text=it["summary"][0]["text"],
                ),
                0.0,
            )
        elif t == "message":
            yield (
                ev(
                    "response.output_item.added",
                    output_index=oi,
                    item={**it, "content": [], "status": "in_progress"},
                ),
                0.0,
            )
            part = it["content"][0]
            yield (
                ev(
                    "response.content_part.added",
                    item_id=it["id"],
                    output_index=oi,
                    content_index=0,
                    part={**part, "text": ""},
                ),
                0.0,
            )
            for p in _chunks(part["text"], piece):
                yield (
                    ev(
                        "response.output_text.delta",
                        item_id=it["id"],
                        output_index=oi,
                        content_index=0,
                        delta=p,
                        logprobs=[],
                    ),
                    delay,
                )
            yield (
                ev(
                    "response.output_text.done",
                    item_id=it["id"],
                    output_index=oi,
                    content_index=0,
                    text=part["text"],
                    logprobs=[],
                ),
                0.0,
            )
            yield (
                ev(
                    "response.content_part.done",
                    item_id=it["id"],
                    output_index=oi,
                    content_index=0,
                    part=part,
                ),
                0.0,
            )
        elif t == "function_call":
            yield (
                ev(
                    "response.output_item.added",
                    output_index=oi,
                    item={**it, "arguments": "", "status": "in_progress"},
                ),
                0.0,
            )
            for p in _chunks(it["arguments"], piece * 3 if delay else piece):
                yield (
                    ev(
                        "response.function_call_arguments.delta",
                        item_id=it["id"],
                        output_index=oi,
                        delta=p,
                    ),
                    delay,
                )
            yield (
                ev(
                    "response.function_call_arguments.done",
                    item_id=it["id"],
                    output_index=oi,
                    arguments=it["arguments"],
                ),
                0.0,
            )
        else:  # custom_tool_call
            yield (
                ev(
                    "response.output_item.added",
                    output_index=oi,
                    item={**it, "input": "", "status": "in_progress"},
                ),
                0.0,
            )
            for p in _chunks(it["input"], piece * 3 if delay else piece):
                yield (
                    ev(
                        "response.custom_tool_call_input.delta",
                        item_id=it["id"],
                        output_index=oi,
                        delta=p,
                    ),
                    delay,
                )
            yield (
                ev(
                    "response.custom_tool_call_input.done",
                    item_id=it["id"],
                    output_index=oi,
                    input=it["input"],
                ),
                0.0,
            )
        yield ev("response.output_item.done", output_index=oi, item=it), 0.0
    fr = reply.get("finish_reason")
    usage = _usage(request_tokens, reply)
    if fr in ("length", "content_filter"):
        why = "max_output_tokens" if fr == "length" else "content_filter"
        yield (
            ev(
                "response.incomplete",
                response=_response(
                    rid,
                    model,
                    created,
                    "incomplete",
                    items,
                    usage,
                    {"incomplete_details": {"reason": why}},
                ),
            ),
            0.0,
        )
    else:
        yield (
            ev(
                "response.completed",
                response=_response(rid, model, created, "completed", items, usage),
            ),
            0.0,
        )


def reply_json(
    reply: dict,
    *,
    model: str,
    rid: str,
    created: int,
    request_tokens: int = 0,
    id_prefix: str = "call",
) -> dict:
    fr = reply.get("finish_reason")
    if fr in ("length", "content_filter"):
        why = "max_output_tokens" if fr == "length" else "content_filter"
        return _response(
            rid,
            model,
            created,
            "incomplete",
            _items(reply, rid, id_prefix),
            _usage(request_tokens, reply),
            {"incomplete_details": {"reason": why}},
        )
    return _response(
        rid,
        model,
        created,
        "completed",
        _items(reply, rid, id_prefix),
        _usage(request_tokens, reply),
    )
