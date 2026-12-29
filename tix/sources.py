"""Parsers for the five sources. Each yields Session records; none writes anything.

Export files are untrusted downloaded data: they are only json-parsed here.
"""

from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import sqlite3
from collections.abc import Iterable, Iterator
from pathlib import Path

from . import collect
from .model import Msg, Session, Usage, typed
from .spans import AgySpans, ClaudeSpans, CodexSpans
from .wake import turn_kind

HOME = Path.home()
HOST = os.uname().nodename


def _lines(path: str) -> Iterator[str]:
    if path.endswith(".zst"):
        from compression import zstd  # Python 3.14+

        with zstd.open(path, "rt", encoding="utf-8", errors="replace") as f:
            yield from f
    else:
        with open(path, encoding="utf-8", errors="replace") as f:
            yield from f


def _records(path: str) -> Iterator[dict]:
    for line in _lines(path):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            yield d


def _epoch(t) -> str | None:
    if t is None:
        return None
    try:
        return (
            dt.datetime.fromtimestamp(float(t), dt.UTC).isoformat(timespec="milliseconds")[:-6]
            + "Z"
        )
    except TypeError, ValueError, OverflowError:
        return None


def _iso(t: str | None) -> str | None:
    """Normalize ISO timestamps to UTC 'YYYY-MM-DDTHH:MM:SS.mmmZ' so they sort as text."""
    if not t:
        return None
    try:
        d = dt.datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        return t
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.UTC)
    return d.astimezone(dt.UTC).isoformat(timespec="milliseconds")[:-6] + "Z"


def _jdump(x) -> str:
    return x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)


# ---------------------------------------------------------------- Claude Code


def homes() -> list[Path]:
    """Homes to read logs from: the hosts' folders of collected logs (tix/collect.py), then this one."""
    return [*collect.homes(), HOME]


def _one_each(found: Iterable[tuple[str, str]]) -> list[str]:
    """The first path of each key. Homes are read collected-first, so while a shared folder still
    puts another host's logs in this home too, the copy that names its host is the one used."""
    out: dict[str, str] = {}
    for key, p in found:
        out.setdefault(key, p)
    return list(out.values())


def claude_code_files() -> list[str]:
    # Subagents live in <sid>/subagents/agent-*.jsonl; Workflow agents one level
    # deeper in <sid>/subagents/workflows/wf_*/agent-*.jsonl (journal.jsonl is not a transcript).
    return _one_each(
        (p[len(base) :], p)
        for base in (str(h / ".claude/projects") for h in homes())
        for p in glob.glob(f"{base}/*/*.jsonl")
        + glob.glob(f"{base}/*/*/subagents/**/agent-*.jsonl", recursive=True)
    )


MIDTURN = "The user sent a new message while you were working:\n"
MIDTURN_END = "\n\nThis is how Claude Code surfaces"
ASKED = ("Your questions have been answered:", "User has answered your questions:")
ASK_RE = re.compile(r'"((?:[^"\\]|\\.)*)"="((?:[^"\\]|\\.)*)"')

INTERACTIVE_ENTRYPOINTS = {"cli", "claude-desktop", "claude-vscode", "claude-jetbrains", "remote"}
# Entrypoints a headless `claude -p` child inherits from the session that ran it, so the entrypoint
# proves nothing; what S types there is always stamped origin=human (true since at least 2.1.293).
STAMPED_ENTRYPOINTS = {"claude-desktop"}


def _ignored_hook(d: dict) -> str | None:
    """The hook's name, if this record says a PostToolUse hook's output was thrown away and the
    tool's original output used. The record's own text is not kept: it can quote the output."""
    a = d.get("attachment")
    if not isinstance(a, dict) or a.get("type") != "hook_error_during_execution":
        return None
    if a.get("hookEvent") != "PostToolUse":
        return None
    name = a.get("hookName")
    return name if isinstance(name, str) and re.fullmatch(r"[\w:.-]{1,80}", name) else "PostToolUse"


