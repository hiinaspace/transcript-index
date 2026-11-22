"""Chrome Trace Event export of raw spans, for Perfetto (ui.perfetto.dev).

One pid per root session. Per thread: a main lane (inference, tools, waits), overflow lanes
where slices partially overlap (parallel tool batches), and background-job lanes. Slices on one
lane are properly nested or disjoint. No transcript text goes in: names are models, tool names
and wait names; args carry span details.
"""

from __future__ import annotations

import json
from collections import defaultdict

AGENT_TOOLS = {"Agent", "Task"}
NOTIFY_WAITS = {"task notification", "agent/subagent message"}


class TooBig(Exception):
    pass


def pack(items: list[tuple[int, int]]) -> list[int]:
    """Assign each (ts, end) slice a lane so that no two on one lane partially overlap
    (nesting and touching are fine). Returns the lane index per item."""
    order = sorted(range(len(items)), key=lambda i: (items[i][0], -items[i][1], i))
    stacks: list[list[int]] = []
    lane = [0] * len(items)
    for i in order:
        ts, end = items[i]
        for li, st in enumerate(stacks):
            while st and st[-1] <= ts:
                st.pop()
            if not st or end <= st[-1]:
                st.append(end)
                lane[i] = li
                break
        else:
            stacks.append([end])
            lane[i] = len(stacks) - 1
    return lane


def _short(sid: str, root: bool) -> str:
    n = sid.split(":", 1)[-1]
    return n[:8] if root else n[:14]


def _wait_cat(name: str | None) -> str:
    if name == "S message":
        return "wait_s"
    return "wait_background" if name in NOTIFY_WAITS else "wait_other"


def _us(t: float, origin: float) -> int:
    return round((t - origin) * 1e6)


