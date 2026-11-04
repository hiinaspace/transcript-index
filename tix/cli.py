"""tix — query S's transcript index.

tix ingest [--only claude-code,codex,claude-ai,chatgpt,agentsview] [--force]
tix usage  [--days 14 | --since DATE] [--by project,model] [--weekly] [--service S]
tix search PHRASE [--service S] [--owner] [--no-tools] [--since DATE] [-n 20]
tix words  [--since DATE] [--project P] [--service S] [--jsonl]
tix stats
tix sql "SELECT ..."
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys

from . import db

SERVICES_NO_TOKENS = "claude-ai, duet, chatgpt (exports carry no token counts)"


def _since(a) -> str:
    if getattr(a, "since", None):
        return a.since
    days = getattr(a, "days", None)
    if days:
        return (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    return "0000"


def _h(n) -> str:
    n = n or 0
    for unit, d in (("G", 1e9), ("M", 1e6), ("k", 1e3)):
        if abs(n) >= d:
            return f"{n / d:.1f}{unit}"
    return str(int(n))


def _table(rows: list[list], header: list[str]) -> None:
    cells = [header] + [[("" if c is None else str(c)) for c in r] for r in rows]
    w = [max(len(r[i]) for r in cells) for i in range(len(header))]
    for j, r in enumerate(cells):
        print(
            "  ".join(
                c.ljust(w[i]) if i == 0 or not c[:1].isdigit() else c.rjust(w[i])
                for i, c in enumerate(r)
            ).rstrip()
        )
        if j == 0:
            print("  ".join("-" * x for x in w))


def cmd_ingest(a):
    from .ingest import run

    con = db.connect(a.db)
    only = set(a.only.split(",")) if a.only else None
    run(con, only=only, force=a.force, workers=a.workers)


GROUPS = {
    "project": "coalesce(s.project, '(unmapped)')",
    "model": "coalesce(u.model, '?')",
    "service": "s.service",
    "effort": "coalesce(u.effort, '-')",
    "kind": "s.kind",
    "host": "coalesce(s.host, '-')",
    "day": "substr(u.ts, 1, 10)",
}


def cmd_usage(a):
    con = db.connect(a.db, readonly=True)
    by = [x.strip() for x in a.by.split(",") if x.strip()]
    for b in by:
        if b not in GROUPS:
            sys.exit(f"--by: unknown {b!r}; choose from {', '.join(GROUPS)}")
    cols = [GROUPS[b] for b in by]
    if a.weekly:
        cols.insert(0, "strftime('%G-W%V', substr(u.ts,1,19))")
        by.insert(0, "week")
    where, args = ["u.ts >= ?"], [_since(a)]
    if a.until:
        where.append("u.ts < ?")
        args.append(a.until)
    if a.service:
        where.append("s.service = ?")
        args.append(a.service)
    sel = ", ".join(cols)
    q = (
        f"SELECT {sel}, count(DISTINCT u.sid), count(*), sum(u.input), sum(u.cache_read),"
        f" sum(u.cache_write), sum(u.output),"
        f" sum(u.input + u.cache_read + u.cache_write + u.output) AS total"
        f" FROM usage u JOIN sessions s ON s.sid = u.sid WHERE {' AND '.join(where)}"
        f" GROUP BY {sel} ORDER BY {'1, ' if a.weekly else ''}total DESC"
    )
    rows = con.execute(q, args).fetchall()
    n = len(by)
    out = [list(r[:n]) + [r[n], r[n + 1]] + [_h(x) for x in r[n + 2 :]] for r in rows[: a.limit]]
    tot = [sum(r[i] or 0 for r in rows) for i in range(n, n + 7)]
    out.append(["TOTAL"] + [""] * (n - 1) + tot[:2] + [_h(x) for x in tot[2:]])
    print(f"Token usage since {_since(a)[:10]}" + (f" ({a.service})" if a.service else ""))
    _table(
        out, by + ["sessions", "responses", "input", "cache_read", "cache_write", "output", "total"]
    )
    print(
        "\ninput = uncached input; output includes reasoning/thinking; "
        f"no token data for {SERVICES_NO_TOKENS}."
    )


def _fts_query(q: str, raw: bool) -> str:
    if raw:
        return q
    return '"' + q.replace('"', '""') + '"'


def cmd_search(a):
    con = db.connect(a.db, readonly=True)
    where, args = ["fts MATCH ?"], [_fts_query(a.phrase, a.raw)]
    if a.service:
        where.append("s.service IN (" + ",".join(["?"] * len(a.service.split(","))) + ")")
        args += a.service.split(",")
    if a.owner:
        where.append("m.owner = 1")
    if a.no_tools:
        where.append("m.kind IN ('text', 'thinking', 'notice')")
    if a.since:
        where.append("m.ts >= ?")
        args.append(a.since)
    q = (
        "SELECT m.sid, s.service, s.title, s.project, m.ts, m.role, m.kind, m.owner,"
        " snippet(fts, 0, '«', '»', '…', 14) AS snip"
        " FROM fts JOIN messages m ON m.id = fts.rowid JOIN sessions s ON s.sid = m.sid"
        f" WHERE {' AND '.join(where)} ORDER BY rank LIMIT ?"
    )
    try:
        rows = con.execute(q, [*args, a.scan]).fetchall()
    except sqlite3.OperationalError as e:
        sys.exit(f"search: {e} (use --raw for FTS5 syntax)")
    per: dict[str, dict] = {}
    for r in rows:
        d = per.setdefault(r["sid"], {"r": r, "hits": 0})
        d["hits"] += 1
    shown = list(per.values())[: a.n]
    if a.jsonl:
        for d in shown:
            r = d["r"]
            print(json.dumps({**dict(r), "hits": d["hits"]}, ensure_ascii=False))
        return
    by_svc: dict[str, int] = {}
    for d in per.values():
        by_svc[d["r"]["service"]] = by_svc.get(d["r"]["service"], 0) + 1
    svc = ", ".join(f"{k} {v}" for k, v in sorted(by_svc.items(), key=lambda kv: -kv[1]))
    print(f"{len(per)} sessions match {a.phrase!r} ({svc}); showing {len(shown)}, best hit each\n")
    for d in shown:
        r = d["r"]
        who = "S" if r["owner"] else r["role"]
        title = (r["title"] or "").replace("\n", " ")[:70]
        print(f"{(r['ts'] or '')[:10]}  {r['service']:<13} {r['project'] or '-':<22} {title}")
        print(f"    {r['sid']}  [{who}/{r['kind']}, {d['hits']} hit(s)]")
        print("    " + " ".join((r["snip"] or "").split()))
        print()


def cmd_words(a):
    con = db.connect(a.db, readonly=True)
    where, args = ["m.owner = 1", "m.ts >= ?"], [_since(a)]
    if a.project:
        where.append("s.project = ?")
        args.append(a.project)
    if a.service:
        where.append("s.service = ?")
        args.append(a.service)
    q = (
        "SELECT m.ts, s.service, s.project, m.sid, m.text FROM messages m"
        f" JOIN sessions s ON s.sid = m.sid WHERE {' AND '.join(where)} ORDER BY m.ts"
    )
    seen = set()
    for r in con.execute(q, args):
        key = r["text"].strip()[:500]
        if key in seen:  # forked threads and resumed sessions repeat turns
            continue
        seen.add(key)
        if a.jsonl:
            print(json.dumps(dict(r), ensure_ascii=False))
        else:
            print(f"--- {r['ts'][:16]} {r['service']} {r['project'] or '-'}")
            print(r["text"].strip())


def cmd_stats(a):
    con = db.connect(a.db, readonly=True)
    rows = con.execute(
        "SELECT s.source, s.service, count(*), sum(s.n_msgs), min(s.started), max(s.ended),"
        " (SELECT count(*) FROM messages m JOIN sessions s2 ON s2.sid=m.sid"
        "   WHERE m.owner=1 AND s2.source=s.source AND s2.service=s.service),"
        " (SELECT count(*) FROM usage u JOIN sessions s3 ON s3.sid=u.sid"
        "   WHERE s3.source=s.source AND s3.service=s.service),"
        " round(100.0*sum(s.project IS NOT NULL)/count(*))"
        " FROM sessions s GROUP BY 1, 2 ORDER BY 1, 2"
    ).fetchall()
    _table(
        [
            [
                r[0],
                r[1],
                r[2],
                r[3],
                (r[4] or "")[:10],
                (r[5] or "")[:10],
                r[6],
                r[7],
                f"{r[8]:.0f}%",
            ]
            for r in rows
        ],
        [
            "source",
            "service",
            "sessions",
            "messages",
            "first",
            "last",
            "S's msgs",
            "usage rows",
            "mapped",
        ],
    )


def cmd_sql(a):
    con = db.connect(a.db, readonly=True)
    cur = con.execute(a.query)
    hdr = [d[0] for d in cur.description or []]
    _table([list(r) for r in cur.fetchall()], hdr)


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="tix", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--db", default=str(db.DEFAULT_DB))
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("ingest")
    s.add_argument("--only")
    s.add_argument("--force", action="store_true")
    s.add_argument("--workers", type=int, default=6)
    s.set_defaults(f=cmd_ingest)

    s = sub.add_parser("usage", help="token usage grouped by project/model/...")
    s.add_argument("--days", type=int, default=14)
    s.add_argument("--since")
    s.add_argument("--until")
    s.add_argument("--by", default="project,model", help=",".join(GROUPS))
    s.add_argument("--weekly", action="store_true")
    s.add_argument("--service")
    s.add_argument("--limit", type=int, default=60)
    s.set_defaults(f=cmd_usage)

    s = sub.add_parser("search", help="full-text phrase search across all services")
    s.add_argument("phrase")
    s.add_argument("--raw", action="store_true", help="pass FTS5 query syntax through")
    s.add_argument("--service", help="comma list, e.g. chatgpt,codex")
    s.add_argument("--owner", action="store_true", help="only S's own typed messages")
    s.add_argument("--no-tools", action="store_true", help="skip tool calls/results")
    s.add_argument("--since")
    s.add_argument("-n", type=int, default=20)
    s.add_argument("--scan", type=int, default=2000)
    s.add_argument("--jsonl", action="store_true")
    s.set_defaults(f=cmd_search)

    s = sub.add_parser("words", help="S's own typed messages")
    s.add_argument("--since")
    s.add_argument("--days", type=int)
    s.add_argument("--project")
    s.add_argument("--service")
    s.add_argument("--jsonl", action="store_true")
    s.set_defaults(f=cmd_words)

    s = sub.add_parser("stats")
    s.set_defaults(f=cmd_stats)

    s = sub.add_parser("sql")
    s.add_argument("query")
    s.set_defaults(f=cmd_sql)

    a = p.parse_args(argv)
    a.f(a)


if __name__ == "__main__":
    main()