def parse_claude_code(path: str) -> Session | None:
    is_sub = "/subagents/" in path
    sid_native = os.path.basename(path)[: -len(".jsonl")]
    entry: set[str] = set()
    s: Session | None = None
    title = None
    usage: dict[str, Usage] = {}
    cur_kind: str | None = "subagent" if is_sub else "start"
    turn_no = 0
    sp = ClaudeSpans(is_sub)
    stamped_msgs: set[int] = set()
    answers: set[int] = set()  # AskUserQuestion answers: S's, but their records carry no stamp
    for d in _records(path):
        t = d.get("type")
        if t == "api-request":
            sp.request(_iso(d.get("timestamp")))
            continue
        if t in ("custom-title", "ai-title"):
            title = d.get("customTitle") or d.get("aiTitle") or title
            continue
        if t == "summary" and d.get("summary"):
            title = title or d["summary"]
            continue
        if t == "attachment" and s is not None and (hook := _ignored_hook(d)):
            s.ignored_hooks.append((_iso(d.get("timestamp")), hook))
            continue
        if t == "attachment" and s is not None and not is_sub:
            a = d.get("attachment") or {}
            o = a.get("origin") or {}
            if (
                a.get("type") == "queued_command"
                and a.get("commandMode") == "prompt"
                and o.get("kind") == "human"
                and isinstance(a.get("prompt"), str)
            ):
                # S typed this while the agent was mid-turn.
                s.add(
                    Msg(
                        _iso(a.get("timestamp") or d.get("timestamp")),
                        "user",
                        "text",
                        a["prompt"],
                        owner=True,
                    )
                )
                if a["prompt"].strip():
                    stamped_msgs.add(id(s.msgs[-1]))
            continue
        if t not in ("user", "assistant"):
            continue
        if s is None:
            if is_sub:
                native = sid_native  # 'agent-<agentId>'
                parent = f"claude-code:{d.get('sessionId')}" if d.get("sessionId") else None
            else:
                native = d.get("sessionId") or sid_native
                parent = None
            s = Session(
                sid=f"claude-code:{native}",
                service="claude-code",
                vendor="anthropic",
                source="cc-jsonl",
                native_id=native,
                kind="subagent" if is_sub else "interactive",
                host=HOST,
                cwd=d.get("cwd"),
                parent_sid=parent,
                file=path,
            )
        if d.get("entrypoint"):
            entry.add(d["entrypoint"])
        ts = _iso(d.get("timestamp"))
        sp.feed(d, ts)
        msg = d.get("message") or {}
        side = bool(d.get("isSidechain")) and not is_sub
        effort = d.get("effort")
        if t == "assistant":
            model = msg.get("model")
            mid = msg.get("id") or d.get("requestId")
            u = msg.get("usage")
            key = None
            if mid and isinstance(u, dict) and model and model != "<synthetic>":
                key = f"anthropic:{mid}"
                otd = u.get("output_tokens_details") or {}
                # Streaming writes one line per content block, all carrying the
                # message's usage; the last one seen is final.
                usage[key] = Usage(
                    key=key,
                    ts=ts,
                    model=model,
                    effort=effort,
                    input=u.get("input_tokens") or 0,
                    cache_read=u.get("cache_read_input_tokens") or 0,
                    cache_write=u.get("cache_creation_input_tokens") or 0,
                    output=u.get("output_tokens") or 0,
                    reasoning=otd.get("thinking_tokens") or 0,
                    turn_kind=cur_kind,
                    turn=turn_no,
                )
            content = msg.get("content")
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            for b in content or []:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text":
                    s.add(
                        Msg(ts, "assistant", "text", b.get("text") or "", model, effort, False, key)
                    )
                elif bt == "thinking" and b.get("thinking"):
                    s.add(
                        Msg(ts, "assistant", "thinking", b["thinking"], model, effort, False, key)
                    )
                elif bt == "tool_use":
                    s.add(
                        Msg(
                            ts,
                            "assistant",
                            "tool_use",
                            f"{b.get('name')} {_jdump(b.get('input'))}",
                            model,
                            effort,
                            False,
                            key,
                        )
                    )
        else:
            content = msg.get("content")
            meta = bool(d.get("isMeta") or d.get("isCompactSummary"))
            if not is_sub and not d.get("isMeta") and not side:
                raw = msg.get("content")
                blocks = [{"type": "text", "text": raw}] if isinstance(raw, str) else raw or []
                if not (
                    blocks
                    and all(isinstance(x, dict) and x.get("type") == "tool_result" for x in blocks)
                ):
                    txt_all = " ".join(
                        x.get("text", "")
                        for x in blocks
                        if isinstance(x, dict) and x.get("type") == "text"
                    )
                    k = turn_kind(txt_all, bool(d.get("isCompactSummary")))
                    if k:
                        cur_kind = k
                        turn_no += 1
            origin = d.get("origin")
            human = not (isinstance(origin, dict) and origin.get("kind") not in (None, "human"))
            # Remote Control sessions run with an SDK entrypoint but stamp what S typed as origin human.
            stamped = isinstance(origin, dict) and origin.get("kind") == "human"
            n_before = len(s.msgs) if s is not None else 0
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            for b in content or []:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text":
                    txt = b.get("text") or ""
                    ok = not (is_sub or side or meta) and human
                    if txt.startswith(MIDTURN):
                        # S typed while the agent was working; the harness wraps it.
                        body = txt[len(MIDTURN) :].split(MIDTURN_END)[0].strip()
                        s.add(Msg(ts, "user", "text", body, owner=ok))
                        continue
                    s.add(Msg(ts, "user", "text", txt, owner=ok and typed(txt)))
                elif bt == "tool_result":
                    c = b.get("content")
                    if isinstance(c, list):
                        c = "\n".join(
                            x.get("text", "") for x in c if isinstance(x, dict) and x.get("text")
                        )
                    c = c if isinstance(c, str) else _jdump(c)
                    s.add(Msg(ts, "tool", "tool_result", c))
                    if c.startswith(ASKED) and not (is_sub or side):
                        # AskUserQuestion answers are S's choices (and notes).
                        ans = [a for _q, a in ASK_RE.findall(c)]
                        if ans:
                            s.add(Msg(ts, "user", "text", "\n".join(ans), owner=True))
                            answers.add(id(s.msgs[-1]))
            if stamped and s is not None:
                stamped_msgs.update(id(m) for m in s.msgs[n_before:])
    if s is None:
        return None
    if not is_sub and entry and not (entry & (INTERACTIVE_ENTRYPOINTS - STAMPED_ENTRYPOINTS)):
        if stamped_msgs:
            if not entry & INTERACTIVE_ENTRYPOINTS:
                s.kind = "remote-control"  # SDK entrypoint driven by S from another device
        else:
            s.kind = "sdk"  # claude -p / Agent SDK runs: the "user" is a program
        for m in s.msgs:
            m.owner = m.owner and bool(stamped_msgs) and id(m) in stamped_msgs | answers
    s.title = title
    s.usage = usage
    s.spans = sp.finish()
    return s


