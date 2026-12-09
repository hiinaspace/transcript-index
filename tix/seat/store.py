"""Wire-agnostic turn store for `tix seat`.

A turn is one request from the harness to "the model". It is created `waiting`, then answered
(a normalized reply dict), abandoned (the harness hung up first) or failed. Handler threads of
the model endpoint block in `wait_answer`; the page long-polls `wait_version`.

Normalized request (produced by a wire adapter):
  {wire, model, system: str, tools: [{name, description, parameters}],
   messages: [{role, text, tool_calls: [{id, name, arguments}], tool_call_id, name}],
   params: {...everything else sent...}, headers: {...redacted...}, raw: <exact body text>}
A turn also has a `phase` while it is waiting. Without an upstream it is always `request_hold`
(waiting for the human). With one: request_hold, streaming (the model is answering), reply_hold
(the model's reply is complete and held), upstream_error. `rev` counts changes to the turn so the
page can refetch it. Actions from the page (send, release, answer, resend, stop) are posted with
`post_action` and consumed by the handler thread that owns the turn with `wait_action`.
Normalized reply (consumed by a wire adapter):
  {text: str, reasoning: str, tool_calls: [{name, arguments: str|dict, id?, kind?, namespace?}],
   finish_reason: str|None,
   delay_ms: int, error: {status, message}|None}
"""

from __future__ import annotations

import json
import threading
import time

WAITING, ANSWERED, ABANDONED = "waiting", "answered", "abandoned"
ACTIVE_S = 20.0  # a thread counts as active for this long after its latest request


def common_prefix(a: list, b: list) -> int:
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        n += 1
    return n


def approx_tokens(chars: int) -> int:
    """Token-ish size: about four characters per token. Labelled approximate everywhere."""
    return (chars + 3) // 4


def sizes(req: dict) -> dict:
    sysc = len(req.get("system") or "")
    toolc = sum(
        len(json.dumps(t["raw"]))
        if "raw" in t
        else len(t.get("name", "")) + len(t.get("description", "")) + len(str(t.get("parameters")))
        for t in req.get("tools", [])
        if t.get("callable") is not False or "raw" not in t
    )
    msgc = 0
    for m in req.get("messages", []):
        msgc += len(m.get("text") or "")
        for c in m.get("tool_calls") or []:
            msgc += len(c.get("name", "")) + len(str(c.get("arguments", "")))
    return {
        "system_chars": sysc,
        "tools_chars": toolc,
        "messages_chars": msgc,
        "body_bytes": len(req.get("raw", "").encode()),
        "approx_tokens": approx_tokens(sysc + toolc + msgc),
    }


def req_conv(t: dict) -> str:
    """The thread a turn belongs to (the key of the thread's first request)."""
    return t["thread"]


