"""Dollar reports: usage ($ by project/session/model/window), quota calibration, wakes."""

from __future__ import annotations

import datetime as dt
import sys
from collections import defaultdict

from . import pricing

# Subagent transcripts (kind='subagent') are attributed to their parent session (p).
FROM = "FROM usage u JOIN sessions s ON s.sid = u.sid LEFT JOIN sessions p ON p.sid = s.parent_sid"
ROOT_KIND = "coalesce(p.kind, s.kind)"
LOOP = "CASE WHEN s.kind = 'subagent' THEN 'subagent' ELSE 'main' END"
HEADLESS = f"CASE WHEN {ROOT_KIND} = 'sdk' THEN 'headless' ELSE 'interactive' END"
GROUPS = {
    "project": "coalesce(p.project, s.project, '(unmapped)')",
    "session": "substr(coalesce(p.native_id, s.native_id), 1, 8)",
    "model": "coalesce(u.model, '?')",
    "service": "s.service",
    "effort": "coalesce(u.effort, '-')",
    "kind": "s.kind",
    "loop": LOOP,
    "headless": HEADLESS,
    "host": "coalesce(s.host, '-')",
    "day": "substr(u.ts, 1, 10)",
    "hour": "substr(u.ts, 1, 13)",
}
HEADLESS_MODES = ("include", "exclude", "only")


def headless_where(mode: str) -> str | None:
    if mode == "exclude":
        return f"{ROOT_KIND} IS NOT 'sdk'"
    if mode == "only":
        return f"{ROOT_KIND} = 'sdk'"
    return None


def window_cost(con, a: str, b: str, headless: str = "include", model_like: str | None = None):
    """(total $, main $, subagent $, calls) of usage with a <= ts < b."""
    where, args = ["u.ts >= ?", "u.ts < ?"], [a, b]
    if h := headless_where(headless):
        where.append(h)
    if model_like:
        where.append("u.model LIKE ?")
        args.append(f"%{model_like}%")
    tot = main = sub = 0.0
    n = 0
    for r in con.execute(
        f"SELECT u.model, {LOOP}, count(*), sum(u.input), sum(u.output), sum(u.cache_read),"
        f" sum(u.cache_write) {FROM} WHERE {' AND '.join(where)} GROUP BY 1, 2",
        args,
    ):
        c = pricing.cost(r[0], r[3] or 0, r[4] or 0, r[5] or 0, r[6] or 0)
        n += r[2]
        if c is None:
            continue
        tot += c
        if r[1] == "subagent":
            sub += c
        else:
            main += c
    return tot, main, sub, n


def usage_rows(con, by, since, until=None, service=None, headless="include", model_like=None):
    cols = [GROUPS[b] for b in by]
    where, args = ["u.ts >= ?"], [since]
    if until:
        where.append("u.ts < ?")
        args.append(until)
    if service:
        where.append("s.service = ?")
        args.append(service)
    if h := headless_where(headless):
        where.append(h)
    if model_like:
        where.append("u.model LIKE ?")
        args.append(f"%{model_like}%")
    w = " AND ".join(where)
    sel = "".join(c + ", " for c in cols)
    q = (
        f"SELECT {sel}u.model, {LOOP}, count(*), sum(u.input), sum(u.cache_read),"
        f" sum(u.cache_write), sum(u.output) {FROM} WHERE {w}"
        f" GROUP BY {sel}u.model, {LOOP}"
    )
    n = len(by)
    agg: dict = defaultdict(
        lambda: {"calls": 0, "in": 0, "cr": 0, "cw": 0, "out": 0, "main": 0.0, "sub": 0.0}
    )
    unpriced: dict[str, int] = defaultdict(int)
    for r in con.execute(q, args):
        key = tuple(r[:n])
        model, loop = r[n], r[n + 1]
        d = agg[key]
        d["calls"] += r[n + 2]
        i, cr, cw, o = (r[n + 3] or 0), (r[n + 4] or 0), (r[n + 5] or 0), (r[n + 6] or 0)
        d["in"] += i
        d["cr"] += cr
        d["cw"] += cw
        d["out"] += o
        c = pricing.cost(model, i, o, cr, cw)
        if c is None:
            unpriced[model or "?"] += i + cr + cw + o
        else:
            d["sub" if loop == "subagent" else "main"] += c
    grp = f" GROUP BY {sel.rstrip(', ')}" if n else ""
    sess = {
        tuple(r[:n]): r[n]
        for r in con.execute(
            f"SELECT {sel}count(DISTINCT coalesce(p.sid, s.sid)) {FROM} WHERE {w}{grp}", args
        )
    }
    return agg, sess, unpriced


# ------------------------------------------------------------- calibration


def _print_table(rows, header, out):
    cells = [header] + [[str(c) for c in r] for r in rows]
    w = [max(len(r[i]) for r in cells) for i in range(len(header))]
    for j, r in enumerate(cells):
        print("  ".join(c.ljust(w[i]) for i, c in enumerate(r)).rstrip(), file=out)
        if j == 0:
            print("  ".join("-" * x for x in w), file=out)


