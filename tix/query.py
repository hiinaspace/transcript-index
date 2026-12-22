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
from typing import Any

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
RAW_MAX_RECTS = (
    3000  # raw states are sent only up to this many (level fine); above it rows are binned
)
RECT_BUDGET = 6000  # hard ceiling on rectangles per response (binned mode shrinks to fit)

# Level of detail, decided from seconds per pixel of the drawn range (and pinnable by the client).
#   coarse: one row per project, grouped in rooms; medium: root-session rows, binned columns;
#   fine: root-session rows with raw states (falls back to columns when too many).
LEVELS = ("coarse", "medium", "fine")
COARSE_MIN_SPP = 1200.0  # >= 20 min per pixel: about 14 days across a 1000 px plot
FINE_MAX_SPP = 60.0  # < 1 min per pixel: about 16 hours across a 1000 px plot
COARSE_BUDGET = 4000  # column runs per coarse response, all projects together
COARSE_COL_PX = 5  # target width of a coarse column in pixels
COARSE_MAX_PROJECTS = 150
OTHER_ROOM = "(other)"
ALL_ROOM = "(all)"


def level_for(spp: float, pin: str | None = None) -> str:
    if pin in LEVELS:
        return pin
    return "coarse" if spp >= COARSE_MIN_SPP else "fine" if spp < FINE_MAX_SPP else "medium"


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


