"""`tix util`: where each thread's wall time went, from the spans table.

Every instant of a thread's lifetime gets exactly one state, by priority:
  inference > tool:<name> (synchronous tool open; the earliest-started wins; a synchronous
  Agent/Task call counts as `subagent`) > wait_background (turn ended, a background span is
  open, a notification or agent message ended the wait) > wait_s (an S message ended the
  wait) > wait_other (scheduled, ci, side-session, compaction, reminder, ...) > gap.
Each thread reports its own exclusive time; a parent's `subagent` time is not also charged
with the child's inference or tool time. Rolling a tree up gives agent-seconds, which can
exceed wall time because the threads run in parallel.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

AGENT_TOOLS = {"Agent", "Task", "wait_agent"}
NOTIFY_WAITS = {"task notification", "agent/subagent message"}
S_WAIT = "S message"
STATES = (
    "inference",
    "tool",
    "subagent",
    "wait_background",
    "wait_s_short",
    "wait_s_long",
    "wait_other",
    "harness",
    "gap",
)


@dataclass
class TSpan:
    t0: float
    t1: float
    kind: str
    name: str | None = None
    detail: dict = field(default_factory=dict)
    full_len: float | None = None  # unclipped length (for the wait_s short/long split)
    ref: str | None = None


def epoch(s: str) -> float:
    d = dt.datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.UTC)
    return d.timestamp()


def iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.UTC).isoformat(timespec="milliseconds")[:-6] + "Z"


def partition(spans: list[TSpan], lo: float, hi: float, long_wait: float = 1800.0):
    """Exclusive classification of [lo, hi]. Returns [(a, b, state, name)] covering
    [lo, hi] without gaps or overlaps, in time order. name is the model (inference), tool
    (tool, subagent), the wait's name (wait_*), or what preceded it (harness)."""
    return [(a, b, st, nm) for a, b, st, nm, _ln in _partition(spans, lo, hi, long_wait, False)]


def partition_keep_len(spans: list[TSpan], lo: float, hi: float):
    """Like `partition`, but waiting on S stays one state, `wait_s`, and each segment carries
    the full (unclipped) length of the wait it belongs to as a fifth element (None for other
    states). Splitting short/long is then `ln > long_wait`, as `partition` does."""
    return _partition(spans, lo, hi, 0.0, True)


def _partition(spans, lo, hi, long_wait, keep_len):
    if hi <= lo:
        return []
    items = []
    for sp in spans:
        a, b = max(sp.t0, lo), min(sp.t1, hi)
        if b > a:
            items.append((a, b, sp))
    events = []
    for i, (a, b, _sp) in enumerate(items):
        events.append((a, 1, i))
        events.append((b, 0, i))
    events.sort()
    infs: dict[int, tuple[float, str]] = {}
    harness: dict[int, tuple[float, str]] = {}
    n_bg = 0
    tools: dict[int, tuple[float, str, bool]] = {}
    waits: dict[int, tuple[float, str, float]] = {}
    out = []
    pos = lo
    k = 0

    def state():
        if infs:
            return "inference", min(infs.values())[1], None
        if tools:
            _t0, name, sub = min(tools.values())
            return ("subagent", name, None) if sub else ("tool", name, None)
        if waits:
            _t0, name, ln = min(waits.values())
            if name in NOTIFY_WAITS:
                return ("wait_background", name, None) if n_bg else ("wait_other", name, None)
            if name == S_WAIT:
                if keep_len:
                    return "wait_s", name, ln
                return ("wait_s_long" if ln > long_wait else "wait_s_short"), name, None
            return "wait_other", name, None
        if harness:
            return "harness", min(harness.values())[1], None
        return "gap", None, None

    while k < len(events):
        x = events[k][0]
        if x > pos:
            st, nm, ln = state()
            out.append((pos, x, st, nm, ln))
            pos = x
        while k < len(events) and events[k][0] == x:
            _x, add, i = events[k]
            sp = items[i][2]
            if sp.kind == "inference":
                if add:
                    infs[i] = (sp.t0, sp.name or "?")
                else:
                    infs.pop(i, None)
            elif sp.kind == "harness":
                if add:
                    harness[i] = (sp.t0, sp.detail.get("trig") or "?")
                else:
                    harness.pop(i, None)
            elif sp.kind == "tool":
                if add:
                    sub = sp.name in AGENT_TOOLS and not sp.detail.get("bg")
                    tools[i] = (sp.t0, sp.name or "?", sub)
                else:
                    tools.pop(i, None)
            elif sp.kind == "background":
                n_bg += 1 if add else -1
            elif sp.kind == "wait":
                if add:
                    ln = sp.full_len if sp.full_len is not None else sp.t1 - sp.t0
                    waits[i] = (sp.t0, sp.name or "", ln)
                else:
                    waits.pop(i, None)
            k += 1
    if pos < hi:
        st, nm, ln = state()
        out.append((pos, hi, st, nm, ln))
    # merge neighbours with the same state
    merged: list[list] = []
    for a, b, st, nm, ln in out:
        m = merged[-1] if merged else None
        if m and m[2] == st and m[3] == nm and m[1] == a and m[4] == ln:
            m[1] = b
        else:
            merged.append([a, b, st, nm, ln])
    return [tuple(m) for m in merged]


