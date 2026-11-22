"""Queries behind `tix serve`: level-of-detail views of the `states` table.

Everything here takes a read-only connection and validated, bound parameters; nothing
builds SQL from client text. Definitions match tix/gantt.py:
- active states: inference, tool, wait_background.
- wall hours of a set of threads: length of the union of their active intervals.
- agent-hours: sum over threads of their active seconds.
- waiting on S longer than `long_wait` is `park`, shorter is `wait_s` (split at query time).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict

from . import util

ACTIVE = frozenset({"inference", "tool", "wait_background"})
# State vocabulary of responses (index order). `gap` is never sent: it is the absence of a bar.
VOCAB = [
    "inference",
    "tool",
    "subagent",
    "wait_background",
    "wait_s",
    "park",
    "wait_other",
    "harness",
]
VI = {s: i for i, s in enumerate(VOCAB)}
NO_PROJECT = "(no project)"
BRIEF_MIN_ACTIVE_S = 120
RAW_MAX_RECTS = 3000  # raw states are sent only up to this many; above it rows are binned
RAW_MAX_S_PER_PX = 30.0  # ...and only when a pixel covers at most this many seconds
RECT_BUDGET = 6000  # hard ceiling on rectangles per response (binned mode shrinks to fit)

# `s.state` classified for a given :long (seconds): waiting on S splits into wait_s / park.
KIND_SQL = (
    "CASE s.state WHEN 'wait_s' THEN CASE WHEN s.wlen > :long THEN 'park' ELSE 'wait_s' END"
    " ELSE s.state END"
)

# Which index to drive the time-overlap scan from: whichever end of the table is nearer.
INDEX_T0, INDEX_T1 = "states_t0", "states_t1"


class BadRequest(Exception):
    """A client error; the message is safe to show."""


def have_states(con: sqlite3.Connection) -> bool:
    return bool(
        con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='states'").fetchone()
    )


def _index_for(con: sqlite3.Connection, lo: float, hi: float) -> str:
    mn = con.execute("SELECT min(t0) FROM states").fetchone()[0]
    mx = con.execute("SELECT max(t1) FROM states").fetchone()[0]
    if mn is None or mx is None:
        return INDEX_T0
    # rows with t0 < hi sit before hi; rows with t1 > lo sit after lo. Scan the smaller side.
    return INDEX_T0 if (hi - mn) <= (mx - lo) else INDEX_T1


# ---------------------------------------------------------------- threads and filters


def window_threads(con: sqlite3.Connection, lo: float, hi: float) -> dict[str, dict]:
    """Threads (sessions with states) that live in [lo, hi], with root and project resolved
    as `tix util` does: a thread's root is found by walking parents that are themselves in
    the window; an unmapped thread takes its parent's project."""
    rows = con.execute(
        "SELECT sid, parent_sid, kind, service, project, title, unixepoch(started), unixepoch(ended)"
        " FROM sessions s WHERE unixepoch(started) <= ? AND unixepoch(ended) >= ?"
        " AND EXISTS (SELECT 1 FROM states x WHERE x.sid = s.sid)",
        (hi + 1, lo - 1),
    ).fetchall()
    tm = {
        r[0]: {
            "sid": r[0],
            "parent": r[1],
            "kind": r[2],
            "service": r[3],
            "project": r[4] or None,
            "title": r[5],
            "t0": r[6],
            "t1": r[7],
        }
        for r in rows
    }
    outside = {t["parent"] for t in tm.values() if t["parent"] and t["parent"] not in tm}
    pproj = {}
    if outside:
        pproj = dict(
            con.execute(
                "SELECT sid, project FROM sessions WHERE sid IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(outside)),),
            )
        )
    for t in tm.values():
        r, p, seen = t["sid"], t["parent"], {t["sid"]}
        while p in tm and p not in seen:
            seen.add(p)
            r, p = p, tm[p]["parent"]
        t["root"] = r
        proj, q, seen = t["project"], t["parent"], {t["sid"]}
        while not proj and q and q not in seen:
            seen.add(q)
            if q in tm:
                proj, q = tm[q]["project"], tm[q]["parent"]
            else:
                proj, q = pproj.get(q), None
        t["proj"] = proj or None
    return tm


