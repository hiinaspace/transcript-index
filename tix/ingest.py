"""Idempotent ingest of all sources into the store.

Live logs (Claude Code, Codex, Antigravity) are re-parsed only when a file's size/mtime
changes, and each re-parse replaces that session. Exports replace a
conversation only if the new copy is at least as long (append-only).
The agentsview archive runs last and only fills sessions no other source has.
"""

from __future__ import annotations

import datetime as dt
import glob
import os
import sqlite3
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from . import sources as S
from .hosts import Origins
from .leaks import open_for
from .mapping import remap
from .model import write

RAW = Path(os.environ.get("TIX_RAW", Path.home() / "code/transcript-index/data/raw"))


def _changed(con, path: str) -> tuple[bool, int, float]:
    st = os.stat(path)
    r = con.execute("SELECT size, mtime FROM files WHERE path=?", (path,)).fetchone()
    return (r is None or r[0] != st.st_size or r[1] != st.st_mtime), st.st_size, st.st_mtime


def _mark(con, path, size, mtime, source):
    con.execute(
        "INSERT OR REPLACE INTO files VALUES (?,?,?,?,?)",
        (path, size, mtime, source, dt.datetime.now(dt.UTC).isoformat(timespec="seconds")),
    )


def _log(*a):
    print(*a, file=sys.stderr, flush=True)


def _parse_cc(p):
    return S.parse_claude_code(p)


def _parse_codex(p):
    return S.parse_codex(p)


def _parse_agy(p):
    return S.parse_antigravity(p)


def _live(con, name, files, parser, source, workers, titles=None, origins=None, leaks=None):
    todo = []
    for p in files:
        try:
            ch, size, mtime = _changed(con, p)
        except OSError:
            continue
        if ch:
            todo.append((p, size, mtime))
    _log(f"{name}: {len(todo)} of {len(files)} files changed")
    c: Counter = Counter()
    with ProcessPoolExecutor(workers) as ex:
        for i, ((p, size, mtime), s) in enumerate(
            zip(todo, ex.map(parser, [t[0] for t in todo], chunksize=4), strict=True)
        ):
            if s is not None:
                if titles and not s.title:
                    s.title = titles.get(s.native_id)
                if origins is not None:
                    s.host = origins.host(p)
                c[write(con, s, leaks=leaks)] += 1
            _mark(con, p, size, mtime, source)
            if i % 200 == 199:
                con.commit()
                _log(f"  {name}: {i + 1}/{len(todo)}")
    con.commit()
    return c


def export_files() -> dict[str, list[str]]:
    """Export files under data/raw, oldest export first (so newer copies win ties)."""
    return {
        "claudeai": sorted(glob.glob(f"{RAW}/claudeai-*/*/conversations.json")),
        "duet": sorted(glob.glob(f"{RAW}/claudeai-*/*/claude_code_cloud")),
        "chatgpt": sorted(glob.glob(f"{RAW}/chatgpt-*/conversations*.json")),
        "chatgpt_groups": sorted(glob.glob(f"{RAW}/chatgpt-*/group_chats.json")),
        "agentsview": sorted(glob.glob(f"{RAW}/agentsview/sessions.db")),
    }


def _export(con, name, paths, parser, force, leaks=None):
    c: Counter = Counter()
    for p in paths:
        ch, size, mtime = _changed(con, p)
        if not ch and not force:
            continue
        for s in parser(p):
            c[write(con, s, append_only=True, leaks=leaks)] += 1
        _mark(con, p, size, mtime, "export")
        con.commit()
    _log(f"{name}: {dict(c) or 'unchanged'}")
    return c


def run(
    con: sqlite3.Connection,
    only: set[str] | None = None,
    force: bool = False,
    workers=6,
    quick: bool = False,
    respan: bool = False,
):
    leaks = open_for(con)
    try:
        _run(con, leaks, only, force, workers, quick, respan)
    finally:
        # Also when a later step failed: what was found before it is already in the ledger.
        if leaks:
            leaks.deliver(_log)


def _run(con, leaks, only, force, workers, quick, respan):
    want = lambda k: only is None or k in only  # noqa: E731
    if force:
        con.execute("DELETE FROM files")
    elif respan:
        # Spans come from raw records: force a re-parse of the live logs only.
        con.execute("DELETE FROM files WHERE source IN ('cc-jsonl', 'codex-rollout', 'agy-brain')")
        only = only or {"claude-code", "codex", "antigravity"}
    ex = export_files() if only != {"quota"} else {}
    origins = Origins()
    if want("claude-code"):
        _log(
            _live(
                con,
                "claude-code",
                S.claude_code_files(),
                _parse_cc,
                "cc-jsonl",
                workers,
                origins=origins,
                leaks=leaks,
            )
        )
    if want("codex"):
        titles = S.codex_titles()
        _log(
            _live(
                con,
                "codex",
                S.codex_files(),
                _parse_codex,
                "codex-rollout",
                workers,
                titles,
                origins,
                leaks,
            )
        )
    if want("antigravity"):
        files = S.antigravity_files()
        _log(
            _live(
                con,
                "antigravity",
                files,
                _parse_agy,
                "agy-brain",
                workers,
                origins=origins,
                leaks=leaks,
            )
        )
    if want("claude-ai"):
        _export(con, "claude-ai", ex["claudeai"], S.parse_claudeai_conversations, force, leaks)
        for d in ex["duet"]:
            # Directory source: key the files table on its messages.json.
            key = os.path.join(d, "channels/messages.json")
            ch, size, mtime = _changed(con, key)
            if ch or force:
                c = Counter(write(con, s, append_only=True, leaks=leaks) for s in S.parse_duet(d))
                _mark(con, key, size, mtime, "export")
                con.commit()
                _log(f"duet: {dict(c)}")
    if want("chatgpt"):
        _export(con, "chatgpt", ex["chatgpt"], S.parse_chatgpt_conversations, force, leaks)
        _export(con, "chatgpt-groups", ex["chatgpt_groups"], S.parse_chatgpt_groups, force, leaks)
    if want("agentsview"):
        for p in ex["agentsview"]:
            ch, size, mtime = _changed(con, p)
            if not ch and not force:
                _log("agentsview: unchanged")
                continue
            con.execute(
                "DELETE FROM usage WHERE sid IN (SELECT sid FROM sessions WHERE source='agentsview')"
            )
            con.execute(
                "DELETE FROM spans WHERE sid IN (SELECT sid FROM sessions WHERE source='agentsview')"
            )
            con.execute(
                "DELETE FROM states WHERE sid IN (SELECT sid FROM sessions WHERE source='agentsview')"
            )
            con.execute(
                "DELETE FROM messages WHERE sid IN (SELECT sid FROM sessions WHERE source='agentsview')"
            )
            con.execute("DELETE FROM sessions WHERE source='agentsview'")
            have = {r[0] for r in con.execute("SELECT sid FROM sessions")}
            c = Counter()
            for i, s in enumerate(S.parse_agentsview(p, have)):
                # Its sessions' logs are gone, but Syncthing remembers who made them.
                if s.file and (h := origins.recorded(s.file)):
                    s.host = h
                c[write(con, s, leaks=leaks)] += 1
                if i % 200 == 199:
                    con.commit()
            _mark(con, p, size, mtime, "agentsview")
            con.commit()
            _log(f"agentsview: {dict(c)}")
    if want("quota"):
        from .quota import ingest_history

        _log(f"quota: {ingest_history(con)} new readings")
    if only != {"quota"}:
        _log("mapping:", dict(remap(con, 3 if quick else None)))
    con.commit()