def buckets(segs) -> tuple[dict[str, float], dict[str, float]]:
    b = dict.fromkeys(STATES, 0.0)
    tools: dict[str, float] = defaultdict(float)
    for a, z, st, nm in segs:
        b[st] += z - a
        if st == "tool":
            tools[nm] += z - a
    return b, dict(tools)


# ---------------------------------------------------------------- store access


class NoSpans(Exception):
    pass


def load_threads(
    con: sqlite3.Connection,
    lo: float,
    hi: float,
    long_wait: float,
    project: str | None = None,
    session: str | None = None,
) -> list[dict]:
    have = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='spans'").fetchone()
    if not have:
        raise NoSpans("this store has no spans table yet: run `tix ingest --respan` first")
    rows = con.execute(
        "SELECT sid, t0, t1, kind, name, ref, detail FROM spans WHERE t1 >= ? AND t0 <= ?",
        (iso(lo), iso(hi)),
    ).fetchall()
    by: dict[str, list[TSpan]] = defaultdict(list)
    for r in rows:
        by[r["sid"]].append(
            TSpan(
                epoch(r["t0"]),
                epoch(r["t1"]),
                r["kind"],
                r["name"],
                json.loads(r["detail"]) if r["detail"] else {},
                None,
                r["ref"],
            )
        )
    if not by:
        return []
    meta = {}
    for r in con.execute(
        "SELECT sid, parent_sid, kind, project, title, started, ended FROM sessions"
    ):
        meta[r["sid"]] = r
    threads: list[dict[str, Any]] = []
    for sid, sps in by.items():
        m = meta.get(sid)
        if m is None or not m["started"] or not m["ended"]:
            continue
        t_lo, t_hi = max(epoch(m["started"]), lo), min(epoch(m["ended"]), hi)
        for sp in sps:
            sp.full_len = sp.t1 - sp.t0
        segs = partition(sps, t_lo, t_hi, long_wait)
        if not segs:
            continue
        b, tools = buckets(segs)
        threads.append(
            {
                "sid": sid,
                "parent": m["parent_sid"],
                "kind": m["kind"],
                "project": m["project"],
                "title": m["title"],
                "t0": t_lo,
                "wall": t_hi - t_lo,
                "b": b,
                "tools": tools,
                "segs": segs,
                "spans": sps,
            }
        )
    tmap = {t["sid"]: t for t in threads}
    for t in threads:
        p = t["parent"]
        t["root"] = t["sid"]
        while p in tmap and tmap[p]["sid"] != t["root"]:
            t["root"] = p
            p = tmap[p]["parent"]
        if not t["project"]:
            q = t["parent"]
            t["project"] = (meta[q]["project"] if q in meta else None) or None
    if project:
        keep = {t["root"] for t in threads if t["project"] == project}
        threads = [t for t in threads if t["root"] in keep]
    if session:
        keep = {
            t["root"]
            for t in threads
            if session in (t["sid"].split(":", 1)[-1], t["sid"])
            or t["sid"].split(":", 1)[-1].startswith(session)
        }
        threads = [t for t in threads if t["root"] in keep]
    return threads


MIN_OWN_SHARE = 0.05