# ---------------------------------------------------------------- Codex


def _mtime(path: str) -> int:
    try:
        return int(os.stat(path).st_mtime)
    except OSError:
        return 0


def codex_files() -> list[str]:
    # Codex compresses a finished rollout in place and moves archived ones. A collected folder keeps
    # what it has seen, so one rollout can be there twice: the newest copy counts.
    def rollouts(home: Path) -> list[str]:
        base = str(home / ".codex")
        found = glob.glob(f"{base}/sessions/*/*/*/*") + glob.glob(f"{base}/archived_sessions/*")
        logs = [p for p in found if p.endswith((".jsonl", ".jsonl.zst"))]
        return sorted(logs, key=lambda p: (_mtime(p), p.endswith(".zst")), reverse=True)

    return _one_each(
        (os.path.basename(p).removesuffix(".zst"), p) for h in homes() for p in rollouts(h)
    )


def codex_titles() -> dict[str, str]:
    p = HOME / ".codex/state_5.sqlite"
    if not p.exists():
        return {}
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        out = {r[0]: r[1] for r in con.execute("SELECT id, coalesce(name, title) FROM threads")}
        con.close()
        return {k: v for k, v in out.items() if v}
    except sqlite3.Error:
        return {}


def _codex_text(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(
        x.get("text", "")
        for x in content or []
        if isinstance(x, dict) and x.get("type") in ("input_text", "output_text", "text")
    )


def parse_codex(path: str, titles: dict[str, str] | None = None) -> Session | None:
    s: Session | None = None
    model = effort = None
    records: list[Usage] = []
    counts: list[Usage] = []
    prev_total = None
    cs: CodexSpans | None = None
    for d in _records(path):
        t = d.get("type")
        p = d.get("payload") or {}
        ts = _iso(d.get("timestamp"))
        if t == "session_meta" and s is None:
            native = p.get("id") or p.get("session_id")
            if not native:
                m = re.search(r"([0-9a-f]{8}-[0-9a-f-]{27})", os.path.basename(path))
                native = m.group(1) if m else os.path.basename(path)
            src = p.get("source")
            parent = None
            if isinstance(src, dict):
                kind = "subagent"
                m = re.search(r'"parent_thread_id":\s*"([^"]+)"', json.dumps(src))
                parent = f"codex:{m.group(1)}" if m else None
            elif src == "exec":
                kind = "exec"
            else:
                kind = "interactive"
            s = Session(
                sid=f"codex:{native}",
                service="codex",
                vendor="openai",
                source="codex-rollout",
                native_id=native,
                kind=kind,
                host=HOST,
                cwd=p.get("cwd"),
                parent_sid=parent,
                file=path,
                title=(titles or {}).get(native),
            )
            cs = CodexSpans(kind == "interactive")
            cs.feed(d, ts)
            continue
        if s is None or cs is None:
            continue
        cs.feed(d, ts)
        if t == "turn_context":
            model = p.get("model") or model
            cm = (p.get("collaboration_mode") or {}).get("settings") or {}
            effort = p.get("effort") or cm.get("reasoning_effort") or effort
        elif t == "token_usage_record":
            u = p.get("usage") or {}
            rid = p.get("response_id")
            if rid:
                records.append(_codex_usage(f"openai:{rid}", ts, model, effort, u))
        elif t == "event_msg" and p.get("type") == "token_count":
            info = p.get("info") or {}
            tot = info.get("total_token_usage")
            if not tot or tot == prev_total:
                continue
            last = {
                k: (tot.get(k) or 0) - ((prev_total or {}).get(k) or 0)
                for k in ("input_tokens", "cached_input_tokens", "output_tokens")
            }
            last["reasoning_output_tokens"] = (tot.get("reasoning_output_tokens") or 0) - (
                (prev_total or {}).get("reasoning_output_tokens") or 0
            )
            prev_total = tot
            counts.append(_codex_usage(f"{s.sid}:tc{len(counts)}", ts, model, effort, last))
        elif t == "response_item":
            pt = p.get("type")
            if pt == "message":
                role = p.get("role")
                if role not in ("user", "assistant"):
                    continue
                txt = _codex_text(p.get("content"))
                owner = role == "user" and s.kind == "interactive" and typed(txt)
                s.add(
                    Msg(
                        ts,
                        role,
                        "text",
                        txt,
                        model if role == "assistant" else None,
                        effort,
                        owner,
                    )
                )
            elif pt in ("function_call", "custom_tool_call", "local_shell_call"):
                args = p.get("arguments") or p.get("input") or p.get("action")
                s.add(
                    Msg(
                        ts,
                        "assistant",
                        "tool_use",
                        f"{p.get('name')} {_jdump(args)}",
                        model,
                        effort,
                    )
                )
            elif pt in ("function_call_output", "custom_tool_call_output"):
                out = p.get("output")
                if isinstance(out, dict):
                    out = out.get("content") or _jdump(out)
                s.add(Msg(ts, "tool", "tool_result", out if isinstance(out, str) else _jdump(out)))
    if s is None:
        return None
    # Newer rollouts carry one token_usage_record per response; older ones only
    # cumulative token_count events, which we difference.
    for u in records or counts:
        s.usage[u.key] = u
    if cs is not None:
        s.spans = cs.finish([u.ts for u in (records or counts) if u.ts])
    return s


def _codex_usage(key, ts, model, effort, u) -> Usage:
    inp = u.get("input_tokens") or 0
    cached = u.get("cached_input_tokens") or 0
    return Usage(
        key=key,
        ts=ts,
        model=model,
        effort=effort,
        input=max(inp - cached, 0),
        cache_read=cached,
        cache_write=u.get("cache_write_input_tokens") or 0,
        output=u.get("output_tokens") or 0,
        reasoning=u.get("reasoning_output_tokens") or 0,
    )


# ---------------------------------------------------------------- Antigravity
#
# Antigravity (the 2.0 app in ~/.gemini/antigravity and the agy CLI in
# ~/.gemini/antigravity-cli) writes one plaintext step log per conversation:
#   brain/<uuid>/.system_generated/logs/transcript_full.jsonl
# one JSON object per step: step_index, source (USER_EXPLICIT|MODEL|SYSTEM),
# type (USER_INPUT|PLANNER_RESPONSE|GENERIC|SYSTEM_MESSAGE|CHECKPOINT), status,
# created_at (UTC, whole seconds), content, and on PLANNER_RESPONSE: model,
# thinking, tool_calls [{name, args}], input_tokens (uncached), cache_read_tokens,
# output_tokens. A tool's output is a GENERIC step after the planner step that
# called it, one per call in call order; no call ids. chunks/ beside it is a
# byte-split copy of the same file. conversations/<uuid>.db holds the same steps
# as encrypted protobuf (agentsview decodes it; we don't need to).
# conversation_summaries.db (sqlite, beside brain/) has titles, workspaces and
# parent_conversation_id for subagents.

AGY_DIRS = (".gemini/antigravity", ".gemini/antigravity-cli")
AGY_REQ_RE = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.S)
AGY_TIMING_RE = re.compile(r"(?:Created|Completed) At: (\S+)\n?")
AGY_MSG_RE = re.compile(r"\[Message\] timestamp=\S+ sender=(\S+)")
AGY_SYS_RE = re.compile(r"\n<SYSTEM_MESSAGE>\n(.*)</SYSTEM_MESSAGE>", re.S)
AGY_EFFORT_RE = re.compile(r"-(minimal|low|medium|high|xhigh|max)$")
AGY_ANSWER_RE = re.compile(r"^A\d+: (.*)$", re.M)
# agy -p injects this as a user step when a headless turn calls no tool
# (agentsview #3666).
AGY_NUDGE = "You did not call any tools"