def window_threads(
    con: sqlite3.Connection, lo: float, hi: float, require_states: bool = True
) -> dict[str, dict]:
    """Threads (sessions with states) that live in [lo, hi], with root and project resolved
    as `tix util` does: a thread's root is found by walking parents that are themselves in
    the window; an unmapped thread takes its parent's project."""
    extra = " AND EXISTS (SELECT 1 FROM states x WHERE x.sid = s.sid)" if require_states else ""
    rows = con.execute(
        "SELECT sid, parent_sid, kind, service, project, title, unixepoch(started), unixepoch(ended)"
        " FROM sessions s WHERE unixepoch(started) <= ? AND unixepoch(ended) >= ?" + extra,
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


FTS_MAX_SESSIONS = 100000


def fts_sessions(con: sqlite3.Connection, q: str, lo: float, hi: float) -> set:
    """Sessions in the window with a message containing every word of q (same FTS table and
    tokenizing as `tix search`), plus sessions whose title contains the phrase."""
    from .find import _match, _tokens

    if not _tokens(q):
        raise BadRequest("q needs at least one word")
    out = {
        r[0]
        for r in con.execute(
            "SELECT DISTINCT m.sid FROM fts JOIN messages m ON m.id = fts.rowid"
            " JOIN sessions s ON s.sid = m.sid"
            " WHERE fts MATCH ? AND unixepoch(s.started) <= ? AND unixepoch(s.ended) >= ? LIMIT ?",
            (_match(q, "all-words"), hi + 1, lo - 1, FTS_MAX_SESSIONS + 1),
        )
    }
    if len(out) > FTS_MAX_SESSIONS:
        raise BadRequest("q matches too many sessions: add words or narrow the window")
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


def bins(con, t0, t1, n, long_wait, project=None, service=None, q=None, with_tokens=True) -> dict:
    sids = tsids = None
    if project is not None or service or q:
        tm = window_threads(con, t0, t1)
        sids = apply_filter(con, tm, t0, t1, project, service, q)
        if with_tokens:
            # billed usage can exist without spans (imported archives): resolve its own session set
            tm2 = window_threads(con, t0, t1, require_states=False)
            tsids = apply_filter(con, tm2, t0, t1, project, service, q)
    series = bin_states(con, t0, t1, n, long_wait, sids)
    tokens = bin_tokens(con, t0, t1, n, tsids) if with_tokens else {}
    return {
        "t0": t0,
        "t1": t1,
        "n": n,
        "w": (t1 - t0) / n,
        "long_s": long_wait,
        "threads": None if sids is None else len(sids),
        "series": {k: v for k, v in series.items() if any(v)},
        "tokens": {k: v for k, v in tokens.items() if any(v)},
    }


# ---------------------------------------------------------------- hours and rendering helpers


def union_seconds(ivs: list[tuple[float, float]]) -> float:
    total, end = 0.0, 0.0
    cur: float | None = None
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
            st = max(act, key=lambda k: act[k])
        else:
            st = max(d, key=lambda k: d[k])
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


MAX_PROJECTS = (
    100  # project groups returned, by wall hours; the rest are counted in `more_projects`
)


def sel_metrics(ivs, sel) -> tuple[int, int]:
    """(wall, agent) seconds of active intervals inside the selection (s0, s1): the length of
    their union, and their summed length."""
    s0, s1 = sel
    c = [(max(a, s0), min(b, s1)) for a, b in ivs if b > s0 and a < s1]
    return round(union_seconds(c)), round(sum(b - a for a, b in c))


def sel_window(t0, t1, sel):
    """The window thread roots are resolved in: the drawn range, widened to the selection so
    session trees resolve the same however the view is panned."""
    return (min(t0, sel[0]), max(t1, sel[1])) if sel else (t0, t1)


def sel_active(con, tm, keep, sel, long_wait, sids=None) -> dict[str, list]:
    """{sid: active intervals} inside the selection, for every thread in `tm` (and `keep`, and
    `sids` when given), whatever the drawn or visible window is."""
    if sids is not None:
        want = {s for s in sids if s in tm}
    else:
        want = set(tm) if keep is None else {s for s in keep if s in tm}
    if not want:
        return {}
    by = load_window_states(con, sel[0], sel[1], long_wait, want)
    return {s: _active(v) for s, v in by.items() if s in want}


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
    v0=None,
    v1=None,
    sel=None,
    lod=None,
    rooms=None,
) -> dict:
    """Project groups and root-session rows (levels medium and fine), or rooms of one-row
    projects (level coarse, see `rows_coarse`); the level comes from seconds per pixel unless
    `lod` pins it.

    [t0, t1] is the drawn range (it may be padded for smooth panning); [v0, v1] (default the
    same) is the visible window: which sessions get rows, hours, thread counts and the row
    budget are all for the visible window. `sel=(s0, s1)` adds `sw` (wall) and `sa` (agent)
    seconds of activity inside the selection, over the whole session tree, to rows and
    projects (the client sorts by them)."""
    v0 = t0 if v0 is None else v0
    v1 = t1 if v1 is None else v1
    level = level_for((t1 - t0) / width, lod)
    if level == "coarse":
        return rows_coarse(con, t0, t1, width, long_wait, project, service, q, v0, v1, sel, rooms)
    wlo, whi = sel_window(t0, t1, sel)
    tm = window_threads(con, wlo, whi)
    keep = apply_filter(con, tm, wlo, whi, project, service, q)
    by = load_window_states(con, t0, t1, long_wait, keep)
    sel_by_root: dict[str, list] = defaultdict(list)
    if sel:
        for sid, ivs in sel_active(con, tm, keep, sel, long_wait).items():
            sel_by_root[tm[sid]["root"]] += ivs
    vis = {
        sid
        for sid, segs in by.items()
        if sid in tm and any(b > v0 and a < v1 for a, b, _st, _n in segs)
    }
    groups: dict[str, list[str]] = defaultdict(list)
    for sid in vis:
        groups[tm[sid]["root"]].append(sid)

    vlo: float = t0 if v0 is None else v0  # closure-visible narrowed copies
    vhi: float = t1 if v1 is None else v1

    def clip(ivs: list[tuple[float, float]]) -> list[tuple[float, float]]:
        return [(max(a, vlo), min(b, vhi)) for a, b in ivs if b > vlo and a < vhi]

    act = {sid: clip(_active(by[sid])) for sid in vis}
    projects: dict[str, dict] = {}
    for root, sids in groups.items():
        sids.sort()
        main = tm[root]
        name = main["proj"] or NO_PROJECT
        subs = [s for s in sids if s != root]
        p = projects.setdefault(
            name, {"roots": [], "ivs": [], "sel_ivs": [], "agent": 0.0, "st": defaultdict(float)}
        )
        for s in sids:
            p["ivs"] += act[s]
            for a, b, st, _n in by[s]:
                if (st in ACTIVE or st in ("wait_s", "park")) and b > v0 and a < v1:
                    p["st"][st] += min(b, v1) - max(a, v0)
        r_ivs = [iv for s in sids for iv in act[s]]
        p["agent"] += sum(b - a for a, b in r_ivs)
        rt = {
            "root": root,
            "subs": subs,
            "sids": sids,
            "own": sum(b - a for a, b in act.get(root, [])),
            "wall": union_seconds(r_ivs),
            "agent": sum(b - a for a, b in r_ivs),
            "first": min((by[s][0][0] for s in sids), default=t0),
        }
        if sel:
            rt["sw"], rt["sa"] = sel_metrics(sel_by_root.get(root, []), sel)
        p["roots"].append(rt)

    if sel:  # every session tree of a shown project counts, rows or not
        for root, ivs in sel_by_root.items():
            p = projects.get(tm[root]["proj"] or NO_PROJECT)
            if p is not None:
                p["sel_ivs"] += ivs
    order = sorted(projects, key=lambda n: (n == NO_PROJECT, -union_seconds(projects[n]["ivs"]), n))
    more_projects = max(0, len(order) - MAX_PROJECTS)
    order = order[:MAX_PROJECTS]
    for name in order:
        p = projects[name]
        p["big"] = sorted(
            (r for r in p["roots"] if r["own"] >= BRIEF_MIN_ACTIVE_S or r["subs"]),
            key=lambda r: (-r["wall"], r["first"]),
        )

    def select(cap: int) -> None:
        budget = cap
        for name in order:
            p = projects[name]
            take = p["big"][: max(0, min(per_project, budget))]
            budget -= len(take)
            ids = {id(r) for r in take}
            big_ids = {id(r) for r in p["big"]}
            p["show"] = sorted(take, key=lambda r: r["first"])
            p["agg"] = [r for r in p["roots"] if id(r) not in ids]
            p["n_brief"] = sum(1 for r in p["agg"] if id(r) not in big_ids)
            p["n_more"] = len(p["agg"]) - p["n_brief"]

    def build(ncols: int, raw: bool):
        cs = (t1 - t0) / ncols
        out_projects, total = [], 0
        for name in order:
            p = projects[name]
            rws = []
            for r in p["show"]:
                rects = _own_rects(by.get(r["root"], []), t0, cs, ncols, raw)
                strip = _sub_strip([by[s] for s in r["subs"]], t0, cs, ncols)
                total += len(rects) + len(strip)
                t = tm[r["root"]]
                row = {
                    "sid": r["root"],
                    "title": t["title"] or "(untitled)",
                    "svc": t["service"],
                    "kind": t["kind"],
                    "wall": round(r["wall"]),
                    "agent": round(r["agent"]),
                    "nsub": len(r["subs"]),
                    "cs": None if raw else cs,
                    "iv": rects,
                    "sub": strip,
                }
                if sel:
                    row["sw"], row["sa"] = r["sw"], r["sa"]
                rws.append(row)
            if p["agg"]:
                segs = [(a, b, st) for r in p["agg"] for s in r["sids"] for a, b, st, _n in by[s]]
                runs = [
                    [round(a - t0, 1), round(b - t0, 1), VI[st]]
                    for a, b, st in col_runs(segs, t0, cs, ncols)
                ]
                total += len(runs)
                ivs = [iv for r in p["agg"] for s in r["sids"] for iv in act[s]]
                row = {
                    "agg": {"brief": p["n_brief"], "more": p["n_more"]},
                    "wall": round(union_seconds(ivs)),
                    "agent": round(sum(b - a for a, b in ivs)),
                    "nsub": 0,
                    "cs": cs,
                    "iv": runs,
                    "sub": [],
                }
                if sel:
                    row["sw"], row["sa"] = sel_metrics(
                        [iv for r in p["agg"] for iv in sel_by_root.get(r["root"], [])], sel
                    )
                rws.append(row)
            po = {
                "name": name,
                "wall": round(union_seconds(p["ivs"])),
                "agent": round(p["agent"]),
                "roots": len(p["roots"]),
                "n_sub": sum(len(r["subs"]) for r in p["roots"]),
                "st": {k: round(v) for k, v in p["st"].items()},
                "rows": rws,
            }
            if sel:
                po["sw"], po["sa"] = sel_metrics(p["sel_ivs"], sel)
            out_projects.append(po)
        return out_projects, total, cs

    cap, ncols = max_rows, max(20, width // 2)
    select(cap)
    n_raw = sum(
        len(by.get(r["root"], [])) for p in projects.values() if "show" in p for r in p["show"]
    )
    raw = level == "fine" and n_raw <= RAW_MAX_RECTS
    while True:
        out_projects, total, cs = build(ncols, raw)
        if total <= RECT_BUDGET:
            break
        raw = False
        # coarsen the columns first, then show fewer rows, then coarsen further; with at most
        # MAX_PROJECTS aggregate rows of <= 10 columns the ceiling always holds
        if ncols > 40:
            ncols //= 2
        elif cap > 0:
            cap //= 2
            select(cap)
        elif ncols > 10:
            ncols //= 2
        else:
            break
    return {
        "level": level,
        "t0": t0,
        "t1": t1,
        "v0": v0,
        "v1": v1,
        "long_s": long_wait,
        "states": VOCAB,
        "mode": "raw" if raw else "cols",
        "cs": None if raw else cs,
        "rects": total,
        "threads": len(vis),
        "more_projects": more_projects,
        "projects": out_projects,
    }


# ---------------------------------------------------------------- coarse level: rooms and projects

ACTIVE_VI = [VI["inference"], VI["tool"], VI["wait_background"]]
INTENSITY_EDGES = (0.15, 0.5, 1.5)  # mean active threads per column -> level 1..4


def _lvl(u: float) -> int:
    return 1 + sum(u >= e for e in INTENSITY_EDGES)


def _runs(cols: dict[int, list[float]], cs: float) -> list[list]:
    """[c0, c1, state index, level] runs: per column the dominant active state and the
    intensity (mean active threads); equal neighbours merge."""
    out: list[list] = []
    for c in sorted(cols):
        v = cols[c]
        tot = v[0] + v[1] + v[2]
        if tot <= 0:
            continue
        k = ACTIVE_VI[max(range(3), key=v.__getitem__)]
        lv = _lvl(tot / cs)
        if out and out[-1][1] == c and out[-1][2] == k and out[-1][3] == lv:
            out[-1][1] = c + 1
        else:
            out.append([c, c + 1, k, lv])
    return out


def assign_rooms(names: list[str], rooms: list[dict] | None) -> list[tuple[dict, list[str]]]:
    """[(room, project names)] in room order. A project belongs to the first room (by order)
    that lists it; unlisted projects go to "(other)" and sessions without a project to a
    "(no project)" room. Without rooms everything is one "(all)" room."""
    have = set(names)
    if not rooms:
        return [({"slug": "all", "id": "g:all", "title": ALL_ROOM}, list(names))]
    out, used = [], set()
    for r in rooms:
        mine = [
            n
            for n in dict.fromkeys(r["projects"])
            if n in have and n not in used and n != NO_PROJECT
        ]
        used.update(mine)
        if mine:
            out.append((r, mine))
    rest = [n for n in names if n not in used and n != NO_PROJECT]
    if rest:
        out.append(({"slug": "other", "id": "g:other", "title": OTHER_ROOM}, rest))
    if NO_PROJECT in have:
        out.append(
            ({"slug": "no-project", "id": "g:no-project", "title": NO_PROJECT}, [NO_PROJECT])
        )
    return out


def rows_coarse(con, t0, t1, width, long_wait, project, service, q, v0, v1, sel, rooms) -> dict:
    """Rooms of projects, one row each. Only active states are read (SQL does the filtering);
    a row's bar is per column the dominant active state and the mean number of active threads
    (as 4 intensity levels). Hours, thread counts and which projects appear are for the visible
    window [v0, v1]; the bars cover the drawn range [t0, t1]."""
    wlo, whi = sel_window(t0, t1, sel)
    tm = window_threads(con, wlo, whi)
    keep = apply_filter(con, tm, wlo, whi, project, service, q)
    idx = _index_for(con, t0, t1)
    ncols = max(20, min(1000, width // COARSE_COL_PX))
    cs = (t1 - t0) / ncols
    P: dict[str, dict[str, Any]] = {}
    seen_v: dict[str, set] = defaultdict(set)
    sid_proj: dict[str, str] = {}
    for sid, t in tm.items():
        sid_proj[sid] = tm[t["root"]]["proj"] or NO_PROJECT
    sql = (
        f"SELECT sid, t0, t1, state FROM states INDEXED BY {idx}"
        " WHERE t1 > ? AND t0 < ? AND state IN ('inference','tool','wait_background')"
    )
    kidx = {"inference": 0, "tool": 1, "wait_background": 2}
    for sid, a, b, st in con.execute(sql, (t0, t1)):
        name = sid_proj.get(sid)
        if name is None or (keep is not None and sid not in keep):
            continue
        p = P.get(name)
        if p is None:
            fresh: dict[str, Any] = {
                "cols": {},
                "ivs": [],
                "agent": 0.0,
                "st": [0.0, 0.0, 0.0],
                "roots": set(),
                "subs": set(),
            }
            p = P[name] = fresh
        a, b = max(a, t0), min(b, t1)
        k = kidx[st]
        cols = p["cols"]
        c0, c1 = int((a - t0) // cs), min(ncols - 1, int((b - t0) // cs))
        for c in range(c0, c1 + 1):
            ov = min(b, t0 + (c + 1) * cs) - max(a, t0 + c * cs)
            if ov > 0:
                v = cols.get(c)
                if v is None:
                    v = cols[c] = [0.0, 0.0, 0.0]
                v[k] += ov
        if b > v0 and a < v1:
            va, vb = max(a, v0), min(b, v1)
            p["ivs"].append((va, vb))
            p["agent"] += vb - va
            p["st"][k] += vb - va
            # the session tree counts through its root even when only a subagent is active
            p["roots"].add(tm[sid]["root"])
            if tm[sid]["root"] != sid:
                p["subs"].add(sid)
            seen_v[name].add(sid)
    vis = {n: p for n, p in P.items() if p["ivs"]}
    for n, p in vis.items():  # noqa: B007
        p["sel"] = []
    if sel:  # selection activity of every thread, independent of the drawn and visible windows
        for sid, ivs in sel_active(con, tm, keep, sel, long_wait).items():
            p = vis.get(sid_proj[sid])
            if p is not None:
                p["sel"] += ivs
    wall = {n: union_seconds(p["ivs"]) for n, p in vis.items()}
    order = sorted(vis, key=lambda n: (n == NO_PROJECT, -wall[n], n))
    more = max(0, len(order) - COARSE_MAX_PROJECTS)
    n_threads = sum(len(seen_v[n]) for n in order)  # all projects with activity, before the cap
    order = order[:COARSE_MAX_PROJECTS]
    # coarsen the columns (pairs merge) until the run budget holds
    runs = {n: _runs(vis[n]["cols"], cs) for n in order}
    step = 1
    while sum(len(r) for r in runs.values()) > COARSE_BUDGET and ncols // step > 10:
        step *= 2
        for n in order:
            merged: dict[int, list[float]] = {}
            for c, v in vis[n]["cols"].items():
                m = merged.setdefault(c // step, [0.0, 0.0, 0.0])
                for i in range(3):
                    m[i] += v[i]
            runs[n] = _runs(merged, cs * step)
    ocs = cs * step
    total = sum(len(r) for r in runs.values())
    out_rooms = []
    for room, names in assign_rooms(order, rooms):
        prj: list[dict[str, Any]] = []
        for n in names:
            p = vis[n]
            po = {
                "name": n,
                "wall": round(wall[n]),
                "agent": round(p["agent"]),
                "roots": len(p["roots"]),
                "n_sub": len(p["subs"]),
                "st": {
                    k: round(p["st"][i])
                    for i, k in enumerate(("inference", "tool", "wait_background"))
                },
                "iv": runs[n],
            }
            if sel:
                po["sw"], po["sa"] = sel_metrics(p["sel"], sel)
            prj.append(po)
        ivs = [iv for n in names for iv in vis[n]["ivs"]]
        ro = {
            "slug": room["slug"],
            "id": room.get("id")
            or "v:" + room["slug"],  # generated rooms can't collide with vault slugs
            "title": room["title"],
            "wall": round(union_seconds(ivs)),
            "wall_sum": sum(x["wall"] for x in prj),
            "agent": sum(x["agent"] for x in prj),
            "projects": prj,
        }
        if sel:
            ro["sw"], ro["sa"] = sel_metrics([iv for n in names for iv in vis[n]["sel"]], sel)
        out_rooms.append(ro)
    return {
        "level": "coarse",
        "t0": t0,
        "t1": t1,
        "v0": v0,
        "v1": v1,
        "long_s": long_wait,
        "states": VOCAB,
        "mode": "cols",
        "cs": ocs,
        "rects": total,
        "threads": n_threads,
        "more_projects": more,
        "rooms": out_rooms,
    }


_SID = re.compile(r"^[A-Za-z0-9:_.\-]{1,200}$")


MAX_CHILDREN = 400


def children(
    con, roots: list[str], t0, t1, width, long_wait, v0=None, v1=None, sel=None, lod=None
) -> dict:
    """Subagent threads under each given root session, as rows. Only threads with a state in
    the visible window [v0, v1] (default [t0, t1]) get a row."""
    v0 = t0 if v0 is None else v0
    v1 = t1 if v1 is None else v1
    for r in roots:
        if not _SID.match(r):
            raise BadRequest("bad root id")
    kids: dict[str, list[str]] = defaultdict(list)
    for sid, par in con.execute(
        "SELECT sid, parent_sid FROM sessions WHERE parent_sid IS NOT NULL"
    ):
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
    by = {s: v for s, v in by.items() if any(b > v0 and a < v1 for a, b, _st, _n in v)}
    meta_rows = {}
    if by:
        meta_rows = {
            r[0]: r
            for r in con.execute(
                "SELECT sid, title, unixepoch(started) FROM sessions"
                " WHERE sid IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(by)),),
            )
        }
    order = {}
    for r, sids in desc.items():
        order[r] = sorted((s for s in sids if s in by), key=lambda s: by[s][0][0])
    total_kids = sum(len(v) for v in order.values())
    truncated = total_kids > MAX_CHILDREN
    if truncated:
        left = MAX_CHILDREN
        for r in order:
            order[r] = order[r][:left]
            left -= len(order[r])
    sel_ivs: dict[str, list] = {}
    if sel:
        shown = {s for v in order.values() for s in v}
        if shown:
            sel_ivs = {
                s: v
                for s, v in sel_active(con, {s: 1 for s in shown}, None, sel, long_wait).items()
            }
    n_raw = sum(len(by[s]) for v in order.values() for s in v)
    raw = level_for((t1 - t0) / width, lod) == "fine" and n_raw <= RAW_MAX_RECTS
    ncols = max(20, width // 2)
    while True:
        cs = (t1 - t0) / ncols
        out, total = {}, 0
        for r, sids in order.items():
            rws = []
            for s in sids:
                m = meta_rows.get(s)
                rects = _own_rects(by[s], t0, cs, ncols, raw)
                total += len(rects)
                row = {
                    "sid": s,
                    "title": (m[1] if m else None) or "(untitled)",
                    "t0": m[2] if m else by[s][0][0],
                    "wall": round(
                        union_seconds(
                            [
                                (max(a, v0), min(b, v1))
                                for a, b in _active(by[s])
                                if b > v0 and a < v1
                            ]
                        )
                    ),
                    "cs": None if raw else cs,
                    "iv": rects,
                }
                if sel:
                    row["sw"], row["sa"] = sel_metrics(sel_ivs.get(s, []), sel)
                rws.append(row)
            out[r] = rws
        if total <= RECT_BUDGET or ncols <= 10:
            break
        raw = False
        ncols //= 2
    return {
        "t0": t0,
        "t1": t1,
        "states": VOCAB,
        "mode": "raw" if raw else "cols",
        "truncated": truncated,
        "children": out,
    }


def meta(con, rooms=None) -> dict:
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
    return {
        "min": mn,
        "max": mx,
        "projects": projects,
        "services": services,
        "tz": "America/Denver",
        "rooms": [
            {"slug": r["slug"], "title": r["title"], "order": r["order"], "projects": r["projects"]}
            for r in rooms or []
        ],
        "lod": {
            "levels": list(LEVELS),
            "coarse_min_spp": COARSE_MIN_SPP,
            "fine_max_spp": FINE_MAX_SPP,
        },
    }