def intervals_doc(threads: list[dict], lo: float, hi: float, long_wait: float) -> dict:
    """The exclusive partition of every thread, for renderers. States: inference, tool,
    subagent, wait_background, wait_s, wait_other, harness, gap."""
    out = []
    for t in sorted(threads, key=lambda t: (t["root"], t["t0"], t["sid"])):
        merged: list[list] = []
        for a, b, st, nm in t["segs"]:
            st = "wait_s" if st.startswith("wait_s") else st
            if merged and merged[-1][2] == st and merged[-1][3] == nm and merged[-1][1] == a:
                merged[-1][1] = b
            else:
                merged.append([a, b, st, nm])
        out.append(
            {
                "sid": t["sid"],
                "parent": t["parent"],
                "root": t["root"],
                "kind": t["kind"],
                "service": t["sid"].split(":", 1)[0],
                "project": t["project"],
                "title": t["title"],
                "t0": round(t["t0"], 3),
                "t1": round(t["t0"] + t["wall"], 3),
                "intervals": [[round(a, 3), round(b, 3), st, nm] for a, b, st, nm in merged],
            }
        )
    return {
        "window": {
            "since": iso(lo),
            "until": iso(hi),
            "since_epoch": lo,
            "until_epoch": hi,
            "long_wait_s": long_wait,
        },
        "threads": out,
    }


def util_ratio(b: dict[str, float], wall: float | None = None) -> float | None:
    """inference / (inference + tool + subagent + wait_background). With wall given, None
    when that own-turn time is under 5% of it: the thread was mostly idle, the ratio is noise."""
    den = b["inference"] + b["tool"] + b["subagent"] + b["wait_background"]
    if den <= 0 or (wall is not None and den < MIN_OWN_SHARE * wall):
        return None
    return b["inference"] / den


def add_into(dst: dict[str, float], src: dict[str, float]) -> None:
    for k, v in src.items():
        dst[k] = dst.get(k, 0.0) + v


def aggregate(threads: list[dict], by: str) -> list[dict]:
    """Rows for the report. by: thread | session | project."""
    if by == "thread":
        rows: list[dict[str, Any]] = [dict(t, depth=0, tree_inf=None, n=1) for t in threads]
        tmap = {t["sid"]: t for t in rows}
        kids: dict[str, list] = defaultdict(list)  # keyed by parent sid
        roots = []
        for t in rows:
            if t["parent"] in tmap:
                kids[t["parent"]].append(t)
            else:
                roots.append(t)

        def tree_inf(t):
            return t["b"]["inference"] + sum(tree_inf(c) for c in kids.get(t["sid"], []))

        out: list[dict] = []

        def walk(t, depth):
            t["depth"] = depth
            t["tree_inf"] = tree_inf(t) if kids.get(t["sid"]) else None
            out.append(t)
            for c in sorted(kids.get(t["sid"], []), key=lambda c: c["t0"]):
                walk(c, depth + 1)

        for r in sorted(roots, key=lambda t: -t["wall"]):
            walk(r, 0)
        return out
    groups: dict[str, dict] = {}
    for t in threads:
        key = t["root"] if by == "session" else (t["project"] or "?")
        g = groups.setdefault(
            key,
            {
                "sid": key,
                "depth": 0,
                "wall": 0.0,
                "b": dict.fromkeys(STATES, 0.0),
                "tools": {},
                "n": 0,
                "title": None,
                "project": t["project"],
                "t0": t["t0"],
                "tree_inf": None,
            },
        )
        g["wall"] += t["wall"]
        g["n"] += 1
        add_into(g["b"], t["b"])
        add_into(g["tools"], t["tools"])
        if t["sid"] == key:
            g["title"] = t["title"]
    out = list(groups.values())
    for g in out:
        g["tree_inf"] = g["b"]["inference"]
    return sorted(out, key=lambda g: -g["wall"])


def _pct(x: float, wall: float) -> str:
    if wall <= 0:
        return "-"
    p = 100 * x / wall
    return f"{p:.1f}" if 0 < p < 1 else f"{p:.0f}"