def antigravity_files() -> list[str]:
    found = []
    for base in (str(h / d) for h in homes() for d in AGY_DIRS):
        for d in glob.glob(f"{base}/brain/*/.system_generated/logs"):
            for name in ("transcript_full.jsonl", "transcript.jsonl"):
                if os.path.exists(f"{d}/{name}"):
                    found.append((os.path.basename(base) + d[len(base) :], f"{d}/{name}"))
                    break
    return _one_each(found)


_agy_meta_cache: dict[str, dict] | None = None
_agy_hist_cache: tuple[set[str], list[tuple[str, float]]] | None = None


def antigravity_meta() -> dict[str, dict]:
    """conversation id -> summary row, from every conversation_summaries.db (cached per process)."""
    global _agy_meta_cache
    if _agy_meta_cache is not None:
        return _agy_meta_cache
    out: dict[str, dict] = {}
    for root in (h / d for h in homes() for d in AGY_DIRS):
        p = root / "conversation_summaries.db"
        if not p.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            for r in con.execute(
                "SELECT conversation_id, title, workspace_uris, parent_conversation_id,"
                " agent_name, app_data_dir FROM conversation_summaries"
            ):
                d = dict(r)
                prev = out.get(d["conversation_id"])
                # The app's DB also lists CLI conversations; keep whichever row has more.
                if prev is None or sum(map(bool, d.values())) > sum(map(bool, prev.values())):
                    out[d["conversation_id"]] = d
            con.close()
        except sqlite3.Error:
            continue
    _agy_meta_cache = out
    return out