class Store:
    def __init__(self, clock=time.time):
        self._cv = threading.Condition()
        self._turns: list[dict] = []
        self._version = 0
        self._clock = clock
        self._alias: dict[str, str] = {}  # raw conversation key -> thread key
        self._last: dict[str, int] = {}  # thread key -> id of its latest turn
        self._actions: dict[int, dict] = {}

    def _bump(self):
        self._version += 1
        self._cv.notify_all()

    def _extends(self, request: dict) -> str | None:
        """Thread whose latest request this one continues: same lane (agent and thread kind) and
        system text, and its messages are a proper prefix of ours (an identical request only
        counts when the earlier one was abandoned, i.e. a retry)."""
        msgs = request["messages"]
        for key, tid in sorted(self._last.items(), key=lambda kv: -kv[1]):
            t = self._turns[tid - 1]
            pr = t["request"]
            if (
                pr.get("wire") != request.get("wire")
                or pr.get("lane", "") != request.get("lane", "")
                or (pr.get("origin") or {}).get("role", "main")
                != (request.get("origin") or {}).get("role", "main")
                or pr.get("system") != request.get("system")
                or not pr["messages"]
            ):
                continue
            n = common_prefix(pr["messages"], msgs)
            if n == len(pr["messages"]) and (len(msgs) > n or t["state"] == ABANDONED):
                return key
        return None

    def _thread_of(self, request: dict) -> str:
        conv = request.get("conv", "")
        legacy = not conv and request.get("wire") == "openai-chat"  # pi sends no key: one thread
        if (conv or legacy) and conv in self._alias:
            return self._alias[conv]
        if legacy:
            thread = ""
        else:
            # A key we have not seen (or none). Codex keeps one thread id for a whole conversation;
            # if a request with a new id continues an existing thread, it belongs to that thread.
            thread = self._extends(request) or conv or f"anon-{len(self._last) + 1}"
        if conv or legacy:
            self._alias[conv] = thread
        return thread

    # -- side requests: housekeeping calls the harness makes that the user never typed
    def _is_main(self, tid: int) -> bool:
        return self._turns[tid - 1]["role"] == "main"

    def _active_main(self, install: str) -> str | None:
        """The main thread of this installation with the latest activity, if it is active now:
        it has a request waiting or its latest request is under ACTIVE_S old."""
        best = None
        for key, tid in self._last.items():
            t = self._turns[tid - 1]
            if t["role"] != "main" or (install and t["install"] and t["install"] != install):
                continue
            active = t["state"] == WAITING or self._clock() - t["created"] < ACTIVE_S
            if active and (best is None or tid > self._last[best]):
                best = key
        return best

    def _latest_main(self, install: str) -> str | None:
        best = None
        for key, tid in self._last.items():
            t = self._turns[tid - 1]
            if (
                t["role"] == "main"
                and not (install and t["install"] and t["install"] != install)
                and (best is None or tid > self._last[best])
            ):
                best = key
        return best

    def _role_of(
        self, request: dict, thread: str, known: bool
    ) -> tuple[str, dict | None, str | None]:
        """(role, side, parent thread) for a new turn. Roles: main, subagent, side. A side is what
        the wire adapter says it is, or, for a kind of request we have no signal for, a request that
        has no tools, opens a thread we have not seen, is not a user turn and arrives while another
        thread of the same installation is active."""
        o = request.get("origin") or {}
        role, kind, why = o.get("role", "main"), o.get("kind", ""), o.get("why", "")
        install = o.get("install", "")
        if (
            role == "main"
            and not known
            and request.get("wire") == "openai-responses"
            and not o.get("has_tools")
            and not o.get("user_turn")
            and self._active_main(install)
        ):
            role, kind, why = (
                "side",
                "unknown",
                "no tools, a thread not seen before, while another thread was active",
            )
        if known and role == "main":  # a thread we took for a side request stays one
            prev = self._turns[self._last[thread] - 1]
            if prev["role"] == "side":
                return "side", prev["side"], prev["parent"]
        parent = None
        ref = o.get("parent_ref", "")
        if ref:
            parent = self._alias.get(ref) or (ref if ref in self._last else None)
            if parent and not self._is_main(self._last[parent]):
                parent = self._turns[self._last[parent] - 1]["parent"]
        if role == "side" and not parent:
            parent = self._latest_main(install)
        return role, ({"kind": kind, "why": why} if role == "side" else None), parent

    def _adopt_orphans(self, thread: str, install: str) -> None:
        for t in self._turns:
            if (
                t["role"] == "side"
                and t["parent"] is None
                and (not install or not t["install"] or t["install"] == install)
            ):
                t["parent"] = thread
                t["rev"] += 1

    # -- harness side
    def add_turn(self, request: dict, client: str = "") -> int:
        with self._cv:
            thread = self._thread_of(request)
            known = thread in self._last
            role, side, parent = self._role_of(request, thread, known)
            install = (request.get("origin") or {}).get("install", "")
            before = [self._turns[self._last[thread] - 1]] if thread in self._last else []
            prev = before[-1]["request"]["messages"] if before else []
            msgs = request["messages"]
            n = common_prefix(prev, msgs) if before else 0
            turn = {
                "id": len(self._turns) + 1,
                "state": WAITING,
                "created": self._clock(),
                "answered_at": None,
                "request": request,
                "thread": thread,
                "role": role,  # main | subagent | side
                "side": side,  # {kind, why} for a side request
                "parent": parent,  # thread a side request or subagent belongs to
                "install": install,
                "client": client,
                # messages[new_from:] are new since the previous request; prefix_changed means
                # earlier history differs from last time (compaction, edit, a new session).
                "new_from": n,
                "prefix_changed": bool(before) and n < len(prev),
                "prev_id": before[-1]["id"] if before else None,
                "sizes": sizes(request),
                "reply": None,
                "phase": "request_hold",
                "rev": 0,
                "upstream": None,  # what will be / was sent upstream (see passthrough.py)
                "partial": None,  # the model's reply so far while streaming
                "model_reply": None,  # the model's reply as received, when it was edited or discarded
                "source": None,  # how the final reply came about: model, model-edited, human, error
            }
            self._turns.append(turn)
            self._last[thread] = turn["id"]
            if role == "main":
                self._adopt_orphans(thread, install)
            self._bump()
            return turn["id"]

    def wait_answer(self, tid: int, timeout: float):
        """Block until the turn leaves `waiting` or timeout; return the reply or None."""
        end = self._clock() + timeout
        with self._cv:
            t = self._turns[tid - 1]
            while t["state"] == WAITING:
                left = end - self._clock()
                if left <= 0:
                    return None
                self._cv.wait(min(left, 0.25))
            return t["reply"]

    def abandon(self, tid: int) -> bool:
        with self._cv:
            t = self._turns[tid - 1]
            if t["state"] != WAITING:
                return False
            t["state"] = ABANDONED
            t["phase"] = "done"
            t["answered_at"] = self._clock()
            t["rev"] += 1
            self._actions.pop(tid, None)
            self._bump()
            return True

    # -- page / script side
    def answer(
        self, tid: int, reply: dict, source: str = "human", model_reply: dict | None = None
    ) -> bool:
        with self._cv:
            if not 1 <= tid <= len(self._turns):
                return False
            t = self._turns[tid - 1]
            if t["state"] != WAITING:
                return False
            t["reply"] = reply
            t["source"] = source
            if model_reply is not None:
                t["model_reply"] = model_reply
            t["state"] = ANSWERED
            t["phase"] = "done"
            t["partial"] = None
            t["answered_at"] = self._clock()
            t["rev"] += 1
            self._actions.pop(tid, None)
            self._bump()
            return True

    # -- pass-through: handler thread side
    def update(self, tid: int, **fields) -> None:
        """Set turn fields (phase, upstream, partial, model_reply) and wake the page."""
        with self._cv:
            t = self._turns[tid - 1]
            t.update(fields)
            t["rev"] += 1
            self._bump()

    def update_upstream(self, tid: int, **fields) -> None:
        with self._cv:
            t = self._turns[tid - 1]
            t["upstream"] = {**(t["upstream"] or {}), **fields}
            t["rev"] += 1
            self._bump()

    def wait_action(self, tid: int, timeout: float) -> dict | None:
        end = self._clock() + timeout
        with self._cv:
            while tid not in self._actions:
                left = end - self._clock()
                if left <= 0 or self._turns[tid - 1]["state"] != WAITING:
                    return None
                self._cv.wait(min(left, 0.25))
            return self._actions.pop(tid)

    def clear_action(self, tid: int) -> None:
        with self._cv:
            self._actions.pop(tid, None)

    # -- pass-through: page side
    def post_action(self, tid: int, action: dict, phases: tuple[str, ...]) -> bool:
        """Queue an action for the handler of a waiting turn that is in one of `phases`."""
        with self._cv:
            if not 1 <= tid <= len(self._turns):
                return False
            t = self._turns[tid - 1]
            if t["state"] != WAITING or t["phase"] not in phases or tid in self._actions:
                return False
            self._actions[tid] = action
            self._bump()
            return True

    def touch(self) -> None:
        """Wake long-polls after a change outside any turn (the break mode)."""
        with self._cv:
            self._bump()

    def waiting_ids(self) -> list[int]:
        with self._cv:
            return [t["id"] for t in self._turns if t["state"] == WAITING]

    def get(self, tid: int) -> dict | None:
        with self._cv:
            if not 1 <= tid <= len(self._turns):
                return None
            return dict(self._turns[tid - 1])

    def turn(self, tid: int) -> dict:
        """get() for a turn id that must exist: KeyError instead of None."""
        t = self.get(tid)
        if t is None:
            raise KeyError(tid)
        return t

    def summaries(self) -> list[dict]:
        with self._cv:
            return [self._summary(t) for t in self._turns]

    @staticmethod
    def _summary(t: dict) -> dict:
        r = t["reply"]
        if r is None:
            rs = None
        elif r.get("error"):
            rs = "error " + str(r["error"].get("status"))
        else:
            parts = [c["name"] for c in r.get("tool_calls", [])]
            rs = ", ".join(parts) if parts else ("text" if r.get("text") else "empty")
        req = t["request"]
        last = req["messages"][-1] if req["messages"] else None
        return {
            "id": t["id"],
            "state": t["state"],
            "phase": t["phase"],
            "rev": t["rev"],
            "source": t["source"],
            "role": t["role"],
            "side": t["side"],
            "parent": t["parent"],
            "wire": t["request"].get("wire", ""),
            "conv": req_conv(t),
            "conv_label": t["request"].get("conv_label", ""),
            "created": t["created"],
            "reply": rs,
            "last_role": last["role"] if last else None,
            "last_text": ((last.get("text") or "")[:80] if last else ""),
            "n_messages": len(req["messages"]),
            "approx_tokens": t["sizes"]["approx_tokens"],
        }

    def wait_version(self, since: int, timeout: float) -> tuple[int, list[dict]]:
        """Long-poll: return (version, summaries) once version != since, or after timeout."""
        end = self._clock() + timeout
        with self._cv:
            while self._version == since:
                left = end - self._clock()
                if left <= 0:
                    break
                self._cv.wait(left)
            return self._version, [self._summary(t) for t in self._turns]
