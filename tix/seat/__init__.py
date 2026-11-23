"""`tix seat`: sit in the model's chair for a coding-agent harness, with no LLM involved.

A terminal harness (first target: pi) is pointed at a local fake model server. Every time the
harness calls the model, the request is parked as a "turn" and shown on a web page; the human
types the model's reply (text, tool calls) and it streams back to the harness, which runs the
tools and calls again. Nothing leaves loopback.

Layout, kept layered on purpose:

  store.py        wire-agnostic turn store: parked requests, replies, abandonment, long-poll
                  versioning, "what is new since the previous request". Knows no wire format.
  wire_openai.py  the one wire adapter so far (OpenAI chat-completions + SSE): raw body ->
                  normalized request, normalized reply -> SSE or JSON bytes.
  server.py       HTTP: model endpoint (adapter + store), page API, Host/Origin checks, script mode.
  piconfig.py     writes an isolated pi config dir.
  web/index.html  the debugger page (one file, no libraries).

Later extensions this split is meant to allow (not built):
  * other harnesses over other wire APIs: add a `wire_*.py` exposing the same two functions
    (`parse_request`, `encode_reply`) and route its path in server.py; the store and page are
    unchanged because they only see the normalized request/reply shapes.
  * pass-through / breakpoints: a real model answers; the server parks the turn before
    forwarding (or after the reply) and the page can pause and edit the request or the reply.
    That is a second "answerer" next to the human one, filling the same `Store.answer` slot.
"""