def fts_sessions(con: sqlite3.Connection, q: str, lo: float, hi: float, cap: int = 50000) -> set:
    """Sessions in the window with a message containing every word of q (same FTS table and
    tokenizing as `tix search`), plus sessions whose title contains the phrase."""
    from .cli import _match, _tokens

    if not _tokens(q):
        raise BadRequest("q needs at least one word")
    out = {
        r[0]
        for r in con.execute(
            "SELECT m.sid FROM fts JOIN messages m ON m.id = fts.rowid"
            " JOIN sessions s ON s.sid = m.sid"
            " WHERE fts MATCH ? AND unixepoch(s.started) <= ? AND unixepoch(s.ended) >= ? LIMIT ?",
            (_match(q, "all-words"), hi + 1, lo - 1, cap),
        )
    }
    esc = " ".join(q.lower().split()).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    out |= {
        r[0]
        for r in con.execute(
            "SELECT sid FROM sessions WHERE lower(title) LIKE ? ESCAPE '\\'", (f"%{esc}%",)
        )
    }
    return out


def apply_filter(
    con, tm: dict, lo: float, hi: float, project=None, service=None, q=None
) -> set[str] | None:
    """The sids to keep (whole root trees), or None for no filter."""
    if project is None and not service and not q:
        return None
    keep = set(tm)
    roots = {t["root"] for t in tm.values()}
    if project is not None:
        want = None if project == NO_PROJECT else project
        roots = {r for r in roots if tm[r]["proj"] == want}
    if service:
        svc = set(service)
        roots = {r for r in roots if tm[r]["service"] in svc}
    if q:
        hit = fts_sessions(con, q, lo, hi)
        roots &= {tm[s]["root"] for s in hit if s in tm}
    return {s for s in keep if tm[s]["root"] in roots}


# ---------------------------------------------------------------- bins


def _bins_table(con: sqlite3.Connection, n: int) -> None:
    con.execute("CREATE TEMP TABLE IF NOT EXISTS _bins(i INTEGER PRIMARY KEY)")
    con.execute("DELETE FROM _bins")
    con.executemany("INSERT INTO _bins(i) VALUES (?)", ((i,) for i in range(n)))


def bin_states(
    con: sqlite3.Connection,
    t0: float,
    t1: float,
    n: int,
    long_wait: float = 1800.0,
    sids: set[str] | None = None,
) -> dict[str, list[float]]:
    """Mean number of threads per state in each of n equal bins of [t0, t1]: seconds spent in
    the state inside the bin, over the bin width. Keys: VOCAB states except gap. Sum over
    bins times the width is the state's total thread-seconds in the window.

    The plain-SQL form (also usable from `tix sql`, with a bins table) is the one below."""
    w = (t1 - t0) / n
    _bins_table(con, n)
    idx = _index_for(con, t0, t1)
    sidf = " AND s.sid IN (SELECT value FROM json_each(:sids))" if sids is not None else ""
    sql = (
        f"SELECT b.i, {KIND_SQL} AS k,"
        " SUM(MIN(s.t1, :t0 + (b.i + 1) * :w) - MAX(s.t0, :t0 + b.i * :w)) AS secs"
        f" FROM states AS s INDEXED BY {idx}"
        " JOIN _bins b ON b.i BETWEEN CAST((MAX(s.t0, :t0) - :t0) / :w AS INTEGER)"
        "   AND MIN(:n - 1, CAST((MIN(s.t1, :t1) - :t0) / :w AS INTEGER))"
        " WHERE s.t1 > :t0 AND s.t0 < :t1 AND s.state != 'gap'"
        f"{sidf} GROUP BY b.i, k"
    )
    args = {"t0": t0, "t1": t1, "w": w, "n": n, "long": long_wait}
    if sids is not None:
        args["sids"] = json.dumps(sorted(sids))
    out = {k: [0.0] * n for k in VOCAB}
    for i, k, secs in con.execute(sql, args):
        if secs and secs > 0:
            out[k][i] = secs / w
    return out


def bin_tokens(con, t0, t1, n, sids=None) -> dict[str, list[int]]:
    """Billed tokens per bin from `usage` (input = uncached input; output includes reasoning)."""
    w = (t1 - t0) / n
    out = {k: [0] * n for k in ("input", "cache_read", "cache_write", "output")}
    sidf = " AND sid IN (SELECT value FROM json_each(:sids))" if sids is not None else ""
    args = {"a": util.iso(t0), "b": util.iso(t1), "t0": t0, "w": w}
    if sids is not None:
        args["sids"] = json.dumps(sorted(sids))
    sql = (
        "SELECT CAST((unixepoch(ts, 'subsec') - :t0) / :w AS INTEGER) AS i,"
        " SUM(input), SUM(cache_read), SUM(cache_write), SUM(output)"
        f" FROM usage WHERE ts >= :a AND ts < :b{sidf} GROUP BY i"
    )
    for i, a, b, c, d in con.execute(sql, args):
        if i is not None and 0 <= i < n:
            out["input"][i], out["cache_read"][i] = a or 0, b or 0
            out["cache_write"][i], out["output"][i] = c or 0, d or 0
    return out