def antigravity_history() -> tuple[set[str], list[tuple[str, float]]]:
    """Prompts S typed into the agy TUI: tagged conversation ids, and (text, epoch) for
    untagged rows from older CLI builds."""
    global _agy_hist_cache
    if _agy_hist_cache is not None:
        return _agy_hist_cache
    ids: set[str] = set()
    untagged: list[tuple[str, float]] = []
    for p in (h / ".gemini/antigravity-cli/history.jsonl" for h in homes()):
        if not p.exists():
            continue
        for d in _records(str(p)):
            if d.get("type") == "slash_command":
                continue
            if d.get("conversationId"):
                ids.add(d["conversationId"])
            elif isinstance(d.get("display"), str) and isinstance(d.get("timestamp"), int | float):
                untagged.append((d["display"].strip(), d["timestamp"] / 1000))
    _agy_hist_cache = (ids, untagged)
    return _agy_hist_cache


def _agy_request(content: str) -> str:
    """The text inside <USER_REQUEST> (the harness appends metadata blocks after it)."""
    reqs = AGY_REQ_RE.findall(content or "")
    return "\n\n".join(r.strip() for r in reqs) if reqs else (content or "").strip()


def agy_strip_timing(content: str) -> tuple[str, list[str]]:
    """Drop the leading 'Created At: / Completed At:' lines of a tool step; return the
    text and the timestamps they carried."""
    stamps = []
    while m := AGY_TIMING_RE.match(content):
        stamps.append(m.group(1))
        content = content[m.end() :]
    return content, stamps