def calibrate(con, bar="all", out=sys.stdout):
    """$ per 1% of the weekly bar, per plan tier, with headless sessions included and excluded.

    The bar is whole-percent, so a movement d has true value in (d-1, d+1): we print the
    point estimate $/d plus the range [$/(d+1)-$/(d-1)].
    """
    from .quota import plan_at

    col = "week_all" if bar == "all" else "week_fable"
    model_like = None if bar == "all" else "fable"
    rows = con.execute(
        f"SELECT at, {col}, week_start FROM quota WHERE {col} IS NOT NULL ORDER BY at"
    ).fetchall()
    if not rows:
        print("no quota readings; run `tix ingest --only quota`", file=out)
        return
    print(f"Quota calibration, bar={bar}. Costs: {pricing.ASSUMED}", file=out)
    print("Whole-percent bar: figure is point estimate [rounding range].\n", file=out)

    def fmt(cost, d):
        if d <= 0:
            return "-"
        hi = f"{cost / (d - 1):,.2f}" if d > 1 else "inf"
        return f"${cost / d:,.2f} [{cost / (d + 1):,.2f}-{hi}]"

    print(
        "== Cumulative since the bar last reset (the quota-per-task report's method) ==", file=out
    )
    table = []
    seg_start, seg_pct, prev = None, 0.0, None
    for at, pct, ws in rows:
        if prev is None:
            seg_start, seg_pct = ws or at, 0.0
        elif pct < prev - 5:
            seg_start, seg_pct = at, pct  # early reset: count from the first reading after it
            print(
                f"  (bar reset between readings: {prev:g}% -> {pct:g}%, counting from {at})",
                file=out,
            )
        prev = pct
        d = pct - seg_pct
        if d <= 0 or not seg_start:
            continue
        ci = window_cost(con, seg_start, at, "include", model_like)[0]
        ce = window_cost(con, seg_start, at, "exclude", model_like)[0]
        table.append(
            [
                at,
                plan_at(at)[0],
                f"{pct:g}",
                seg_start[:16],
                f"{ci:,.0f}",
                f"{ce:,.0f}",
                fmt(ci, d),
                fmt(ce, d),
            ]
        )
    _print_table(
        table,
        [
            "reading(UTC)",
            "plan",
            "bar%",
            "counted from",
            "$ all",
            "$ no-headless",
            "$/% all",
            "$/% no-headless",
        ],
        out,
    )

    print("\n== Between consecutive readings, same reset week ==", file=out)
    table = []
    pool: dict[str, list[float]] = {}
    for (a, pa, wa), (b, pb, wb) in zip(rows, rows[1:], strict=False):
        if wa != wb:
            continue
        d = pb - pa
        if d < 0:
            continue
        ci = window_cost(con, a, b, "include", model_like)[0]
        ce = window_cost(con, a, b, "exclude", model_like)[0]
        plan = plan_at(a)[0]
        table.append(
            [a, b, plan, f"{pa:g}->{pb:g}", f"{ci:,.1f}", f"{ce:,.1f}", fmt(ci, d), fmt(ce, d)]
        )
        if d > 0:
            p = pool.setdefault(plan, [0.0, 0.0, 0.0])
            p[0] += d
            p[1] += ci
            p[2] += ce
    _print_table(
        table,
        ["from", "to", "plan", "bar", "$ all", "$ no-headless", "$/% all", "$/% no-headless"],
        out,
    )
    if pool:
        print("\n== Pooled per plan tier (sum $ / sum bar movement) ==", file=out)
        for plan, (d, ci, ce) in pool.items():
            print(
                f"  {plan}: {d:g}% moved; ${ci / d:,.2f}/% all, ${ce / d:,.2f}/% excluding headless",
                file=out,
            )
    print(
        "\nHeadless test: if `claude -p` draws a separate pool (unverified claim, since 2026-06-15),"
        " the no-headless $/% should be steadier across windows than all-sessions. Needs many"
        " hourly readings; plan boundary is an assumption (see quota.PLANS_DEFAULT).",
        file=out,
    )


# ------------------------------------------------------------------ wakes

OVER_CTX = 300_000