def render(rows: list[dict], by: str, long_wait: float, titles: bool = True) -> list[list[str]]:
    lab = "agent-min" if by != "thread" else "wall-min"
    header = [
        "thread" if by == "thread" else by,
        lab,
        "inf%",
        "tool%",
        "top tools",
        "sub%",
        "bg%",
        f"S<={long_wait / 60:g}m%",
        f"S>{long_wait / 60:g}m%",
        "oth+gap%",
        "util%",
        "tree-inf-min",
    ]
    if titles:
        header.append("title")
    table = [header]
    for r in rows:
        b, w = r["b"], r["wall"]
        top = sorted(r["tools"].items(), key=lambda kv: -kv[1])[:2]
        u = util_ratio(b, w)
        name = r["sid"].split(":", 1)[-1]
        if by == "thread":
            name = "  " * r["depth"] + (name[:14] if r["depth"] else name[:8])
        elif by == "session":
            name = name[:8]
        row = [
            name,
            f"{w / 60:.1f}",
            _pct(b["inference"], w),
            _pct(b["tool"], w),
            " ".join(f"{n.removeprefix('mcp__')[:14]}:{_pct(v, w)}" for n, v in top),
            _pct(b["subagent"], w),
            _pct(b["wait_background"], w),
            _pct(b["wait_s_short"], w),
            _pct(b["wait_s_long"], w),
            _pct(b["wait_other"] + b["harness"] + b["gap"], w),
            "-" if u is None else f"{100 * u:.0f}",
            "" if r["tree_inf"] is None else f"{r['tree_inf'] / 60:.1f}",
        ]
        if titles:
            row.append((r["title"] or "")[:30] if by != "project" else "")
        table.append(row)
    return table


def run(a, con: sqlite3.Connection) -> int:
    from .cli import _table  # shared plain-text table printer

    now = dt.datetime.now(dt.UTC).timestamp()
    hi = epoch(a.until) if a.until else now
    if a.since:
        lo = epoch(a.since)
    else:
        lo = hi - 86400 * (a.days if a.days else 7)
    long_wait = a.long_wait * 60
    try:
        threads = load_threads(con, lo, hi, long_wait, a.project, a.session)
    except NoSpans as e:
        print(e, file=sys.stderr)
        return 2
    threads = [t for t in threads if t["wall"] >= a.min_wall * 60]
    if not threads:
        print(
            f"no spans between {iso(lo)} and {iso(hi)}"
            " (sessions parsed before spans existed need `tix ingest --respan`)",
            file=sys.stderr,
        )
        return 0
    if a.intervals or a.trace or a.gantt:
        if a.gantt:
            from . import gantt

            gantt.write(a.gantt, intervals_doc(threads, lo, hi, long_wait))
            print(f"{len(threads)} threads -> {a.gantt}", file=sys.stderr)
        if a.intervals:
            with open(a.intervals, "w") as f:
                json.dump(intervals_doc(threads, lo, hi, long_wait), f, separators=(",", ":"))
            print(f"{len(threads)} threads -> {a.intervals}", file=sys.stderr)
        if a.trace:
            from . import trace

            try:
                n = trace.write(a.trace, threads, lo, hi, a.trace_max_events)
            except trace.TooBig as e:
                print(e, file=sys.stderr)
                return 2
            print(f"{n} trace events -> {a.trace}", file=sys.stderr)
        return 0
    rows = aggregate(threads, a.by)
    if a.json:
        for r in rows:
            print(
                json.dumps(
                    {
                        "sid": r["sid"],
                        "by": a.by,
                        "parent": r.get("parent"),
                        "kind": r.get("kind"),
                        "project": r.get("project"),
                        "depth": r["depth"],
                        "threads": r["n"],
                        "wall_s": round(r["wall"], 3),
                        "seconds": {k: round(v, 3) for k, v in r["b"].items()},
                        "tools_s": {k: round(v, 3) for k, v in sorted(r["tools"].items())},
                        "util": util_ratio(r["b"]),
                        "tree_inference_s": r["tree_inf"],
                    }
                )
            )
        return 0
    table = render(rows, a.by, long_wait, titles=not a.no_titles)
    _table(table[1:], table[0])
    tot = defaultdict(float)
    for t in threads:
        tot["wall"] += t["wall"]
        add_into(tot, t["b"])
    print(
        f"\n{len(threads)} threads, {tot['wall'] / 60:.0f} thread-min in window; "
        "percentages are of each row's own time; tree-inf-min is agent-minutes (parallel threads add up)."
    )
    return 0