def parse_antigravity(path: str) -> Session | None:
    logs = os.path.dirname(path)
    native = os.path.basename(os.path.dirname(os.path.dirname(logs)))
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(logs))))
    cli = os.path.basename(root) == "antigravity-cli"
    recs = sorted(
        (d for d in _records(path) if d.get("type") or d.get("source")),
        key=lambda d: d.get("step_index") or 0,
    )
    if not recs:
        return None
    meta = antigravity_meta().get(native) or {}
    sid = f"antigravity:{native}"
    parent = meta.get("parent_conversation_id") or None
    if not parent and recs[0].get("type") == "SYSTEM_MESSAGE":
        # A subagent's first step is the parent's brief, sent as a [Message] from it.
        m = AGY_MSG_RE.search(recs[0].get("content") or "")
        if m and "/" not in m.group(1):
            parent = m.group(1)
    first_req = next((d for d in recs if d.get("type") == "USER_INPUT"), None)
    if parent:
        kind = "subagent"
    elif not cli:
        kind = "interactive"
    else:
        ids, untagged = antigravity_history()
        kind = "exec"
        if native in ids:
            kind = "interactive"
        elif first_req is not None:
            txt = _agy_request(first_req.get("content") or "")
            ts = _iso(first_req.get("created_at"))
            try:
                t = dt.datetime.fromisoformat((ts or "").replace("Z", "+00:00")).timestamp()
            except ValueError:
                t = None
            if t is not None and any(h == txt and abs(ht - t) <= 60 for h, ht in untagged):
                kind = "interactive"
    cwd = None
    try:
        ws = json.loads(meta.get("workspace_uris") or "[]")
        if ws and isinstance(ws[0], str) and ws[0].startswith("file://"):
            cwd = ws[0][len("file://") :]
    except ValueError:
        pass
    s = Session(
        sid=sid,
        service="antigravity-cli" if cli else "antigravity",
        vendor="google",
        source="agy-brain",
        native_id=native,
        kind=kind,
        host=HOST,
        cwd=cwd,
        title=meta.get("title") or None,
        parent_sid=f"antigravity:{parent}" if parent else None,
        file=path,
    )
    sp = AgySpans(kind == "interactive")
    model = effort = None
    cur_kind = "subagent" if parent else "start"
    turn_no = 0
    pending: list[str] = []
    for d in recs:
        t = d.get("type")
        ts = _iso(d.get("created_at"))
        c = d.get("content")
        content = c if isinstance(c, str) else ""
        idx = d.get("step_index")
        sp.feed(d, ts)
        if t == "USER_INPUT":
            txt = _agy_request(content)
            nudge = txt.startswith(AGY_NUDGE)
            owner = kind == "interactive" and not nudge and typed(txt)
            s.add(Msg(ts, "user", "text", txt, owner=owner))
            if not nudge:
                cur_kind = "S message" if owner else cur_kind
                turn_no += 1
        elif t == "SYSTEM_MESSAGE":
            bm = AGY_SYS_RE.search(content)
            body = (bm.group(1) if bm else content).strip()
            s.add(Msg(ts, "system", "text", body))
            m = AGY_MSG_RE.search(body)
            if m and parent and not s.title and m.group(1) == parent:
                # A subagent has no summary title; use the start of its brief.
                brief = body.split(" content=", 1)[-1]
                s.title = " ".join(brief.split())[:80] or None
            if m:
                cur_kind = (
                    "task notification" if "/task-" in m.group(1) else "agent/subagent message"
                )
                turn_no += 1
        elif t in ("PLANNER_RESPONSE", "CHECKPOINT"):
            if t == "PLANNER_RESPONSE":
                model = d.get("model") or model
                em = AGY_EFFORT_RE.search(model or "")
                effort = em.group(1) if em else None
            key = None
            if any(d.get(k) for k in ("input_tokens", "cache_read_tokens", "output_tokens")):
                key = f"{sid}:{idx}"
                s.usage[key] = Usage(
                    key=key,
                    ts=ts,
                    model=model,
                    effort=effort,
                    input=d.get("input_tokens") or 0,
                    cache_read=d.get("cache_read_tokens") or 0,
                    output=d.get("output_tokens") or 0,
                    turn_kind="compaction" if t == "CHECKPOINT" else cur_kind,
                    turn=turn_no,
                )
            if t == "CHECKPOINT":
                s.add(Msg(ts, "system", "text", content, model, effort, False, key))
                continue
            if d.get("thinking"):
                s.add(Msg(ts, "assistant", "thinking", d["thinking"], model, effort, False, key))
            if content:
                s.add(Msg(ts, "assistant", "text", content, model, effort, False, key))
            pending = []
            for c in d.get("tool_calls") or []:
                if isinstance(c, dict) and c.get("name"):
                    pending.append(c["name"])
                    s.add(
                        Msg(
                            ts,
                            "assistant",
                            "tool_use",
                            f"{c['name']} {_jdump(c.get('args'))}",
                            model,
                            effort,
                            False,
                            key,
                        )
                    )
        else:  # GENERIC and future tool step types: a tool's output
            name = pending.pop(0) if pending else None
            txt, _ = agy_strip_timing(content)
            if d.get("error") and d["error"] not in txt:
                txt = f"{txt}\n{d['error']}".strip()
            s.add(Msg(ts, "tool", "tool_result", txt))
            if name == "ask_question" and not parent:
                # S's picks (and typed notes) in the question widget.
                ans = AGY_ANSWER_RE.findall(txt)
                if ans:
                    s.add(Msg(ts, "user", "text", "\n".join(ans), owner=kind == "interactive"))
    s.spans = sp.finish()
    return s


# ---------------------------------------------------------------- claude.ai export


def parse_claudeai_conversations(path: str) -> Iterator[Session]:
    with open(path, encoding="utf-8") as f:
        convs = json.load(f)
    for c in convs:
        cid = c.get("uuid")
        if not cid:
            continue
        s = Session(
            sid=f"claude-ai:{cid}",
            service="claude-ai",
            vendor="anthropic",
            source="claudeai-export",
            native_id=cid,
            kind="web",
            title=c.get("name"),
            file=path,
        )
        msgs = c.get("chat_messages") or []
        for m in _current_branch_claudeai(msgs):
            ts = _iso(m.get("created_at"))
            human = m.get("sender") == "human"
            role = "user" if human else "assistant"
            blocks = m.get("content") or [{"type": "text", "text": m.get("text") or ""}]
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text":
                    s.add(Msg(ts, role, "text", b.get("text") or "", owner=human))
                elif bt == "thinking" and b.get("thinking"):
                    s.add(Msg(ts, role, "thinking", b["thinking"]))
                elif bt == "tool_use":
                    s.add(Msg(ts, role, "tool_use", f"{b.get('name')} {_jdump(b.get('input'))}"))
                elif bt == "tool_result":
                    c2 = b.get("content")
                    if isinstance(c2, list):
                        c2 = "\n".join(
                            x.get("text", "") for x in c2 if isinstance(x, dict) and x.get("text")
                        )
                    s.add(Msg(ts, "tool", "tool_result", c2 if isinstance(c2, str) else _jdump(c2)))
        yield s


def _current_branch_claudeai(msgs: list[dict]) -> list[dict]:
    """Messages on the branch ending at the most recent leaf (edits/retries make a tree)."""
    by_id = {m.get("uuid"): m for m in msgs}
    if not any(m.get("parent_message_uuid") in by_id for m in msgs):
        return msgs  # flat export: keep as given
    parents = {m.get("parent_message_uuid") for m in msgs}
    leaves = [m for m in msgs if m.get("uuid") not in parents]
    leaf = max(leaves, key=lambda m: m.get("created_at") or "")
    out, cur, seen = [], leaf, set()
    while cur is not None and cur.get("uuid") not in seen:
        seen.add(cur.get("uuid"))
        out.append(cur)
        cur = by_id.get(cur.get("parent_message_uuid"))
    return out[::-1]