def wakes(con, since, until=None, session=None, min_cost=5.0, calls=False, out=sys.stdout):
    where, args = ["u.ts >= ?", "s.service = 'claude-code'"], [since]
    if until:
        where.append("u.ts < ?")
        args.append(until)
    if session:
        where.append("coalesce(p.native_id, s.native_id) LIKE ?")
        args.append(session + "%")
    w = " AND ".join(where)
    root = "coalesce(p.native_id, s.native_id)"
    ctx = "(u.input + u.cache_read + u.cache_write)"
    per: dict = defaultdict(lambda: defaultdict(lambda: {"$": 0.0, "calls": 0, "turns": set()}))
    maxctx: dict = defaultdict(int)
    title: dict = {}
    for r in con.execute(
        f"SELECT {root}, coalesce(u.turn_kind, '?'), u.turn, u.model, {ctx}, u.input, u.output,"
        f" u.cache_read, u.cache_write, p.title, s.title, s.kind {FROM} WHERE {w}",
        args,
    ):
        rid, kind, turn, model, c_, i, o, cr, cw = r[:9]
        c = pricing.cost(model, i or 0, o or 0, cr or 0, cw or 0) or 0.0
        e = per[rid][kind]
        e["$"] += c
        e["calls"] += 1
        e["turns"].add(turn)
        if r[11] != "subagent":
            maxctx[rid] = max(maxctx[rid], c_ or 0)
            title.setdefault(rid, r[10])
        else:
            title.setdefault(rid, r[9])
    totals = {rid: sum(e["$"] for e in ks.values()) for rid, ks in per.items()}
    shown = [
        rid
        for rid in sorted(totals, key=lambda k: -totals[k])
        if totals[rid] >= (0 if session else min_cost)
    ]
    for rid in shown:
        flag = "  ** CONTEXT > 300k **" if maxctx[rid] > OVER_CTX else ""
        print(
            f"== {rid[:8]}  ${totals[rid]:,.2f}  max main ctx {maxctx[rid] / 1e3:,.0f}k{flag}"
            f"  {(title.get(rid) or '')[:60]}",
            file=out,
        )
        rows = []
        for kind, e in sorted(per[rid].items(), key=lambda kv: -kv[1]["$"]):
            nt = len({t for t in e["turns"] if t is not None})
            rows.append(
                [
                    kind,
                    f"${e['$']:,.2f}",
                    f"{100 * e['$'] / totals[rid]:.0f}%",
                    nt,
                    e["calls"],
                    f"${e['$'] / max(nt, 1):,.2f}",
                ]
            )
        _print_table(rows, ["started by", "$", "share", "turns", "calls", "$/turn"], out)
        print(file=out)
    if calls and session and shown:
        print("== per call (main loop): ts, model, context, $, started-by ==", file=out)
        for r in con.execute(
            f"SELECT u.ts, u.model, {ctx}, u.input, u.output, u.cache_read, u.cache_write,"
            f" u.turn_kind, u.turn {FROM} WHERE {w} AND s.kind != 'subagent' ORDER BY u.ts",
            args,
        ):
            c = pricing.cost(r[1], r[3] or 0, r[4] or 0, r[5] or 0, r[6] or 0) or 0.0
            print(
                f"{r[0][:19]}  {(r[1] or '')[7:]:<12} ctx {r[2] / 1e3:7.1f}k  ${c:6.3f}"
                f"  turn {r[8]} {r[7]}",
                file=out,
            )
    if not shown:
        print(f"no sessions >= ${min_cost}; lower --min-cost", file=out)


def now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S")


# ------------------------------------------------------------ status export


def export_status(con, days=14) -> dict:
    """Small aggregate JSON for org-web (pushed to the status endpoint; no transcript text)."""
    since = (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")

    def rows(by, **kw):
        agg, sess, unpriced = usage_rows(con, by, since, service="claude-code", **kw)
        out = []
        for k, d in agg.items():
            out.append(
                {
                    **dict(zip(by, k, strict=True)),
                    "usd": round(d["main"] + d["sub"], 2),
                    "main_usd": round(d["main"], 2),
                    "subagent_usd": round(d["sub"], 2),
                    "calls": d["calls"],
                    "sessions": sess.get(k, 0),
                }
            )
        return sorted(out, key=lambda r: -r["usd"])

    q = con.execute(
        "SELECT at, week_all, week_fable, resets FROM quota WHERE week_all IS NOT NULL ORDER BY at DESC LIMIT 1"
    ).fetchone()
    heavy = []
    for r in con.execute(
        f"SELECT coalesce(p.native_id, s.native_id), max(CASE WHEN s.kind != 'subagent'"
        f" THEN u.input + u.cache_read + u.cache_write END) {FROM} WHERE u.ts >= ? AND s.service = 'claude-code'"
        f" GROUP BY 1",
        (since,),
    ):
        if (r[1] or 0) > OVER_CTX:
            heavy.append({"session": r[0][:8], "max_ctx": r[1]})
    ids = {h["session"] for h in heavy}
    agg, _, _ = usage_rows(con, ["session"], since, service="claude-code")
    top = sorted(agg.items(), key=lambda kv: -(kv[1]["main"] + kv[1]["sub"]))[:10]
    return {
        "generated_at": now(),
        "window_days": days,
        "prices": pricing.ASSUMED,
        "by_day": rows(["day"]),
        "by_project": rows(["project"])[:25],
        "by_model": rows(["model"]),
        "top_sessions": [
            {
                "session": k[0],
                "usd": round(d["main"] + d["sub"], 2),
                "subagent_usd": round(d["sub"], 2),
                "ctx_over_300k": k[0] in ids,
            }
            for k, d in top
        ],
        "quota_latest": dict(q) if q else None,
    }
