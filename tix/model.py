"""In-memory session record and the writer that replaces it in the store."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from . import mask

if TYPE_CHECKING:
    from .leaks import Ledger

# Home directories of other hosts that hold the same tree as this one, colon-separated
# (e.g. TIX_HOME_ALIASES=/home/alice:/home/a). Paths under them count as this host's.
HOME_ALIASES = tuple(
    dict.fromkeys(
        h.rstrip("/") + "/"
        for h in os.environ.get("TIX_HOME_ALIASES", "").split(":")
        if h.strip("/")
    )
)
HOME_PREFIXES = tuple(dict.fromkeys((str(Path.home()).rstrip("/") + "/", *HOME_ALIASES)))
PATH_RE = re.compile("(?:" + "|".join(map(re.escape, HOME_PREFIXES)) + r")[^\s\"'\\<>)`;|,]+")

TOOL_RESULT_MAX = 4000
TOOL_USE_MAX = 8000

# Prefixes of "user" turns that are not S typing: injected context, agent briefs,
# harness notices. Mirrors the 2026-11-03 WIP extractor.
SKIP_PREFIX = (
    "<",
    "Caveat:",
    "[Request interrupted",
    "This session is being continued",
    "Another Claude session",
    "Base directory for this skill",
    "# AGENTS.md instructions",
    "You are ",
    "Act as ",
    "Reply with",
    "Background (from",
    "# Brief",
    "# Fix",
    "Below is",
    "Below are",
    "Answer each",
    "Produce a",
    "Write a ",
    "Read the short",
    "Quote the",
    "[Image",
    "## Page contract",
    "# Workflow",
    "[SYSTEM NOTIFICATION",
)
KEEP_LT = ("<bash-input>",)


def typed(t: str | None) -> bool:
    """True if a user-role text looks like something S typed himself."""
    t = (t or "").strip()
    if not t:
        return False
    if t.startswith(KEEP_LT):
        return True
    return not (t.startswith(SKIP_PREFIX) or re.fullmatch(r"/[\w:-]+", t))


@dataclass
class Msg:
    ts: str | None
    role: str
    kind: str
    text: str
    model: str | None = None
    effort: str | None = None
    owner: bool = False
    usage_key: str | None = None


@dataclass
class Usage:
    key: str
    ts: str | None
    model: str | None
    effort: str | None
    input: int = 0
    cache_read: int = 0
    cache_write: int = 0
    output: int = 0
    reasoning: int = 0
    turn_kind: str | None = None  # what started the turn this call belongs to (Claude Code)
    turn: int | None = None


@dataclass
class Span:
    """A timed interval in one thread (see tix/spans.py for the kinds)."""

    t0: str
    t1: str
    kind: str  # inference | tool | background | wait
    name: str | None = None  # model | tool name | what started the next turn
    ref: str | None = None  # child session id for Agent calls and their background spans
    detail: dict | None = None


@dataclass
class Session:
    sid: str
    service: str
    vendor: str
    source: str
    native_id: str
    kind: str
    host: str | None = None
    cwd: str | None = None
    title: str | None = None
    parent_sid: str | None = None
    file: str | None = None
    hint: str | None = None
    msgs: list[Msg] = field(default_factory=list)
    usage: dict[str, Usage] = field(default_factory=dict)
    paths: Counter = field(default_factory=Counter)
    spans: list[Span] = field(default_factory=list)
    # (time, hook name) where the harness kept a tool's original output over a hook's replacement
    ignored_hooks: list[tuple[str | None, str]] = field(default_factory=list)

    def add(self, m: Msg) -> None:
        if m.text is None:
            return
        if m.kind == "tool_result" and len(m.text) > TOOL_RESULT_MAX:
            m.text = m.text[:TOOL_RESULT_MAX] + "…[truncated]"
        elif m.kind == "tool_use":
            for p in PATH_RE.findall(m.text):
                self.paths[p] += 1
            if len(m.text) > TOOL_USE_MAX:
                m.text = m.text[:TOOL_USE_MAX] + "…[truncated]"
        if not m.text.strip():
            return
        self.msgs.append(m)


def write(
    con: sqlite3.Connection,
    s: Session,
    append_only: bool = False,
    leaks: Ledger | None = None,
) -> str:
    """Replace session s in the store. Returns 'new' | 'replaced' | 'kept'.

    append_only: exports are lossy snapshots; never let a shorter copy of a
    conversation overwrite a longer one already stored.
    leaks: the ledger that records what gets masked (tix/leaks.py).
    """
    row = con.execute("SELECT n_msgs FROM sessions WHERE sid=?", (s.sid,)).fetchone()
    if row and append_only and (row[0] or 0) > len(s.msgs):
        return "kept"
    if mask.enabled():
        sink = leaks.sink(s) if leaks else None
        masked = mask.texts([m.text for m in s.msgs] + [s.title or ""], sink=sink)
        for m, t in zip(s.msgs, masked, strict=False):
            m.text = t
        s.title = masked[-1] or None
        if leaks:
            leaks.hooks(s)
            leaks.commit()
    con.execute("DELETE FROM messages WHERE sid=?", (s.sid,))
    con.execute("DELETE FROM usage WHERE sid=?", (s.sid,))
    con.execute("DELETE FROM spans WHERE sid=?", (s.sid,))
    con.execute("DELETE FROM states WHERE sid=?", (s.sid,))
    tss = [m.ts for m in s.msgs if m.ts]
    if not s.title:
        first = next((m.text for m in s.msgs if m.owner), None) or next(
            (m.text for m in s.msgs if m.role == "user" and m.kind == "text"), None
        )
        s.title = " ".join(first.split())[:80] if first else None
    con.execute(
        "INSERT OR REPLACE INTO sessions(sid, service, vendor, source, native_id, parent_sid, kind,"
        " host, cwd, title, started, ended, hint, paths, file, n_msgs, project, map_how)"
        " VALUES (?,?,?,?,?,?,?,coalesce(?, (SELECT host FROM sessions WHERE sid=?)),"
        " ?,?,?,?,?,?,?,?, (SELECT project FROM sessions WHERE sid=?), (SELECT map_how FROM sessions WHERE sid=?))",
        (
            s.sid,
            s.service,
            s.vendor,
            s.source,
            s.native_id,
            s.parent_sid,
            s.kind,
            s.host,
            s.sid,
            s.cwd,
            s.title,
            min(tss) if tss else None,
            max(tss) if tss else None,
            s.hint,
            json.dumps(dict(s.paths.most_common(60))) if s.paths else None,
            s.file,
            len(s.msgs),
            s.sid,
            s.sid,
        ),
    )
    con.executemany(
        "INSERT INTO messages(sid, seq, ts, role, kind, model, effort, text, owner, usage_key)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            (s.sid, i, m.ts, m.role, m.kind, m.model, m.effort, m.text, int(m.owner), m.usage_key)
            for i, m in enumerate(s.msgs)
        ],
    )
    con.executemany(
        "INSERT INTO spans(sid, t0, t1, kind, name, ref, detail) VALUES (?,?,?,?,?,?,?)",
        [
            (
                s.sid,
                x.t0,
                x.t1,
                x.kind,
                x.name,
                x.ref,
                json.dumps(x.detail, sort_keys=True, separators=(",", ":")) if x.detail else None,
            )
            for x in sorted(s.spans, key=lambda x: (x.t0, x.t1, x.kind, x.name or "", x.ref or ""))
        ],
    )
    from .states import rebuild_session

    rebuild_session(con, s.sid)
    # A usage key already owned by another session (e.g. a resumed Claude Code
    # session that copied earlier turns) keeps its first owner.
    con.executemany(
        "INSERT OR IGNORE INTO usage(usage_key, sid, ts, model, effort, input, cache_read,"
        " cache_write, output, reasoning, turn_kind, turn) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                u.key,
                s.sid,
                u.ts,
                u.model,
                u.effort,
                u.input,
                u.cache_read,
                u.cache_write,
                u.output,
                u.reasoning,
                u.turn_kind,
                u.turn,
            )
            for u in s.usage.values()
        ],
    )
    return "replaced" if row else "new"