def parse_duet(cloud_dir: str) -> Iterator[Session]:
    """Duet channels (S's channel messages) and the agent session transcripts."""
    d = Path(cloud_dir)
    chans = {}
    cj = d / "channels/channels.json"
    if cj.exists():
        for c in json.loads(cj.read_text()).get("claude_code_cloud", []):
            chans[c["channel_id"]] = (c.get("content") or {}).get("name")
    mj = d / "channels/messages.json"
    if mj.exists():
        by_chan: dict[str, list[dict]] = {}
        for m in json.loads(mj.read_text()).get("claude_code_cloud", []):
            by_chan.setdefault(m["channel_id"], []).append(m)
        for cid, ms in by_chan.items():
            s = Session(
                sid=f"duet:{cid}",
                service="duet",
                vendor="anthropic",
                source="claudeai-export",
                native_id=cid,
                kind="channel",
                title=chans.get(cid),
                file=str(mj),
            )
            for m in sorted(ms, key=lambda m: m.get("created_at") or ""):
                human = m.get("author_account_uuid") is not None
                if m.get("body_format") == "notice":
                    txt, kind = (m.get("notice") or {}).get("text") or "", "notice"
                else:
                    txt, kind = m.get("text") or "", "text"
                s.add(
                    Msg(
                        _iso(m.get("created_at")),
                        "user" if human else "assistant",
                        kind,
                        txt,
                        owner=human and kind == "text",
                    )
                )
            yield s
    tj = d / "channel_session_transcripts.json"
    if tj.exists():
        by_sess: dict[str, list[dict]] = {}
        for r in json.loads(tj.read_text()).get("claude_code_cloud", []):
            by_sess.setdefault(r["session_id"], []).append(r)
        for sess_id, rs in by_sess.items():
            s = Session(
                sid=f"duet-session:{sess_id}",
                service="duet-session",
                vendor="anthropic",
                source="claudeai-export",
                native_id=sess_id,
                kind="automated",
                file=str(tj),
            )
            for r in sorted(rs, key=lambda r: (r.get("created_at") or "", r.get("part") or 0)):
                ts = _iso(r.get("created_at"))
                role = r.get("role") or "?"
                for b in r.get("content") or []:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "text":
                        s.add(Msg(ts, role, "text", b.get("text") or ""))
                    elif bt == "tool_use":
                        s.add(
                            Msg(ts, role, "tool_use", f"{b.get('name')} {_jdump(b.get('input'))}")
                        )
                    elif bt == "tool_result":
                        c = b.get("content")
                        s.add(
                            Msg(ts, "tool", "tool_result", c if isinstance(c, str) else _jdump(c))
                        )
            yield s


# ---------------------------------------------------------------- ChatGPT export


def chatgpt_current_branch(conv: dict) -> list[dict]:
    """Walk mapping from current_node up to the root; return root→leaf node list."""
    mp = conv.get("mapping") or {}
    cur = conv.get("current_node")
    out, seen = [], set()
    while cur and cur in mp and cur not in seen:
        seen.add(cur)
        out.append(mp[cur])
        cur = mp[cur].get("parent")
    return out[::-1]


def parse_chatgpt_conversations(path: str) -> Iterator[Session]:
    with open(path, encoding="utf-8") as f:
        convs = json.load(f)
    for c in convs:
        cid = c.get("conversation_id") or c.get("id")
        if not cid:
            continue
        s = Session(
            sid=f"chatgpt:{cid}",
            service="chatgpt",
            vendor="openai",
            source="chatgpt-export",
            native_id=cid,
            kind="web",
            title=c.get("title"),
            file=path,
        )
        for node in chatgpt_current_branch(c):
            m = node.get("message")
            if not m:
                continue
            md = m.get("metadata") or {}
            if md.get("is_visually_hidden_from_conversation"):
                continue
            role = (m.get("author") or {}).get("role") or "?"
            ct = m.get("content") or {}
            ctype = ct.get("content_type")
            ts = _epoch(m.get("create_time")) or _epoch(c.get("create_time"))
            model = md.get("model_slug") if role == "assistant" else None
            if ctype in ("text", "multimodal_text"):
                txt = "\n".join(p for p in ct.get("parts") or [] if isinstance(p, str))
                if role == "tool":
                    s.add(Msg(ts, "tool", "tool_result", txt))
                elif role in ("user", "assistant"):
                    s.add(Msg(ts, role, "text", txt, model, owner=role == "user"))
            elif ctype == "thoughts":
                txt = "\n\n".join(
                    (x.get("summary") or "") + "\n" + (x.get("content") or "")
                    for x in ct.get("thoughts") or []
                    if isinstance(x, dict)
                )
                s.add(Msg(ts, "assistant", "thinking", txt, model))
            elif ctype == "code":
                s.add(Msg(ts, "assistant", "tool_use", ct.get("text") or "", model))
            elif ctype in ("execution_output", "tether_quote", "tether_browsing_display"):
                s.add(Msg(ts, "tool", "tool_result", ct.get("text") or ct.get("result") or ""))
        yield s