def bins(con, t0, t1, n, long_wait, project=None, service=None, q=None) -> dict:
    sids = None
    if project is not None or service or q:
        tm = window_threads(con, t0, t1)
        sids = apply_filter(con, tm, t0, t1, project, service, q)
    series = bin_states(con, t0, t1, n, long_wait, sids)
    tokens = bin_tokens(con, t0, t1, n, sids)
    r3 = lambda a: [round(v, 3) for v in a]  # noqa: E731
    return {
        "t0": t0,
        "t1": t1,
        "n": n,
        "w": (t1 - t0) / n,
        "long_s": long_wait,
        "threads": None if sids is None else len(sids),
        "series": {k: r3(v) for k, v in series.items() if any(v)},
        "tokens": {k: v for k, v in tokens.items() if any(v)},
    }


# ---------------------------------------------------------------- hours and rendering helpers


def union_seconds(ivs: list[tuple[float, float]]) -> float:
    total, cur, end = 0.0, None, None
    for a, b in sorted(ivs):
        if cur is None or a > end:
            if cur is not None:
                total += end - cur
            cur, end = a, b
        else:
            end = max(end, b)
    if cur is not None:
        total += end - cur
    return total


def col_runs(segs, lo: float, cs: float, ncols: int):
    """Bin (a, b, state) segments into columns of width cs from lo; each column takes the
    dominant state (an active state wins when it fills at least 10% of the column);
    adjacent equal columns merge. Returns [(a, b, state)]."""
    acc: dict[int, dict[str, float]] = {}
    for a, b, st in segs:
        c0 = max(0, int((a - lo) // cs))
        c1 = min(ncols - 1, int((b - lo) // cs))
        for c in range(c0, c1 + 1):
            ov = min(b, lo + (c + 1) * cs) - max(a, lo + c * cs)
            if ov > 0:
                d = acc.setdefault(c, {})
                d[st] = d.get(st, 0.0) + ov
    runs: list[list] = []
    for c in sorted(acc):
        d = acc[c]
        act = {k: v for k, v in d.items() if k in ACTIVE}
        if act and sum(act.values()) >= 0.1 * cs:
            st = max(act, key=act.get)
        else:
            st = max(d, key=d.get)
        if runs and runs[-1][2] == st and runs[-1][1] == c:
            runs[-1][1] = c + 1
        else:
            runs.append([c, c + 1, st])
    return [(lo + a * cs, min(lo + b * cs, lo + ncols * cs), st) for a, b, st in runs]


def _classify(st: str, wlen, long_wait: float) -> str:
    if st == "wait_s":
        return "park" if (wlen or 0) > long_wait else "wait_s"
    return st


def load_window_states(con, lo, hi, long_wait, sids=None):
    """{sid: [(a, b, kind, name)]} of non-gap states clipped to [lo, hi], time ordered."""
    idx = _index_for(con, lo, hi)
    sidf = " AND sid IN (SELECT value FROM json_each(:sids))" if sids is not None else ""
    args = {"lo": lo, "hi": hi}
    if sids is not None:
        args["sids"] = json.dumps(sorted(sids))
    by: dict[str, list] = defaultdict(list)
    for sid, a, b, st, nm, wl in con.execute(
        f"SELECT sid, t0, t1, state, name, wlen FROM states INDEXED BY {idx}"
        f" WHERE t1 > :lo AND t0 < :hi AND state != 'gap'{sidf}",
        args,
    ):
        by[sid].append((max(a, lo), min(b, hi), _classify(st, wl, long_wait), nm))
    for v in by.values():
        v.sort()
    return by


def _own_rects(segs, lo, cs, ncols, raw: bool):
    """Rectangles for one row: [a, b, state index(, name)] relative to lo."""
    if raw:
        return [
            [round(a - lo, 1), round(b - lo, 1), VI[st], *([nm] if nm else [])]
            for a, b, st, nm in segs
        ]
    return [
        [round(a - lo, 1), round(b - lo, 1), VI[st]]
        for a, b, st in col_runs(((a, b, st) for a, b, st, _n in segs), lo, cs, ncols)
    ]


def _sub_strip(sub_segs: list[list], lo, cs, ncols) -> list[list]:
    """Per column: how many subagent threads are active and in which state most; runs merge."""
    cols: dict[int, list[str]] = defaultdict(list)
    for segs in sub_segs:
        for a, b, st in col_runs(
            ((a, b, st) for a, b, st, _n in segs if st in ACTIVE), lo, cs, ncols
        ):
            for c in range(round((a - lo) / cs), round((b - lo) / cs)):
                cols[c].append(st)
    runs: list[list] = []
    for c in sorted(cols):
        sts = cols[c]
        dom = VI[max(set(sts), key=sts.count)]
        if runs and runs[-1][1] == c and runs[-1][2] == len(sts) and runs[-1][3] == dom:
            runs[-1][1] = c + 1
        else:
            runs.append([c, c + 1, len(sts), dom])
    return [[round(a * cs, 1), round(b * cs, 1), n, d] for a, b, n, d in runs]


def _active(segs):
    return [(a, b) for a, b, st, _n in segs if st in ACTIVE and b > a]


def rows(
    con,
    t0,
    t1,
    width,
    long_wait,
    project=None,
    service=None,
    q=None,
    max_rows=120,
    per_project=30,
) -> dict:
    tm = window_threads(con, t0, t1)
    keep = apply_filter(con, tm, t0, t1, project, service, q)
    by = load_window_states(con, t0, t1, long_wait, keep)
    groups: dict[str, list[str]] = defaultdict(list)
    for sid in by:
        if sid in tm:
            groups[tm[sid]["root"]].append(sid)

    act = {sid: _active(segs) for sid, segs in by.items() if sid in tm}
    projects: dict[str, dict] = {}
    for root, sids in groups.items():
        main = tm[root]
        name = main["proj"] or NO_PROJECT
        # a subagent without a project follows its root (as gantt.project_of)
        subs = [s for s in sids if s != root]
        p = projects.setdefault(name, {"roots": [], "ivs": [], "agent": 0.0, "st": defaultdict(float)})
        for s in sids:
            p["ivs"] += act.get(s, [])
            for a, b, st, _n in by[s]:
                if st in ACTIVE or st in ("wait_s", "park"):
                    p["st"][st] += b - a
        own = sum(b - a for a, b in act.get(root, []))
        r_ivs = [iv for s in sids for iv in act.get(s, [])]
        p["agent"] += sum(b - a for a, b in r_ivs)
        p["roots"].append(
            {
                "root": root,
                "subs": subs,
                "own": own,
                "wall": union_seconds(r_ivs),
                "agent": sum(b - a for a, b in r_ivs),
                "first": min((by[s][0][0] for s in sids if by.get(s)), default=t0),
            }
        )

    order = sorted(projects, key=lambda n: (n == NO_PROJECT, -union_seconds(projects[n]["ivs"]), n))
    # choose which roots get their own row
    budget = max_rows
    for name in order:
        p = projects[name]
        big = [r for r in p["roots"] if r["own"] >= BRIEF_MIN_ACTIVE_S or r["subs"]]
        big.sort(key=lambda r: (-r["wall"], r["first"]))
        take = big[: max(0, min(per_project, budget))]
        budget -= len(take)
        keep_ids = {id(r) for r in take}
        p["show"] = sorted(take, key=lambda r: r["first"])
        p["agg"] = [r for r in p["roots"] if id(r) not in keep_ids]
        big_ids = {id(r) for r in big}
        p["n_brief"] = sum(1 for r in p["agg"] if id(r) not in big_ids)
        p["n_more"] = len(p["agg"]) - p["n_brief"]

    ncols = max(20, width // 2)
    n_raw = sum(len(by[r["root"]]) for p in projects.values() for r in p["show"] if r["root"] in by)
    raw = n_raw <= RAW_MAX_RECTS and (t1 - t0) / width <= RAW_MAX_S_PER_PX
    while True:
        cs = (t1 - t0) / ncols
        out_projects, total = [], 0
        for name in order:
            p = projects[name]
            rws = []
            for r in p["show"]:
                segs = by.get(r["root"], [])
                rects = _own_rects(segs, t0, cs, ncols, raw)
                strip = _sub_strip([by[s] for s in r["subs"] if s in by], t0, cs, ncols)
                total += len(rects) + len(strip)
                t = tm[r["root"]]
                rws.append(
                    {
                        "sid": r["root"],
                        "title": t["title"] or "(untitled)",
                        "svc": t["service"],
                        "kind": t["kind"],
                        "wall": round(r["wall"]),
                        "agent": round(r["agent"]),
                        "nsub": len(r["subs"]),
                        "iv": rects,
                        "sub": strip,
                    }
                )
            if p["agg"]:
                segs = [
                    (a, b, st)
                    for r in p["agg"]
                    for s in [r["root"], *r["subs"]]
                    for a, b, st, _n in by.get(s, [])
                ]
                runs = [
                    [round(a - t0, 1), round(b - t0, 1), VI[st]]
                    for a, b, st in col_runs(segs, t0, cs, ncols)
                ]
                total += len(runs)
                ivs = [iv for r in p["agg"] for s in [r["root"], *r["subs"]] for iv in act.get(s, [])]
                rws.append(
                    {
                        "agg": {"brief": p["n_brief"], "more": p["n_more"]},
                        "wall": round(union_seconds(ivs)),
                        "agent": round(sum(b - a for a, b in ivs)),
                        "nsub": 0,
                        "iv": runs,
                        "sub": [],
                    }
                )
            out_projects.append(
                {
                    "name": name,
                    "wall": round(union_seconds(p["ivs"])),
                    "agent": round(p["agent"]),
                    "roots": len(p["roots"]),
                    "n_sub": sum(len(r["subs"]) for r in p["roots"]),
                    "st": {k: round(v) for k, v in p["st"].items()},
                    "rows": rws,
                }
            )
        if total <= RECT_BUDGET or ncols <= 40:
            break
        ncols //= 2
        raw = False
    return {
        "t0": t0,
        "t1": t1,
        "long_s": long_wait,
        "states": VOCAB,
        "mode": "raw" if raw else "cols",
        "cs": None if raw else cs,
        "rects": total,
        "threads": sum(len(v) for v in groups.values()),
        "projects": out_projects,
    }


_SID = re.compile(r"^[A-Za-z0-9:_.\-]{1,200}$")


def children(con, roots: list[str], t0, t1, width, long_wait) -> dict:
    """Subagent threads under each given root session, as rows."""
    for r in roots:
        if not _SID.match(r):
            raise BadRequest("bad root id")
    kids: dict[str, list[str]] = defaultdict(list)
    for sid, par in con.execute("SELECT sid, parent_sid FROM sessions WHERE parent_sid IS NOT NULL"):
        kids[par].append(sid)
    desc: dict[str, list[str]] = {}
    for r in roots:
        out, stack, seen = [], list(kids.get(r, [])), {r}
        while stack:
            s = stack.pop()
            if s in seen:
                continue
            seen.add(s)
            out.append(s)
            stack += kids.get(s, [])
        desc[r] = out
    all_sids = {s for v in desc.values() for s in v}
    by = load_window_states(con, t0, t1, long_wait, all_sids) if all_sids else {}
    meta = {}
    if by:
        meta = {
            r[0]: r
            for r in con.execute(
                "SELECT sid, title, unixepoch(started) FROM sessions"
                " WHERE sid IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(by)),),
            )
        }
    n_raw = sum(len(v) for v in by.values())
    raw = n_raw <= RAW_MAX_RECTS and (t1 - t0) / width <= RAW_MAX_S_PER_PX
    ncols = max(20, width // 2)
    cs = (t1 - t0) / ncols
    out = {}
    for r, sids in desc.items():
        rws = []
        for s in sorted((s for s in sids if s in by), key=lambda s: by[s][0][0]):
            m = meta.get(s)
            ivs = _active(by[s])
            rws.append(
                {
                    "sid": s,
                    "title": (m[1] if m else None) or "(untitled)",
                    "t0": m[2] if m else by[s][0][0],
                    "wall": round(union_seconds(ivs)),
                    "iv": _own_rects(by[s], t0, cs, ncols, raw),
                }
            )
        out[r] = rws
    return {"t0": t0, "t1": t1, "states": VOCAB, "mode": "raw" if raw else "cols", "children": out}


def meta(con) -> dict:
    mn, mx = con.execute("SELECT min(t0), max(t1) FROM states").fetchone()
    projects = [
        {"name": r[0], "sessions": r[1]}
        for r in con.execute(
            "SELECT project, count(*) FROM sessions WHERE project IS NOT NULL AND project != ''"
            " AND EXISTS (SELECT 1 FROM states x WHERE x.sid = sessions.sid)"
            " GROUP BY project ORDER BY 2 DESC LIMIT 500"
        )
    ]
    services = [r[0] for r in con.execute("SELECT DISTINCT service FROM sessions ORDER BY 1")]
    return {"min": mn, "max": mx, "projects": projects, "services": services, "tz": "America/Denver"}
