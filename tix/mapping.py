"""Session → org project mapping, reusing ~/org/tools/activity.py's Mapper.

Recomputed on every ingest (cheap) because project notes change.
"""

from __future__ import annotations

import datetime as dt
import glob
import importlib.util
import json
import os
import re
import sqlite3
from collections import Counter
from pathlib import Path

VAULT = Path(os.environ.get("TIX_VAULT", Path.home() / "org"))


def _load_activity():
    spec = importlib.util.spec_from_file_location("org_activity", VAULT / "tools/activity.py")
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {VAULT}/tools/activity.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    orig = mod.parse_frontmatter

    def parse_frontmatter(text):
        # activity.py only reads indented "  - x" list items; many notes use "- x".
        m = re.match(r"---\n(.*?)\n---", text, re.DOTALL)
        if m:
            body = re.sub(r"(?m)^- ", "  - ", m.group(1))
            text = "---\n" + body + "\n---" + text[m.end() :]
        return orig(text)

    setattr(mod, "parse_frontmatter", parse_frontmatter)  # noqa: B010
    return mod


def _projects(A):
    projects, _ = A.load_projects(str(VAULT))
    claimed = {A.norm(r) for p in projects.values() for r in p["repos"]}
    for p in sorted(glob.glob(f"{VAULT}/archive/*.md")):
        b = os.path.basename(p)[:-3]
        if b in projects or b.endswith("-handoff"):
            continue
        with open(p, encoding="utf-8", errors="replace") as f:
            fm = A.parse_frontmatter(f.read())
        tags = fm.get("tags") or []
        if "project" not in (tags if isinstance(tags, list) else [tags]):
            continue
        repos = fm.get("repos") or []
        if isinstance(repos, str):
            repos = [repos]
        projects[b] = {
            "slug": b,
            "status": str(fm.get("status", "?")),
            "repos": [r for r in repos if A.norm(r) not in claimed],
        }
    return projects


def remap(con: sqlite3.Connection, recent_days: int | None = None) -> Counter:
    """Recompute project mapping. recent_days: only sessions unmapped or active in that window (fast path)."""
    A = _load_activity()
    projects = _projects(A)
    checkouts = {}
    for sl, p in projects.items():
        for r in p["repos"]:
            d = A.resolve_checkout(r)
            if d:
                checkouts[d] = sl
    mapper = A.Mapper(projects, checkouts, str(VAULT))
    names = {k: v for k, v in mapper.alias_all.items() if len(k) >= 5}
    name_re = re.compile(
        r"(?<![\w-])("
        + "|".join(sorted((re.escape(n) for n in names), key=len, reverse=True))
        + r")(?![\w-])",
        re.I,
    )

    def mentioned(sid: str) -> str | None:
        cnt = Counter()
        for (t,) in con.execute("SELECT text FROM messages WHERE sid=? AND +owner=1", (sid,)):
            for m in name_re.findall(t or ""):
                cnt[names[A.norm(m)]] += 1
        if not cnt:
            return None
        top = cnt.most_common(2)
        if len(top) == 1 or top[0][1] >= 2 * top[1][1]:
            return top[0][0]
        return None

    stats: Counter = Counter()
    q = "SELECT sid, cwd, paths, hint FROM sessions"
    args: tuple = ()
    if recent_days is not None:
        cut = (dt.datetime.now(dt.UTC) - dt.timedelta(days=recent_days)).strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        q += " WHERE map_how IS NULL OR ended >= ?"
        args = (cut,)
    rows = con.execute(q, args).fetchall()
    updates = []
    for sid, cwd, paths, hint in rows:
        cwd = (cwd or "").replace("/home/claude/", "/home/s/")
        how, slug = mapper.map({"cwd": cwd, "paths": Counter(json.loads(paths or "{}"))})
        if slug is None and hint:
            h = A.norm(hint)
            if h in mapper.alias_all:
                how, slug = "hint", mapper.alias_all[h]
        if slug is None:
            sl = mentioned(sid)
            if sl:
                how, slug = "text", sl
            elif how == "org":
                slug = "org"
        stats[how] += 1
        updates.append((slug, how, sid))
    con.executemany("UPDATE sessions SET project=?, map_how=? WHERE sid=?", updates)
    # Subagents inherit their parent's project when they have none of their own.
    con.execute(
        "UPDATE sessions SET project=(SELECT p.project FROM sessions p WHERE p.sid=sessions.parent_sid),"
        " map_how='parent' WHERE project IS NULL AND parent_sid IS NOT NULL"
        " AND EXISTS (SELECT 1 FROM sessions p WHERE p.sid=sessions.parent_sid AND p.project IS NOT NULL)"
    )
    return stats