def parse_chatgpt_groups(path: str) -> Iterator[Session]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    for g in data.get("chats", []) if isinstance(data, dict) else []:
        gid = g.get("id")
        if not gid:
            continue
        s = Session(
            sid=f"chatgpt-group:{gid}",
            service="chatgpt-group",
            vendor="openai",
            source="chatgpt-export",
            native_id=gid,
            kind="group",
            title=g.get("name") or g.get("assistant_name") or None,
            file=path,
        )
        # The export labels every group message role "user", including the
        # assistant's; authorship is unknown, so none count as S's words.
        for m in sorted(g.get("messages") or [], key=lambda m: m.get("created_at") or ""):
            s.add(Msg(_iso(m.get("created_at")), "member", "text", m.get("text") or ""))
        if s.msgs and not s.title:
            s.title = s.msgs[0].text[:60]
        yield s


# ---------------------------------------------------------------- agentsview archive

AV_SERVICE = {
    "claude": ("claude-code", "anthropic"),
    "codex": ("codex", "openai"),
    "chatgpt": ("chatgpt", "openai"),
    "claude-ai": ("claude-ai", "anthropic"),
    "aider": ("aider", "other"),
    "zed": ("zed", "other"),
}


def parse_agentsview(db_path: str, skip_sids: set[str]) -> Iterator[Session]:
    """Sessions from the retired agentsview DB that no primary source covers."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    sess = con.execute(
        "SELECT id, agent, project, machine, cwd, display_name, session_name, first_message,"
        " relationship_type, parent_session_id, is_automated, file_path FROM sessions"
        " WHERE deleted_at IS NULL"
    ).fetchall()
    for r in sess:
        aid = r["id"]
        if "sync-conflict" in aid:
            continue
        service, vendor = AV_SERVICE.get(r["agent"], (r["agent"], "other"))
        native = aid.split(":", 1)[1] if ":" in aid else aid
        sid = f"{service}:{native}"
        if sid in skip_sids:
            continue
        if r["relationship_type"] == "subagent":
            kind = "subagent"
        elif r["is_automated"]:
            kind = "automated"
        elif service in ("chatgpt", "claude-ai"):
            kind = "web"
        else:
            kind = "interactive"
        parent = None
        if r["parent_session_id"]:
            pn = r["parent_session_id"]
            parent = f"{service}:{pn.split(':', 1)[1] if ':' in pn else pn}"
        s = Session(
            sid=sid,
            service=service,
            vendor=vendor,
            source="agentsview",
            native_id=native,
            kind=kind,
            host=f"agentsview:{r['machine']}",
            cwd=r["cwd"] or None,
            title=r["session_name"] or r["display_name"] or None,
            parent_sid=parent,
            file=r["file_path"],
            hint=r["project"],
        )
        for m in con.execute(
            "SELECT ordinal, role, content, thinking_text, timestamp, is_system, model, token_usage,"
            " claude_message_id, is_sidechain, has_tool_use FROM messages WHERE session_id=?"
            " ORDER BY ordinal",
            (aid,),
        ):
            ts = _iso(m["timestamp"])
            model = m["model"] or None
            key = None
            if m["token_usage"] and model and model != "<synthetic>":
                try:
                    u = json.loads(m["token_usage"])
                except ValueError:
                    u = {}
                key = (
                    f"anthropic:{m['claude_message_id']}"
                    if m["claude_message_id"]
                    else f"{sid}:av{m['ordinal']}"
                )
                s.usage[key] = Usage(
                    key=key,
                    ts=ts,
                    model=model,
                    effort=None,
                    input=u.get("input_tokens") or 0,
                    cache_read=u.get("cache_read_input_tokens") or 0,
                    cache_write=u.get("cache_creation_input_tokens") or 0,
                    output=u.get("output_tokens") or 0,
                    reasoning=u.get("reasoning_output_tokens") or 0,
                )
            role = m["role"]
            txt = m["content"] or ""
            owner = (
                role == "user"
                and not m["is_system"]
                and not m["is_sidechain"]
                and kind in ("interactive", "web")
                and typed(txt)
            )
            if m["thinking_text"]:
                s.add(Msg(ts, role, "thinking", m["thinking_text"], model, None, False, key))
            s.add(
                Msg(
                    ts,
                    role if role in ("user", "assistant") else "system",
                    "text",
                    txt,
                    model,
                    None,
                    owner,
                    key,
                )
            )
        if s.msgs:
            yield s
    con.close()
