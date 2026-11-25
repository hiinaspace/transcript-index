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
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit

from .model import Msg, Session, Usage, typed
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


def claude_code_files() -> list[str]:
    base = str(HOME / ".claude/projects")
    # Subagents live in <sid>/subagents/agent-*.jsonl; Workflow agents one level
    # deeper in <sid>/subagents/workflows/wf_*/agent-*.jsonl (journal.jsonl is not a transcript).
    return glob.glob(f"{base}/*/*.jsonl") + glob.glob(
        f"{base}/*/*/subagents/**/agent-*.jsonl", recursive=True
    )


MIDTURN = "The user sent a new message while you were working:\n"
MIDTURN_END = "\n\nThis is how Claude Code surfaces"
ASKED = ("Your questions have been answered:", "User has answered your questions:")
ASK_RE = re.compile(r'"((?:[^"\\]|\\.)*)"="((?:[^"\\]|\\.)*)"')

INTERACTIVE_ENTRYPOINTS = {"cli", "claude-desktop", "claude-vscode", "claude-jetbrains", "remote"}


def parse_claude_code(path: str) -> Session | None:
    is_sub = "/subagents/" in path
    sid_native = os.path.basename(path)[: -len(".jsonl")]
    entry: set[str] = set()
    s: Session | None = None
    title = None
    usage: dict[str, Usage] = {}
    cur_kind: str | None = "subagent" if is_sub else "start"
    turn_no = 0
    for d in _records(path):
        t = d.get("type")
        if t in ("custom-title", "ai-title"):
            title = d.get("customTitle") or d.get("aiTitle") or title
            continue
        if t == "summary" and d.get("summary"):
            title = title or d["summary"]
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
    if s is None:
        return None
    if not is_sub and entry and not (entry & INTERACTIVE_ENTRYPOINTS):
        s.kind = "sdk"  # claude -p / Agent SDK runs: the "user" is a program
        for m in s.msgs:
            m.owner = False
    s.title = title
    s.usage = usage
    return s


# ---------------------------------------------------------------- Codex


def codex_files() -> list[str]:
    base = str(HOME / ".codex")
    return [
        p
        for p in glob.glob(f"{base}/sessions/*/*/*/*") + glob.glob(f"{base}/archived_sessions/*")
        if p.endswith((".jsonl", ".jsonl.zst"))
    ]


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
            continue
        if s is None:
            continue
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


def _chatgpt_cited_links(text: str, metadata: dict) -> str:
    """Preserve citation URLs attached to the rendered answer in a ZIP export."""
    links: dict[str, str] = {}
    link_fields = {
        "grouped_webpages": "items",
        "grouped_webpages_model_predicted_fallback": "items",
        "nav_list": "items",
        "sources_footnote": "sources",
    }
    for reference in metadata.get("content_references") or []:
        if not isinstance(reference, dict):
            continue
        field = link_fields.get(reference.get("type"))
        if not field:
            continue
        for item in reference.get(field) or []:
            if not isinstance(item, dict):
                continue
            url = item.get("url")
            if not isinstance(url, str) or any(c.isspace() for c in url) or url in text:
                continue
            try:
                parsed = urlsplit(url)
                if (
                    parsed.scheme not in ("https", "http")
                    or not parsed.hostname
                    or parsed.username is not None
                ):
                    continue
            except ValueError:
                continue
            label = item.get("title") or item.get("attribution")
            if not links.get(url):
                links[url] = " ".join(label.split()) if isinstance(label, str) else ""
    if not links:
        return text
    lines = [f"- {label} — {url}" if label else f"- {url}" for url, label in links.items()]
    return text + "\n\nLinks:\n" + "\n".join(lines)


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
                    if role == "assistant":
                        txt = _chatgpt_cited_links(txt, md)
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
