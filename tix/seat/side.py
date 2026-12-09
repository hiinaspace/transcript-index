"""Side requests: model calls a harness makes on its own that the user never typed (Codex asks for
a thread title, consolidates memories, ...). The page folds them under the conversation they
belong to, and a policy decides what happens to them:

  hold   wait for the page, like any other request
  auto   answer at once with a minimal valid reply (`canned`)
  model  with an upstream: forward it without stopping, whatever the break mode
"""

from __future__ import annotations

POLICIES = {
    "auto": "answered automatically",
    "hold": "held for you",
    "model": "sent to the model",
}


def default_policy(has_upstream: bool) -> str:
    return "model" if has_upstream else "auto"


def _from_schema(s, depth=0):
    """The smallest value that satisfies a JSON schema, as far as Codex's output schemas go."""
    if not isinstance(s, dict) or depth > 8:
        return None
    if "enum" in s and s["enum"]:
        return s["enum"][0]
    if "const" in s:
        return s["const"]
    ty = s.get("type")
    if isinstance(ty, list):
        ty = next((t for t in ty if t != "null"), "null")
    if ty == "object" or "properties" in s:
        props = s.get("properties") or {}
        return {k: _from_schema(props.get(k), depth + 1) for k in (s.get("required") or props)}
    if ty == "array":
        n = int(s.get("minItems") or 0)
        return [_from_schema(s.get("items"), depth + 1) for _ in range(n)]
    if ty == "string":
        lo, hi = int(s.get("minLength") or 0), int(s.get("maxLength") or 1000)
        return "Seat session"[:hi].ljust(lo, "x")
    if ty in ("integer", "number"):
        return s.get("minimum", 0)
    if ty == "boolean":
        return False
    return None


def canned(request: dict, kind: str = "") -> dict:
    """A reply that does nothing and breaks nothing.

    If the request asks for structured output (Codex's thread title does: an object with a
    `title`), the smallest JSON that fits the schema. Otherwise a one-line no-op text: Codex's
    memory consolidation expects the model to edit files with tools, so with no tool call it
    changes nothing, records a failed job (status failed_invalid_artifacts) and retries after a back-off.
    Checked against Codex 0.171 with a plain "ok" reply; the canned text is the same kind of reply."""
    fmt = (
        ((request.get("params") or {}).get("text") or {}).get("format")
        if isinstance((request.get("params") or {}).get("text"), dict)
        else None
    )
    if isinstance(fmt, dict) and fmt.get("type") == "json_schema":
        import json

        text = json.dumps(_from_schema(fmt.get("schema")))
    else:
        text = "Nothing to do."
    return {
        "text": text,
        "reasoning": "",
        "tool_calls": [],
        "finish_reason": "stop",
        "delay_ms": 0,
        "error": None,
    }
