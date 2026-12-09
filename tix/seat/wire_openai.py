"""Wire adapter: OpenAI chat-completions (`POST /v1/chat/completions`, SSE streaming).

Two jobs, both pure functions so they can be tested without a socket:
  parse_request(body_text, headers) -> normalized request (see store.py)
  encode_reply(reply, ...)          -> iterator of (bytes, pause_seconds) SSE frames
  reply_json(reply, ...)            -> the non-streaming response object
"""

from __future__ import annotations

import json
from collections.abc import Iterator

PATH = "/v1/chat/completions"
REDACT = {"authorization", "proxy-authorization", "x-api-key", "api-key", "cookie"}
AUTH_SCHEMES = {"bearer", "basic", "digest", "token", "negotiate"}
KNOWN_MSG = {"role", "content", "tool_calls", "tool_call_id", "name"}


class BadRequest(ValueError):
    pass


def redact_headers(headers) -> dict:
    out = {}
    for k, v in headers.items():
        if k.lower() in REDACT:
            first = v.split(" ", 1)[0]
            scheme = (
                first
                if k.lower() in ("authorization", "proxy-authorization")
                and " " in v
                and first.lower() in AUTH_SCHEMES
                else ""
            )
            out[k] = (scheme + " " if scheme else "") + f"[redacted, {len(v)} chars]"
        else:
            out[k] = v
    return out


def _text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict) and p.get("type") == "text":
                parts.append(str(p.get("text", "")))
            elif isinstance(p, dict):
                parts.append(f"[{p.get('type', 'part')}]")
            else:
                parts.append(str(p))
        return "\n".join(parts)
    return str(content)


def parse_request(body_text: str, headers) -> dict:
    try:
        body = json.loads(body_text)
    except ValueError as e:
        raise BadRequest(f"body is not JSON: {e}") from None
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        raise BadRequest("body has no messages list")
    system_parts: list[str] = []
    messages: list[dict] = []
    for m in body["messages"]:
        if not isinstance(m, dict):
            raise BadRequest("message is not an object")
        role = str(m.get("role", ""))
        if role in ("system", "developer") and not messages:
            system_parts.append(_text(m.get("content")))
            continue
        msg = {"role": role, "text": _text(m.get("content"))}
        calls = []
        for c in m.get("tool_calls") or []:
            fn = (c or {}).get("function") or {}
            calls.append(
                {
                    "id": (c or {}).get("id", ""),
                    "name": fn.get("name", ""),
                    "arguments": fn.get("arguments", ""),
                }
            )
        if calls:
            msg["tool_calls"] = calls
        if m.get("tool_call_id"):
            msg["tool_call_id"] = m["tool_call_id"]
        if m.get("name"):
            msg["name"] = m["name"]
        extra = {k: v for k, v in m.items() if k not in KNOWN_MSG}
        if extra:
            msg["extra"] = extra
        messages.append(msg)
    tools = []
    for t in body.get("tools") or []:
        fn = (t or {}).get("function") or {}
        tools.append(
            {
                "name": fn.get("name", ""),
                "label": fn.get("name", ""),
                "kind": "function",
                "description": fn.get("description", ""),
                "parameters": fn.get("parameters") or {},
            }
        )
    params = {k: v for k, v in body.items() if k not in ("messages", "tools", "model")}
    return {
        "wire": "openai-chat",
        "model": body.get("model", ""),
        "system": "\n\n".join(system_parts),
        "system_parts": [{"role": "system", "text": x} for x in system_parts],
        "tools": tools,
        "messages": messages,
        "params": params,
        "headers": redact_headers(dict(headers)),
        "raw": body_text,
        "conv": "",
        "conv_label": "",
    }


def wants_stream(request: dict) -> bool:
    return bool(request["params"].get("stream"))


def _args_text(a) -> str:
    return a if isinstance(a, str) else json.dumps(a, separators=(",", ":"))


def _chunks(s: str, n: int):
    return [s[i : i + n] for i in range(0, len(s), n)] or [""]


def finish_reason(reply: dict) -> str:
    return reply.get("finish_reason") or ("tool_calls" if reply.get("tool_calls") else "stop")


def _usage(request_tokens: int, reply: dict) -> dict:
    out = len(reply.get("text") or "") + sum(
        len(c.get("name", "")) + len(_args_text(c.get("arguments", "")))
        for c in reply.get("tool_calls", [])
    )
    c = (out + 3) // 4
    return {
        "prompt_tokens": request_tokens,
        "completion_tokens": c,
        "total_tokens": request_tokens + c,
    }


def keepalive(**_) -> bytes:
    """Bytes that keep an idle stream open while the page holds the request or reply."""
    return b": waiting for the model\n\n"


def _frame(obj) -> bytes:
    return b"data: " + json.dumps(obj, separators=(",", ":")).encode() + b"\n\n"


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
    """SSE frames for a normalized reply. `delay_ms` 0 sends text and arguments in one chunk each;
    otherwise they are cut into small pieces with that pause between pieces."""
    delay = max(0, int(reply.get("delay_ms") or 0)) / 1000.0
    piece = 3 if delay else 10**9

    def chunk(delta, finish=None):
        return _frame(
            {
                "id": rid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
        )

    if reply.get("error"):
        e = reply["error"]
        yield (
            _frame(
                {
                    "error": {
                        "message": str(e.get("message", "error")),
                        "type": "seat_error",
                        "code": e.get("status", 500),
                    }
                }
            ),
            0.0,
        )
        return
    yield chunk({"role": "assistant", "content": ""}), 0.0
    if reply.get("reasoning"):
        yield chunk({"reasoning_content": reply["reasoning"]}), 0.0
    text = reply.get("text") or ""
    if text:
        for p in _chunks(text, piece):
            yield chunk({"content": p}), delay
    for i, c in enumerate(reply.get("tool_calls", [])):
        cid = c.get("id") or f"{id_prefix}_{i + 1}"
        yield (
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": i,
                            "id": cid,
                            "type": "function",
                            "function": {"name": c.get("name", ""), "arguments": ""},
                        }
                    ]
                }
            ),
            delay,
        )
        for p in _chunks(_args_text(c.get("arguments", "")), piece * 3 if delay else piece):
            yield chunk({"tool_calls": [{"index": i, "function": {"arguments": p}}]}), delay
    yield chunk({}, finish_reason(reply)), 0.0
    yield (
        _frame(
            {
                "id": rid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [],
                "usage": _usage(request_tokens, reply),
            }
        ),
        0.0,
    )
    yield b"data: [DONE]\n\n", 0.0


def reply_json(
    reply: dict,
    *,
    model: str,
    rid: str,
    created: int,
    request_tokens: int = 0,
    id_prefix: str = "call",
) -> dict:
    msg: dict = {"role": "assistant", "content": reply.get("text") or None}
    calls = [
        {
            "id": c.get("id") or f"{id_prefix}_{i + 1}",
            "type": "function",
            "function": {
                "name": c.get("name", ""),
                "arguments": _args_text(c.get("arguments", "")),
            },
        }
        for i, c in enumerate(reply.get("tool_calls", []))
    ]
    if calls:
        msg["tool_calls"] = calls
    if reply.get("reasoning"):
        msg["reasoning_content"] = reply["reasoning"]
    return {
        "id": rid,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason(reply)}],
        "usage": _usage(request_tokens, reply),
    }
