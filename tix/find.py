"""Text queries over the store as plain dicts, shared by the CLI and the server.

A server passes `clean` (tix/mask.py), which sees each whole message before anything is cut from it:
a clipped or highlighted key no longer looks like one.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable

from .query import BadRequest

HEADLESS = "coalesce(s.kind, '') NOT IN ('subagent', 'exec', 'sdk', 'automated')"
TEXT_KINDS = "('text', 'thinking', 'notice')"


_STOP = frozenset(
    [
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "if",
        "of",
        "in",
        "on",
        "at",
        "to",
        "for",
        "from",
        "by",
        "with",
        "about",
        "as",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "it",
        "its",
        "this",
        "that",
        "i",
        "you",
        "we",
        "they",
        "my",
        "your",
        "our",
        "there",
        "here",
        "some",
        "so",
        "not",
        "do",
        "does",
        "did",
        "have",
        "has",
        "had",
        "will",
        "would",
        "can",
        "could",
        "should",
        "think",
        "also",
        "just",
        "like",
        "which",
        "what",
        "when",
        "where",
        "who",
        "how",
        "than",
        "then",
        "other",
        "another",
        "earlier",
        "previous",
        "thread",
        "session",
    ]
)
MODES = ("any-word", "all-words", "phrase", "raw")


def _tokens(q: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"\w+", q.lower())))


def _match(q: str, mode: str) -> str:
    """FTS5 MATCH string for a mode.

    Default is any-word, bm25 order. A backtest on 115 real queries (org reports/agent-retrieval)
    found the right session in the top 10 for 29% with phrase-only and 83% with any-word; a tiered
    phrase > all-words > any-word ladder tied at 10 and lost at 1 (38% vs 43%).
    """
    if mode == "raw":
        return q
    toks = _tokens(q)
    quoted = lambda ts: ['"' + t + '"' for t in ts]  # noqa: E731
    if mode == "phrase" or not toks:
        return '"' + q.replace('"', '""') + '"'
    if mode == "all-words":
        return " ".join(quoted(toks))
    return " OR ".join(quoted([t for t in toks if t not in _STOP] or toks))


def search_sessions(con, q: str, mode: str, where: list[str], args: list, scan: int) -> list[dict]:
    """Best message per session in bm25 order. Each hit carries `seq` so `tix context` can open it."""
    per: dict[str, dict] = {}
    sql = (
        "SELECT m.sid, m.seq, s.service, s.title, s.project, m.ts, m.role, m.kind, m.owner,"
        " snippet(fts, 0, '«', '»', '…', 14) AS snip"
        " FROM fts JOIN messages m ON m.id = fts.rowid JOIN sessions s ON s.sid = m.sid"
        f" WHERE {' AND '.join(['fts MATCH ?', *where])} ORDER BY rank LIMIT ?"
    )
    for r in con.execute(sql, [_match(q, mode), *args, scan]):
        d = per.get(r["sid"])
        if d is None:
            per[r["sid"]] = {"r": r, "hits": 1, "match": mode}
        else:
            d["hits"] += 1
    return list(per.values())


def title_matches(con, q: str, swhere: list[str], sargs: list, skip: set, n: int = 3) -> list:
    """Sessions whose title contains the query as a contiguous phrase. Titles are not in the FTS
    table; these are listed after the ranked hits and never displace one."""
    phrase = " ".join(q.lower().split())
    if not re.search(r"\w", phrase):
        return []
    esc = phrase.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = con.execute(
        "SELECT s.sid, s.service, s.title, s.project, s.started FROM sessions s"
        f" WHERE {' AND '.join(["lower(s.title) LIKE ? ESCAPE '\\'", *swhere])}"
        " ORDER BY s.started DESC LIMIT ?",
        [f"%{esc}%", *sargs, n + len(skip)],
    )
    return [r for r in rows if r["sid"] not in skip][:n]


def _excerpt(text: str, q: str, words: int = 14) -> str:
    """A stand-in for FTS5 snippet() over text that differs from the indexed one."""
    want = set(_tokens(q))
    parts = text.split()
    hit = [i for i, w in enumerate(parts) if want & set(_tokens(w))]
    a = max(0, (hit[0] if hit else 0) - 4)
    out = [f"«{w}»" if i in hit else w for i, w in enumerate(parts)][a : a + words]
    return ("…" if a else "") + " ".join(out) + ("…" if a + words < len(parts) else "")


def _clean_snippets(con, hits: list[dict], q: str, clean: Callable) -> None:
    get = "SELECT text FROM messages WHERE sid = ? AND seq = ?"
    old = [con.execute(get, (h["sid"], h["seq"])).fetchone()[0] or "" for h in hits]
    for h, a, b in zip(hits, old, clean(old), strict=True):
        if a != b:
            h["snip"] = _excerpt(b, q)


def _session_where(service=None, project=None) -> tuple[list[str], list]:
    where, args = [], []
    if service:
        names = service.split(",") if isinstance(service, str) else list(service)
        where.append(f"s.service IN ({','.join('?' * len(names))})")
        args += names
    if project:
        where.append("s.project = ?")
        args.append(project)
    return where, args


def search(
    con: sqlite3.Connection,
    q: str,
    mode: str = "any-word",
    service=None,
    project: str | None = None,
    owner: bool = False,
    tools: bool = True,
    since: str | None = None,
    n: int = 20,
    scan: int = 2000,
    clean: Callable | None = None,
) -> dict:
    swhere, sargs = _session_where(service, project)
    where, args = [], []
    if owner:
        where.append("m.owner = 1")
    if not tools:
        where.append(f"m.kind IN {TEXT_KINDS}")
    if since:
        where.append("m.ts >= ?")
        args.append(since)
    try:
        found = search_sessions(con, q, mode, swhere + where, sargs + args, scan)
    except sqlite3.OperationalError as e:
        raise BadRequest(f"search: {e}") from None
    shown = [{**dict(d["r"]), "hits": d["hits"], "match": d["match"]} for d in found[:n]]
    if clean:
        _clean_snippets(con, shown, q, clean)
    # A title says nothing about message-level filters, so skip titles when one is active.
    titles = (
        title_matches(con, q, swhere, sargs, {d["sid"] for d in shown})
        if mode in ("any-word", "all-words") and not where
        else []
    )
    return {"total": len(found), "hits": shown, "titles": [dict(r) for r in titles]}


def recent(con, project=None, service=None, since=None, before=None, n: int = 20) -> dict:
    where, args = _session_where(service, project)
    where.append(HEADLESS)
    for col, v in (("s.started >= ?", since), ("s.started < ?", before)):
        if v:
            where.append(col)
            args.append(v)
    rows = con.execute(
        "SELECT sid, service, project, title, started, ended, n_msgs FROM sessions s"
        f" WHERE {' AND '.join(where)} ORDER BY started DESC LIMIT ?",
        [*args, n],
    )
    return {"sessions": [dict(r) for r in rows]}


def _meta(con, sid: str) -> dict:
    s = con.execute(
        "SELECT sid, service, title, project, host, started, ended, n_msgs, parent_sid"
        " FROM sessions WHERE sid = ?",
        (sid,),
    ).fetchone()
    if s is None:
        raise BadRequest(f"no session {sid!r}")
    return dict(s)


def _clip(rows, chars: int, clean: Callable | None) -> list[dict]:
    out = []
    full = [r["text"] or "" for r in rows]
    for r, text in zip(map(dict, rows), clean(full) if clean else full, strict=True):
        out.append({**r, "text": text[:chars], "more_chars": max(0, len(text) - chars)})
    return out


def context(con, sid: str, seq: int, before=3, after=3, tools=True, chars=1500, clean=None) -> dict:
    """The exchange around one message: what a search hit points at."""
    meta = _meta(con, sid)
    where, args = "sid = ? AND seq BETWEEN ? AND ?", [sid, seq - before, seq + after]
    if not tools:
        where += f" AND (kind IN {TEXT_KINDS} OR seq = ?)"
        args.append(seq)
    rows = con.execute(
        f"SELECT seq, ts, role, kind, owner, text FROM messages WHERE {where} ORDER BY seq", args
    ).fetchall()
    if not any(r["seq"] == seq for r in rows):
        raise BadRequest(f"session {sid!r} has no message {seq}")
    return {"session": meta, "messages": _clip(rows, chars, clean)}


def page(
    con, sid: str, start: int = 0, limit: int = 60, tools=True, back=False, chars=20000, clean=None
) -> dict:
    """Up to `limit` messages from seq `start` on (or, with back, the ones just before it)."""
    meta = _meta(con, sid)
    keep = "" if tools else f" AND kind IN {TEXT_KINDS}"
    cmp, order = ("<", "DESC") if back else (">=", "ASC")
    rows = con.execute(
        "SELECT seq, ts, role, kind, owner, text FROM messages"
        f" WHERE sid = ? AND seq {cmp} ?{keep} ORDER BY seq {order} LIMIT ?",
        (sid, start, limit),
    ).fetchall()
    rows = sorted(rows, key=lambda r: r["seq"])
    lo, hi = (rows[0]["seq"], rows[-1]["seq"]) if rows else (start, start - 1)
    more = f"SELECT EXISTS(SELECT 1 FROM messages WHERE sid = ? AND seq {{}} ?{keep})"
    return {
        "session": meta,
        "messages": _clip(rows, chars, clean),
        "earlier": bool(con.execute(more.format("<"), (sid, lo)).fetchone()[0]),
        "later": bool(con.execute(more.format(">"), (sid, hi)).fetchone()[0]),
    }


def coverage(con) -> dict:
    """Newest message per service, so an empty result is not read as "never happened"."""
    rows = con.execute("SELECT service, max(ended) FROM sessions GROUP BY service")
    projects = con.execute(
        "SELECT DISTINCT project FROM sessions WHERE project IS NOT NULL ORDER BY project"
    )
    return {
        "through": {r[0]: (r[1] or "")[:16] for r in rows},
        "projects": [r[0] for r in projects],
    }


def plain(text: str) -> str:
    """Terminal-safe: control characters (other than newline and tab) shown as \\xNN."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f\x9b]", lambda m: f"\\x{ord(m.group()):02x}", text or "")