def build(threads: list[dict], lo: float, hi: float, max_events: int = 300_000) -> list[dict]:
    if not threads:
        return []
    n_spans = sum(len(t["spans"]) for t in threads)
    if n_spans > max_events:
        raise TooBig(
            f"{n_spans} spans in {len(threads)} threads is too many for one trace "
            f"(limit {max_events}); narrow it with --session or a shorter window"
        )
    origin = max(lo, min(t["t0"] for t in threads))
    end_all = min(hi, max(t["t0"] + t["wall"] for t in threads))
    meta: list[dict] = []
    ev: list[dict] = []
    by_root: dict[str, list[dict]] = defaultdict(list)
    for t in threads:
        by_root[t["root"]].append(t)
    roots = sorted(by_root, key=lambda r: min(t["t0"] for t in by_root[r]))
    slices: dict[str, list[dict]] = {}  # sid -> its X events
    spawns: list[tuple[dict, str, dict]] = []  # (parent X event, child sid, span detail)
    for pid, root in enumerate(roots, 1):
        group = sorted(by_root[root], key=lambda t: (t["sid"] != root, t["t0"], t["sid"]))
        top = next((t for t in group if t["sid"] == root), group[0])
        meta.append(
            {
                "ph": "M",
                "name": "process_name",
                "pid": pid,
                "tid": 0,
                "args": {"name": f"{_short(root, True)} {top['title'] or ''}".strip()},
            }
        )
        meta.append(
            {
                "ph": "M",
                "name": "process_sort_index",
                "pid": pid,
                "tid": 0,
                "args": {"sort_index": pid},
            }
        )
        next_tid = 1
        for t in group:
            base = _short(t["sid"], t["sid"] == root)
            main, bg = [], []
            for sp in t["spans"]:
                a, b = max(sp.t0, origin), min(sp.t1, end_all)
                if (
                    sp.kind == "harness"
                    or a > end_all
                    or sp.t1 < origin
                    or (b <= a and sp.t1 > sp.t0)
                ):
                    continue
                ts = _us(a, origin)
                end = max(_us(b, origin), ts + 1)
                args = dict(sp.detail or {})
                if sp.ref:
                    args["ref"] = sp.ref
                if sp.kind == "inference":
                    item = (ts, end, sp.name or "?", "inference", args)
                elif sp.kind == "tool":
                    item = (ts, end, sp.name or "?", "tool", args)
                elif sp.kind == "wait":
                    args["wait"] = sp.name
                    item = (ts, end, f"wait: {sp.name}", _wait_cat(sp.name), args)
                elif sp.kind == "background":
                    item = (ts, end, f"bg {sp.name}", "background", args)
                    bg.append(item)
                    continue
                else:
                    continue
                main.append((item, sp))
            lanes_out: list[tuple[str, list]] = []
            lane_idx = pack([(m[0][0], m[0][1]) for m in main])
            for li in range(max(lane_idx, default=-1) + 1):
                lanes_out.append((base if li == 0 else f"{base} ∥{li + 1}", []))
            if not lanes_out:
                lanes_out.append((base, []))
            for (item, sp), li in zip(main, lane_idx, strict=True):
                lanes_out[li][1].append((item, sp))
            bg_idx = pack([(b[0], b[1]) for b in bg])
            bg_start = len(lanes_out)
            for li in range(max(bg_idx, default=-1) + 1):
                lanes_out.append((f"{base} bg" if li == 0 else f"{base} bg ∥{li + 1}", []))
            for item, li in zip(bg, bg_idx, strict=True):
                lanes_out[bg_start + li][1].append((item, None))
            slices[t["sid"]] = []
            for name, members in lanes_out:
                tid = next_tid
                next_tid += 1
                meta.append(
                    {
                        "ph": "M",
                        "name": "thread_name",
                        "pid": pid,
                        "tid": tid,
                        "args": {"name": name},
                    }
                )
                meta.append(
                    {
                        "ph": "M",
                        "name": "thread_sort_index",
                        "pid": pid,
                        "tid": tid,
                        "args": {"sort_index": tid},
                    }
                )
                for item, sp in members:
                    ts, end, nm, cat, args = item
                    e = {
                        "ph": "X",
                        "name": nm,
                        "cat": cat,
                        "pid": pid,
                        "tid": tid,
                        "ts": ts,
                        "dur": end - ts,
                        "args": args,
                    }
                    ev.append(e)
                    slices[t["sid"]].append(e)
                    if sp is not None and sp.kind == "tool" and sp.name in AGENT_TOOLS and sp.ref:
                        spawns.append((e, sp.ref, args))
        ev.extend(_counter(pid, by_root[root], origin, end_all))
    flow = 0
    for parent_e, child, _args in spawns:
        kids = slices.get(child)
        if not kids:
            continue
        first = min(kids, key=lambda e: (e["ts"], e["pid"], e["tid"]))
        flow += 1
        ev.append(
            {
                "ph": "s",
                "id": flow,
                "name": "spawn",
                "cat": "flow",
                "pid": parent_e["pid"],
                "tid": parent_e["tid"],
                "ts": parent_e["ts"],
            }
        )
        ev.append(
            {
                "ph": "f",
                "bp": "e",
                "id": flow,
                "name": "spawn",
                "cat": "flow",
                "pid": first["pid"],
                "tid": first["tid"],
                "ts": first["ts"],
            }
        )
    for i, e in enumerate(ev):
        e["_i"] = i
    ev.sort(key=lambda e: (e["ts"], e["_i"]))
    for e in ev:
        del e["_i"]
    out = meta + ev
    if len(out) > max_events:
        raise TooBig(f"{len(out)} trace events (limit {max_events}); narrow it with --session")
    return out


def _counter(pid: int, group: list[dict], origin: float, end_all: float) -> list[dict]:
    """Threads currently in inference / in a tool, from the exclusive partition, at transitions."""
    deltas: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    for t in group:
        for a, b, st, _nm in t["segs"]:
            k = 0 if st == "inference" else 1 if st == "tool" else None
            if k is None:
                continue
            a, b = max(a, origin), min(b, end_all)
            if b > a:
                deltas[_us(a, origin)][k] += 1
                deltas[_us(b, origin)][k] -= 1
    out, cur, last = [], [0, 0], None
    for ts in sorted(deltas):
        cur = [cur[0] + deltas[ts][0], cur[1] + deltas[ts][1]]
        if cur != last:
            out.append(
                {
                    "ph": "C",
                    "name": "threads busy",
                    "pid": pid,
                    "tid": 0,
                    "ts": ts,
                    "args": {"inference": cur[0], "tools": cur[1]},
                }
            )
            last = list(cur)
    return out


def write(path: str, threads: list[dict], lo: float, hi: float, max_events: int) -> int:
    events = build(threads, lo, hi, max_events)
    with open(path, "w") as f:
        json.dump({"traceEvents": events, "displayTimeUnit": "ms"}, f, separators=(",", ":"))
    return len(events)
