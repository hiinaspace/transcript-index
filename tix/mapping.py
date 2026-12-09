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

from .model import HOME_ALIASES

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


def canon(path: str, home: str | None = None) -> str:
    """Rewrite another host's home prefix to this host's, so one rule set covers every host."""
    home = (home or str(Path.home())).rstrip("/") + "/"
    for h in HOME_ALIASES:
        if path.startswith(h):
            return home + path[len(h) :]
    return path


def worktree_parents(code_dir: str) -> dict[str, str]:
    """{worktree dir name: main repo dir name} for linked git worktrees directly under code_dir."""
    out = {}
    try:
        names = os.listdir(code_dir)
    except OSError:
        return out
    for n in names:
        g = os.path.join(code_dir, n, ".git")
        if not os.path.isfile(g):
            continue
        try:
            with open(g, encoding="utf-8", errors="replace") as f:
                m = re.match(r"gitdir: (.+)/\.git/worktrees/", f.read())
        except OSError:
            continue
        if m:
            out[n] = os.path.basename(m.group(1))
    return out


def dir_project(name: str, alias_all: dict, norm, parents: dict[str, str]) -> str | None:
    """Project for a checkout-like directory name: exact alias, its worktree parent, or the
    longest alias (4+ chars) it extends with a dash ("prim-gw" -> the project owning "prim")."""
    seen = set()
    while name and name not in seen:
        seen.add(name)
        n = norm(name)
        if n in alias_all:
            return alias_all[n]
        best = None
        for k, v in alias_all.items():
            if len(k) >= 4 and n.startswith(k + "-") and (best is None or len(k) > len(best[0])):
                best = (k, v)
        if best:
            return best[1]
        name = parents.get(name, "")
    return None


def report_links(vault: Path, slugs) -> dict[str, str]:
    """{report slug: project} from project notes that link to reports/<slug>."""
    votes: dict[str, Counter] = {}
    for sl in slugs:
        for p in [vault / "projects" / f"{sl}.md", *sorted((vault / "projects" / sl).glob("*.md"))]:
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for r in set(re.findall(r"reports/([A-Za-z0-9_.-]+)", text)):
                votes.setdefault(r.removesuffix(".md"), Counter())[sl] += 1
    return {r: c.most_common(1)[0][0] for r, c in votes.items() if len(c) == 1}


def path_votes(paths, vault: str, code_dirs, alias_all, norm, parents, reports, ideas) -> dict:
    """Evidence the vault Mapper does not use: worktrees and dash-suffixed checkouts, report
    folders, idea notes. Returns {how: Counter(slug -> touches)}."""
    out = {"worktree": Counter(), "report": Counter(), "idea": Counter()}
    for path, n in paths.items():
        for cd in code_dirs:
            if path.startswith(cd + "/"):
                sl = dir_project(path[len(cd) + 1 :].split("/", 1)[0], alias_all, norm, parents)
                if sl:
                    out["worktree"][sl] += n
                break
        m = re.match(re.escape(vault) + r"/(reports|ideas)/([A-Za-z0-9_.-]+)", path)
        if not m:
            continue
        name = m.group(2).removesuffix(".md")
        if m.group(1) == "ideas":
            if name in ideas:
                out["idea"][name] += n
        else:
            sl = reports.get(name) or dir_project(name, alias_all, norm, {})
            if sl:
                out["report"][sl] += n
    return out


def remap(con: sqlite3.Connection, recent_days: int | None = None, dry: bool = False):
    """Recompute project mapping. recent_days: only sessions unmapped or active in that window (fast path).

    dry: change nothing and return [(sid, old_project, old_how, new_project, new_how)] for rows that differ.
    """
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

    vault = str(VAULT).rstrip("/")
    home = str(Path.home())
    code_dirs = [f"{home}/code"]
    parents = worktree_parents(code_dirs[0])
    reports = report_links(VAULT, projects)
    ideas = {os.path.basename(p)[:-3] for p in glob.glob(f"{VAULT}/ideas/*.md")}
    short = {k: v for k, v in mapper.alias_all.items() if len(k) == 4}
    title_re = (
        re.compile(r"(?<![\w-])(" + "|".join(re.escape(k) for k in short) + r")(?![\w])", re.I)
        if short
        else None
    )

    def mentioned(sid: str, title: str | None) -> str | None:
        cnt = Counter()
        # The title is the densest statement of what a session is about: weigh it like three mentions,
        # and let 4-letter aliases ("prim") count there, where they are too noisy in running text.
        for m in name_re.findall(title or ""):
            cnt[names[A.norm(m)]] += 3
        if title_re:
            for m in title_re.findall(title or ""):
                cnt[short[A.norm(m)]] += 3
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
    q = "SELECT sid, cwd, paths, hint, title, project, map_how FROM sessions"
    args: tuple = ()
    if recent_days is not None:
        cut = (dt.datetime.now(dt.UTC) - dt.timedelta(days=recent_days)).strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        q += " WHERE map_how IS NULL OR ended >= ?"
        args = (cut,)
    rows = con.execute(q, args).fetchall()
    updates = []
    changes = []
    for sid, cwd, paths, hint, title, old_slug, old_how in rows:
        cwd = canon(cwd or "")
        touched = Counter()
        for k, v in json.loads(paths or "{}").items():
            touched[canon(k)] += v
        how, slug = mapper.map({"cwd": cwd, "paths": touched})
        if slug is None and how != "denied":
            # A session started inside a worktree or a dash-suffixed checkout.
            for cd in code_dirs:
                if cwd.startswith(cd + "/"):
                    sl = dir_project(
                        cwd[len(cd) + 1 :].split("/", 1)[0], mapper.alias_all, A.norm, parents
                    )
                    if sl:
                        how, slug = "worktree", sl
            if slug is None:
                votes = path_votes(
                    touched, vault, code_dirs, mapper.alias_all, A.norm, parents, reports, ideas
                )
                for h in ("worktree", "report", "idea"):
                    if votes[h]:
                        how, slug = h, votes[h].most_common(1)[0][0]
                        break
        if slug is None and hint:
            h = A.norm(hint)
            if h in mapper.alias_all:
                how, slug = "hint", mapper.alias_all[h]
        if slug is None:
            # Titles count only for sessions started in the vault (S's dispatch surface). Elsewhere a
            # "title" is often the first line of a headless prompt that names projects as examples.
            sl = mentioned(sid, title if how == "org" else None)
            if sl:
                how, slug = "text", sl
            elif how == "org":
                # Vault upkeep touches vault files. A vault session that touched no files is about no project.
                if any(k.startswith(vault + "/") for k in touched):
                    slug = "org"
                else:
                    how = "nopath"
        stats[how] += 1
        updates.append((slug, how, sid))
        if (slug, how) != (old_slug, old_how):
            changes.append((sid, old_slug, old_how, slug, how))
    if dry:
        return changes
    con.executemany("UPDATE sessions SET project=?, map_how=? WHERE sid=?", updates)
    # Subagents inherit their parent's project when they have none of their own.
    con.execute(
        "UPDATE sessions SET project=(SELECT p.project FROM sessions p WHERE p.sid=sessions.parent_sid),"
        " map_how='parent' WHERE project IS NULL AND parent_sid IS NOT NULL"
        " AND EXISTS (SELECT 1 FROM sessions p WHERE p.sid=sessions.parent_sid AND p.project IS NOT NULL)"
    )
    return stats
