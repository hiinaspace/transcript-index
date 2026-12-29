"""tix — query S's transcript index.

tix ingest [--only claude-code,codex,antigravity,claude-ai,chatgpt,agentsview] [--force] [--respan]
tix usage  [--days 14 | --since DATE] [--until T] [--by project,model|session,loop,headless,hour,..]
           [--weekly] [--service S] [--model M] [--headless include|exclude|only]   ($, assumed prices)
tix calibrate [--bar all|fable]     $ per 1% of weekly quota bar (needs `tix ingest --only quota`)
tix slow [--days 2] [--log FILE] [--refusals LOG]   slow or slowing tests and builds, long waits
tix wakes [SESSION] [--days 7] [--min-cost 5] [--calls]   $ by turn starter, ctx size
tix search PHRASE [--service S] [--owner] [--no-tools] [--since DATE] [-n 20] [--server URL]
tix push --to URL                  send changed sessions to a tix server
tix leaks [--all] | done ID | ignore ID | reopen ID | scan [--days 3]   secrets seen in transcripts
tix words  [--since DATE] [--project P] [--service S] [--jsonl]
tix util [--days 7 | --since T] [--until T] [--project P] [--session SID] [--by thread|session|project]
         [--min-wall MIN] [--long-wait MIN] [--json]     wall-time split per thread (needs spans)
tix states [--rebuild [--days N]]   materialized per-thread state partition (table `states`)
tix serve [--host H] [--port P]    local zoomable Gantt viewer
tix stats
tix sql "SELECT ..."
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

from . import db, find, pricing, report, slow
from .find import plain
from .query import BadRequest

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
    run(con, only=only, force=a.force, workers=a.workers, respan=a.respan, quick=a.quick)


LIVE_SOURCES = ("cc-jsonl", "codex-rollout", "agy-brain")


def cmd_hosts(a):
    """Set each live-log (and agentsview-recovered) session's host from the Syncthing origin of its file."""
    from collections import Counter

    from .hosts import HOST, Origins

    con = db.connect(a.db, readonly=a.dry_run)
    o = Origins()
    if not o.base:
        raise SystemExit("tix hosts: no Syncthing config with an API key found")
    srcs = (*LIVE_SOURCES, "agentsview")
    rows = con.execute(
        f"SELECT sid, host, file, source FROM sessions WHERE file IS NOT NULL AND source IN"
        f" ({','.join('?' * len(srcs))})",
        srcs,
    ).fetchall()
    moves: Counter = Counter()
    for i, (sid, old, f, src) in enumerate(rows):
        dev = o.device(f)
        if o.failed:
            raise SystemExit("tix hosts: Syncthing stopped answering; nothing more changed")
        if dev:
            new = o.name(dev)
        elif os.path.exists(f) and src != "agentsview":
            new = HOST  # here and unknown to Syncthing: made on this host
        else:
            # No record and no file (e.g. Codex's machine-local archive on another host):
            # "this host" would be a guess, so keep what the index has.
            moves[(old, "(unknown, kept)")] += 1
            continue
        moves[(old, new)] += 1
        if new != old and not a.dry_run:
            con.execute("UPDATE sessions SET host=? WHERE sid=?", (new, sid))
        if i % 2000 == 1999 and not a.dry_run:
            con.commit()
    if not a.dry_run:
        con.commit()
    for (old, new), n in sorted(moves.items(), key=lambda x: -x[1]):
        print(f"{n:7d}  {old or '-'} -> {new}")


def cmd_collect(a):
    """Copy other hosts' logs here, one folder per host ($TIX_LOGS)."""
    from collections import Counter

    from . import collect as C
    from .hosts import HOST, Origins

    logs = C.logs_dir()
    if logs is None:
        raise SystemExit("collect: set TIX_LOGS to the folder that holds one folder per host")
    o = Origins()

    def maker(rel: str) -> str | None:
        for r in (rel, *C.former_paths(rel)):
            if who := o.recorded(str(C.HOME / r)):
                return who
        return None

    def shared(rel: str) -> bool:
        return bool(o.base) and o.locate(str(C.HOME / rel)) is not None

    if a.seed:
        n = Counter(host for host, _ in C.seed(C.HOME, logs, HOST, maker))
        if o.failed:
            raise SystemExit("collect: Syncthing stopped answering; run --seed again")
        print("seeded:", dict(n) or "nothing new")
        return
    if a.adopt:
        print(f"adopted: {C.adopt(db.connect(a.db), C.HOME, logs)} files")
        return
    if a.check:
        bad = False
        for host, r in sorted(C.check(C.HOME, logs, HOST, maker).items()):
            print(f"{host}: {r['same']} same, {r['behind']} behind, {len(r['missing'])} missing")
            for rel in r["missing"][:5]:
                print(f"  missing {rel}")
            bad = bad or bool(r["missing"])
        if o.failed:
            raise SystemExit("collect: Syncthing stopped answering; the check is not complete")
        sys.exit(1 if bad else 0)

    failed = []
    here = C.scan(C.HOME)
    for host, dest in C.read_config().items():
        if host == HOST:
            continue
        try:
            theirs = C.remote_scan(dest)
            todo, foreign, unknown = C.plan(
                host,
                theirs,
                C.scan(logs / host),
                C.claims(logs, host),
                # Outside a shared folder only a leftover copy of ours can be someone else's.
                lambda rel, host=host: maker(rel) if shared(rel) or rel in here else host,
                here=here,
            )
            if todo and not a.dry_run:
                C.fetch(dest, logs / host, todo)
        except C.CollectError as e:
            # A sleeping laptop is normal; the next run catches up.
            print(f"{host}: skipped ({e})")
            failed.append(host)
            continue
        verb = "would copy" if a.dry_run else "copied"
        print(
            f"{host}: {verb} {len(todo)} of {len(theirs)}; {foreign} made elsewhere, {unknown} not known yet"
        )
    if failed and a.strict:
        sys.exit(1)


def cmd_rehome(a):
    """Rewrite a path prefix in files.path and sessions.file, after moving the index to a host
    whose replicated logs live under another home, so unchanged files are not re-parsed."""
    old, new = a.old.rstrip("/") + "/", a.new.rstrip("/") + "/"
    con = db.connect(a.db)
    n = len(old) + 1
    for table, col in (("files", "path"), ("sessions", "file")):
        cur = con.execute(
            f"UPDATE OR REPLACE {table} SET {col} = ? || substr({col}, ?)"
            f" WHERE substr({col}, 1, ?) = ?",
            (new, n, len(old), old),
        )
        print(f"{table}.{col}: {cur.rowcount} rows")
    con.commit()


def cmd_mask(a):
    from .mask import store

    counts, n = store(db.connect(a.db), dry_run=a.dry_run)
    for rule, k in counts.most_common():
        print(f"{k:7}  {rule}")
    print(f"{n} rows {'would change' if a.dry_run else 'changed'}")


def cmd_leaks(a):
    from collections import Counter

    from . import leaks

    if a.action == "scan":
        led, files = leaks.scan(a.days, a.workers)
        n, seen = Counter(), Counter()
        for r in led.rows(everything=True):
            k = (r["rule"], "alert" if r["alert"] != "none" else "record only")
            n[k] += 1
            seen[k] += r["sessions"]
        print(f"{files} logs changed in the last {a.days:g} days")
        _table([[*k, c, seen[k]] for k, c in n.most_common()], ["rule", "", "secrets", "sightings"])
        return
    con = db.connect(a.db, readonly=True)
    path = leaks.path_for(con)
    if path is None or not path.exists():
        raise SystemExit("tix leaks: no ledger yet (tix ingest makes it)")
    try:
        led = leaks.Ledger(path)
        if a.action == "list":
            rows = led.rows(everything=a.all)
            cols = ["id", "rule", "status", "alert", "host", "ts", "sessions", "sid", "seq"]
            _table([[r[c] for c in cols] for r in rows], cols)
            return
        if not a.ids:
            raise SystemExit(f"tix leaks {a.action}: give one or more ids")
        for i in a.ids:
            to = {"done": "done", "ignore": "ignored", "reopen": "open"}[a.action]
            print(f"{led.close_out(i, to)}: {to}")
    except leaks.LeakError as e:
        raise SystemExit(f"tix leaks: {e}") from None


def cmd_remap(a):
    from collections import Counter

    from .mapping import remap

    con = db.connect(a.db, readonly=a.dry_run)
    if not a.dry_run:
        print(dict(remap(con, a.days)))
        con.commit()
        return
    changes = remap(con, a.days, dry=True)
    moves = Counter((oh, nh) for _, _, oh, _, nh in changes if oh != "parent")
    for (oh, nh), n in moves.most_common():
        print(f"{n:6d}  {oh or '-'} -> {nh}")
    if a.list:
        titles = dict(con.execute("SELECT sid, title FROM sessions"))
        for sid, op, oh, np_, nh in changes:
            if oh == "parent" or nh == "denied":
                continue
            print(
                f"{sid[:28]:28} {op or '-'}/{oh or '-'} -> {np_ or '-'}/{nh}  {(titles.get(sid) or '')[:60]}"
            )


def cmd_util(a):
    from . import util

    con = db.connect(a.db, readonly=True)
    rc = util.run(a, con)
    if rc:
        sys.exit(rc)


def cmd_states(a):
    from . import states

    con = db.connect(a.db, readonly=not a.rebuild)
    rc = states.cmd_states(a, con)
    if rc:
        sys.exit(rc)


def cmd_serve(a):
    from . import serve

    serve.main(a.db, a.host, a.port, a.allow_host, vault=a.vault)


def cmd_seat(a):
    from .seat import piconfig, server

    if a.seat_cmd == "codex-config":
        r = piconfig.write_codex(a.dir or piconfig.codex_default_dir(), a.port)
        print(
            f"wrote {r['dir']}/config.toml (Codex config only; ~/.codex is not touched, no login used)"
        )
        print("interactive:\n  " + r["interactive"])
        print("one shot:\n  " + r["exec"])
        return
    if a.seat_cmd == "pi-config":
        dest = a.dir or piconfig.default_dir()
        r = piconfig.write(dest, a.port)
        print(
            f"wrote {r['dir']}/models.json and settings.json (pi config only; nothing else touched)"
        )
        print("start pi (needs `npm install @mariozechner/pi-coding-agent` somewhere; see README):")
        print(r["command"])
        return
    cfg = str(a.config_dir or piconfig.default_dir())
    up = None
    if a.upstream:
        from .seat import upstream

        try:
            up = upstream.Config(
                a.upstream, a.upstream_model, a.upstream_key_env, a.upstream_timeout
            )
        except ValueError as e:
            raise SystemExit(f"tix seat: {e}") from None
    server.main(
        a.host,
        a.port,
        a.script,
        a.allow_host,
        cfg,
        answer_timeout=a.timeout,
        upstream_cfg=up,
        mode=a.break_mode,
        pattern=a.break_tool,
        side_policy=a.side,
    )


GROUPS = report.GROUPS


def cmd_usage(a):
    con = db.connect(a.db, readonly=True)
    by = [x.strip() for x in a.by.split(",") if x.strip()]
    for b in by:
        if b not in GROUPS:
            sys.exit(f"--by: unknown {b!r}; choose from {', '.join(GROUPS)}")
    if a.weekly:
        by.insert(0, "week")
        GROUPS["week"] = "strftime('%G-W%V', substr(u.ts,1,19))"
    agg, sess, unpriced = report.usage_rows(
        con, by, _since(a), a.until, a.service, a.headless, a.model
    )
    n = len(by)

    def spend(k):
        d = agg[k]
        return (-(d["main"] + d["sub"]), -(d["in"] + d["cr"] + d["cw"] + d["out"]))

    keys = sorted(agg, key=lambda k: ((k[0] if a.weekly else ""), *spend(k)))
    tot = defaultdict(float)
    out = []
    for k in keys:
        d = agg[k]
        for f in d:
            tot[f] += d[f]
        if len(out) < a.limit:
            out.append(_row(list(k), sess.get(k), d))
    out.append(_row(["TOTAL"] + [""] * (n - 1), sum(sess.values()), tot))
    print(
        f"Usage since {_since(a)[:10]}"
        + (f" ({a.service})" if a.service else "")
        + f"  headless={a.headless}"
    )
    _table(
        out,
        by
        + [
            "sessions",
            "calls",
            "input",
            "cache_read",
            "cache_write",
            "output",
            "main $",
            "subagent $",
            "total $",
        ],
    )
    print(
        f"\n$ = {pricing.ASSUMED}. Subagent transcripts are attributed to their parent session/project."
    )
    print(
        "input = uncached input; output includes reasoning. Headless = Agent SDK/`claude -p` runs (kind=sdk)."
    )
    if unpriced:
        print(
            "unpriced (tokens, $0 above): "
            + ", ".join(
                f"{m} {_h(t)}" for m, t in sorted(unpriced.items(), key=lambda x: -x[1])[:6]
            )
        )
    print(f"no token data for {SERVICES_NO_TOKENS}.")


def _row(key, nsess, d):
    return [
        *key,
        nsess if nsess is not None else "",
        int(d["calls"]),
        _h(d["in"]),
        _h(d["cr"]),
        _h(d["cw"]),
        _h(d["out"]),
        f"${d['main']:,.2f}",
        f"${d['sub']:,.2f}",
        f"${d['main'] + d['sub']:,.2f}",
    ]


def cmd_calibrate(a):
    con = db.connect(a.db, readonly=True)
    report.calibrate(con, a.bar)


def cmd_export_status(a):
    if not a.no_ingest:
        from .ingest import run

        run(db.connect(a.db), only={"claude-code", "codex", "quota"}, workers=a.workers, quick=True)
    con = db.connect(a.db, readonly=True)
    print(json.dumps(report.export_status(con, a.days)))


def cmd_slow(a):
    con = db.connect(a.db, readonly=True)
    slow.report(con, a.days, a.refusals or [], a.log)


def cmd_wakes(a):
    con = db.connect(a.db, readonly=True)
    report.wakes(con, _since(a), a.until, a.session, a.min_cost, a.calls)


def _server() -> str | None:
    """The server search and context ask by default: $TIX_SERVER, or ~/.config/tix/server."""
    if (env := os.environ.get("TIX_SERVER")) is not None:
        return env or None
    try:
        return (Path.home() / ".config/tix/server").read_text().strip() or None
    except OSError:
        return None


def _remote(a, path: str, params: dict) -> dict | None:
    """The server's answer, or None to use the local index instead."""
    if a.server is None and a.db == str(db.DEFAULT_DB):
        a.server, a.server_configured = _server(), True
    if not a.server:
        return None
    from urllib.parse import urlencode

    from .sync import SyncError, Unavailable, call, read_token

    q = {k: int(v) if isinstance(v, bool) else v for k, v in params.items() if v is not None}
    try:
        return call(f"{a.server.rstrip('/')}/api/{path}?{urlencode(q)}", read_token(), timeout=20)
    except SyncError as e:
        if isinstance(e, Unavailable) and a.server_configured and Path(a.db).exists():
            print(f"tix: {e}; using the local copy, which may be older", file=sys.stderr)
            return None
        sys.exit(f"tix: {e}")


def _recent(a):
    """`tix search --project P --recent`: that project's newest sessions, no text needed.
    Resolves "the other thread" pointers, which carry no topic words."""
    p = {"project": a.project, "service": a.service, "since": a.since, "n": a.n}
    res = _remote(a, "recent", p)
    if res:
        rows = res["sessions"]
    else:
        rows = find.recent(db.connect(a.db, readonly=True), **p)["sessions"]
    for r in rows:
        if a.jsonl:
            print(json.dumps(dict(r), ensure_ascii=False))
        else:
            title = (r["title"] or "").replace("\n", " ")[:80]
            print(
                f"{(r['started'] or '')[:16]}  {r['service']:<13} {r['n_msgs'] or 0:>5} msgs  {title}\n    {r['sid']}"
            )


def cmd_search(a):
    if a.recent:
        if not a.project:
            sys.exit("search: --recent needs --project")
        bad = [f for f, v in (("a phrase", a.phrase), ("--owner", a.owner), ("--no-tools", a.no_tools),
                              ("--exact", a.exact), ("--all", a.all), ("--raw", a.raw)) if v]  # fmt: skip
        if bad:
            sys.exit(f"search: --recent lists sessions and does not take {', '.join(bad)}")
        return _recent(a)
    if not a.phrase:
        sys.exit("search: give a phrase, or --project P --recent")
    if sum(map(bool, (a.raw, a.exact, a.all))) > 1:
        sys.exit("search: pick one of --exact, --all, --raw")
    mode = "raw" if a.raw else "phrase" if a.exact else "all-words" if a.all else "any-word"
    p: dict = {
        "q": a.phrase,
        "mode": mode,
        "service": a.service,
        "project": a.project,
        "owner": a.owner,
        "tools": not a.no_tools,
        "since": a.since,
        "n": a.n,
    }
    res = _remote(a, "search", p)
    if res is None:
        try:
            res = find.search(db.connect(a.db, readonly=True), scan=a.scan, **p)
        except BadRequest as e:
            sys.exit(f"{e} (use --raw for FTS5 syntax)")
    shown, titles = res["hits"], res["titles"]
    if a.jsonl:
        for d in shown:
            print(json.dumps(d, ensure_ascii=False))
        for r in titles:
            print(json.dumps({**r, "match": "title"}, ensure_ascii=False))
        return
    print(
        f"{res['total']} sessions match {a.phrase!r} ({mode}, bm25 order); showing {len(shown)}, best hit each."
        " Open one with: tix context SID SEQ\n"
    )
    for r in shown:
        who = "S" if r["owner"] else r["role"]
        title = (r["title"] or "").replace("\n", " ")[:70]
        print(f"{(r['ts'] or '')[:10]}  {r['service']:<13} {r['project'] or '-':<22} {title}")
        print(f"    {r['sid']} {r['seq']}  [{who}/{r['kind']}, {r['hits']} hit(s)]")
        print("    " + plain(" ".join((r["snip"] or "").split()))[:400])
        print()
    if titles:
        print("title contains the phrase (not ranked above):")
        for r in titles:
            title = (r["title"] or "").replace("\n", " ")[:70]
            print(
                f"{(r['started'] or '')[:10]}  {r['service']:<13} {r['project'] or '-':<22} {title}\n    {r['sid']}"
            )


def cmd_context(a):
    """The exchange around one message: what a search hit points at."""
    p = {
        "sid": a.sid,
        "seq": a.seq,
        "before": a.before,
        "after": a.after,
        "tools": not a.no_tools,
        "chars": a.chars,
    }
    res = _remote(a, "context", p)
    if res is None:
        try:
            res = find.context(db.connect(a.db, readonly=True), **p)
        except BadRequest as e:
            sys.exit(f"context: {e}")
    s, rows = res["session"], res["messages"]
    if a.jsonl:
        for r in rows:
            print(json.dumps({"sid": a.sid, **r}, ensure_ascii=False))
        return
    print(
        f"{s['sid']}  {s['service']}  {s['project'] or '-'}  {(s['started'] or '')[:16]}  {plain(s['title'] or '')[:80]!r}\n"
    )
    for r in rows:
        who = "S" if r["owner"] else r["role"]
        cut = plain(r["text"]) + (f" …[{r['more_chars']} more chars]" if r["more_chars"] else "")
        mark = ">>" if r["seq"] == a.seq else "  "
        print(f"{mark} [{r['seq']}] {(r['ts'] or '')[:16]} {who}/{r['kind']}\n{cut}\n")


def cmd_push(a):
    from .sync import Conflict, SyncError, push, read_token

    con = db.connect(a.db)
    try:
        try:
            n = push(con, a.to, read_token(a.token_file), print, a.prune)
        except Conflict:  # another push got there first; start from where it ended
            n = push(con, a.to, read_token(a.token_file), print, a.prune)
    except SyncError as e:
        sys.exit(f"push: {e}")
    print(f"push: done, {n} sessions sent")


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
    s.add_argument(
        "--respan",
        action="store_true",
        help="re-parse live Claude Code/Codex logs to (back)fill spans; leaves exports alone",
    )
    s.add_argument("--workers", type=int, default=6)
    s.add_argument("--quick", action="store_true", help="remap only sessions active in 3 days")
    s.set_defaults(f=cmd_ingest)

    s = sub.add_parser("hosts", help="set live-log sessions' host from Syncthing file origins")
    s.add_argument("--dry-run", action="store_true", help="change nothing; print old -> new counts")
    s.set_defaults(f=cmd_hosts)

    s = sub.add_parser("collect", help="copy other hosts' logs here over ssh, a folder per host")
    s.add_argument("--dry-run", action="store_true", help="list and count, copy nothing")
    s.add_argument("--strict", action="store_true", help="fail if any host could not be reached")
    g = s.add_mutually_exclusive_group()
    g.add_argument(
        "--seed", action="store_true", help="link logs Syncthing already brought here into place"
    )
    g.add_argument(
        "--check", action="store_true", help="compare the folders with what Syncthing brought"
    )
    g.add_argument(
        "--adopt",
        action="store_true",
        help="point the index at the collected copies, so they are not parsed again",
    )
    s.set_defaults(f=cmd_collect)

    s = sub.add_parser("rehome", help="rewrite a path prefix in the files and sessions tables")
    s.add_argument("old")
    s.add_argument("new")
    s.set_defaults(f=cmd_rehome)

    s = sub.add_parser(
        "mask", help="mask key material in rows already stored (ingest masks new ones)"
    )
    s.add_argument("--dry-run", action="store_true", help="count matches, change nothing")
    s.set_defaults(f=cmd_mask)

    s = sub.add_parser("leaks", help="secrets seen in transcripts, by keyed hash (tix/leaks.py)")
    s.add_argument(
        "action", nargs="?", default="list", choices=["list", "done", "ignore", "reopen", "scan"]
    )
    s.add_argument(
        "ids", nargs="*", help="for done, ignore and reopen: ids or their first 6+ digits"
    )
    s.add_argument("--all", action="store_true", help="list closed and record-only ones too")
    s.add_argument("--days", type=float, default=3, help="scan: how far back (counts, no writes)")
    s.add_argument("--workers", type=int, default=4, help="scan: processes")
    s.set_defaults(f=cmd_leaks)

    s = sub.add_parser("usage", help="token usage grouped by project/model/...")
    s.add_argument("--days", type=int, default=14)
    s.add_argument("--since")
    s.add_argument("--until")
    s.add_argument("--by", default="project,model", help=",".join(GROUPS))
    s.add_argument("--weekly", action="store_true")
    s.add_argument("--service")
    s.add_argument("--model", help="substring filter, e.g. fable")
    s.add_argument("--headless", choices=report.HEADLESS_MODES, default="include")
    s.add_argument("--limit", type=int, default=60)
    s.set_defaults(f=cmd_usage)

    s = sub.add_parser("calibrate", help="$ per 1%% of the weekly quota bar, per plan tier")
    s.add_argument("--bar", choices=["all", "fable"], default="all")
    s.set_defaults(f=cmd_calibrate)

    s = sub.add_parser("export-status", help="aggregate JSON for org-web push (no transcript text)")
    s.add_argument("--days", type=int, default=14)
    s.add_argument("--no-ingest", action="store_true")
    s.add_argument("--workers", type=int, default=4)
    s.set_defaults(f=cmd_export_status)

    s = sub.add_parser("slow", help="tests, builds and waits that take longer than they should")
    s.add_argument("--days", type=float, default=2)
    s.add_argument("--refusals", type=Path, action="append", metavar="LOG", help="launcher log")
    s.add_argument("--log", type=Path, help="append new findings to this JSONL file, print a count")
    s.set_defaults(f=cmd_slow)

    s = sub.add_parser("wakes", help="$ by what started each turn; context size; >300k flag")
    s.add_argument("session", nargs="?", help="session id prefix (omit: all above --min-cost)")
    s.add_argument("--days", type=int, default=7)
    s.add_argument("--since")
    s.add_argument("--until")
    s.add_argument("--min-cost", type=float, default=5.0)
    s.add_argument("--calls", action="store_true", help="with a session: list every call")
    s.set_defaults(f=cmd_wakes)

    s = sub.add_parser(
        "search",
        help="search all services: any of the words, bm25 order (--all, --exact are stricter)",
    )
    s.add_argument("phrase", nargs="?")
    s.add_argument("--exact", action="store_true", help="exact phrase in a message")
    s.add_argument("--all", action="store_true", help="every word must appear in the message")
    s.add_argument("--raw", action="store_true", help="pass FTS5 query syntax through")
    s.add_argument("--project", help="only sessions mapped to this project")
    s.add_argument(
        "--recent", action="store_true", help="with --project: list its newest sessions, no phrase"
    )
    s.add_argument("--service", help="comma list, e.g. chatgpt,codex")
    s.add_argument("--owner", action="store_true", help="only S's own typed messages")
    s.add_argument("--no-tools", action="store_true", help="skip tool calls/results")
    s.add_argument("--since")
    s.add_argument("-n", type=int, default=20)
    s.add_argument("--scan", type=int, default=2000)
    s.add_argument("--jsonl", action="store_true")
    s.add_argument(
        "--server",
        help="ask a tix server instead of the local index; '' for local"
        " (default $TIX_SERVER or ~/.config/tix/server, unless --db is given)",
    )
    s.set_defaults(f=cmd_search, server_configured=False)

    s = sub.add_parser("context", help="messages around a search hit: tix context SID SEQ")
    s.add_argument("sid")
    s.add_argument("seq", type=int)
    s.add_argument("-B", "--before", type=int, default=3)
    s.add_argument("-A", "--after", type=int, default=5)
    s.add_argument(
        "--chars", type=int, default=2000, help="cut each message at this many characters"
    )
    s.add_argument("--no-tools", action="store_true", help="skip tool calls/results around the hit")
    s.add_argument("--jsonl", action="store_true")
    s.add_argument(
        "--server",
        help="ask a tix server instead of the local index; '' for local"
        " (default $TIX_SERVER or ~/.config/tix/server, unless --db is given)",
    )
    s.set_defaults(f=cmd_context, server_configured=False)

    s = sub.add_parser("push", help="send changed sessions to a tix server's copy")
    s.add_argument("--to", required=True, metavar="URL")
    s.add_argument(
        "--token-file", help="push token (default $TIX_TOKEN_FILE or ~/.config/tix/token)"
    )
    s.add_argument(
        "--prune",
        action="store_true",
        help="also drop the server's sessions that this index lacks (only if it is the one source)",
    )
    s.set_defaults(f=cmd_push)

    s = sub.add_parser("words", help="S's own typed messages")
    s.add_argument("--since")
    s.add_argument("--days", type=int)
    s.add_argument("--project")
    s.add_argument("--service")
    s.add_argument("--jsonl", action="store_true")
    s.set_defaults(f=cmd_words)

    s = sub.add_parser(
        "util",
        help="where each thread's wall time went: inference, tools, subagents, waiting on S",
    )
    s.add_argument("--days", type=int, help="window length ending at --until (default 7)")
    s.add_argument("--since", help="ISO date/time (UTC unless it carries an offset)")
    s.add_argument("--until")
    s.add_argument("--project")
    s.add_argument("--session", help="session id prefix (its subagents come with it)")
    s.add_argument("--by", choices=["thread", "session", "project"], default="thread")
    s.add_argument(
        "--min-wall", type=float, default=0.0, help="hide threads shorter than this (min)"
    )
    s.add_argument(
        "--long-wait",
        type=float,
        default=30.0,
        help="minutes: waits on S longer than this count as parked, not waiting",
    )
    s.add_argument("--no-titles", action="store_true")
    s.add_argument("--json", action="store_true", help="one JSON object per row, seconds")
    s.add_argument(
        "--intervals", metavar="OUT.json", help="write every thread's exclusive intervals"
    )
    s.add_argument("--gantt", metavar="OUT.html", help="write a self-contained planning Gantt")
    s.add_argument("--trace", metavar="OUT.json", help="write a Chrome/Perfetto trace of raw spans")
    s.add_argument("--trace-max-events", type=int, default=300_000)
    s.set_defaults(f=cmd_util)

    s = sub.add_parser(
        "states", help="the materialized per-thread state partition (table `states`)"
    )
    s.add_argument("--rebuild", action="store_true", help="recompute from spans")
    s.add_argument(
        "--days", type=int, help="with --rebuild: only sessions that ended in the last N days"
    )
    s.set_defaults(f=cmd_states)

    s = sub.add_parser("serve", help="local web viewer: zoomable Gantt over the states table")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument(
        "--allow-host",
        action="append",
        default=[],
        metavar="NAME",
        help="also answer to this Host name (repeatable); others get 403",
    )
    s.add_argument(
        "--vault",
        metavar="DIR",
        help="notes vault whose desk/rooms/*.md group projects into rooms (default $TIX_VAULT or ~/org)",
    )
    s.set_defaults(f=cmd_serve)

    s = sub.add_parser(
        "seat", help="sit in the model's seat for a terminal agent harness (pi), no LLM"
    )
    ss = s.add_subparsers(dest="seat_cmd", required=True)
    x = ss.add_parser("serve", help="fake model server + debugger page (loopback)")
    x.add_argument("--host", default="127.0.0.1")
    x.add_argument("--port", type=int, default=8791)
    x.add_argument("--allow-host", action="append", default=[], metavar="NAME")
    x.add_argument(
        "--script", metavar="FILE", help="JSON list of replies; answers turns with no human"
    )
    x.add_argument("--config-dir", help="pi config dir to show in the page's start command")
    x.add_argument("--timeout", type=float, default=3600.0, help="seconds to wait for an answer")
    x.add_argument(
        "--upstream",
        metavar="URL",
        help="OpenAI-compatible chat-completions base, e.g. http://host:8080/v1; "
        "requests can then be sent to that model from the page",
    )
    x.add_argument(
        "--upstream-model",
        default="",
        help="model name to send (default: the first one /models lists)",
    )
    x.add_argument(
        "--upstream-key-env",
        default="",
        metavar="VAR",
        help="environment variable holding the upstream API key (never written anywhere)",
    )
    x.add_argument(
        "--upstream-timeout",
        type=float,
        default=600.0,
        help="seconds of upstream silence before giving up",
    )
    x.add_argument(
        "--break",
        dest="break_mode",
        choices=["all", "reply", "tool", "free"],
        default="all",
        help="all: stop on every request and reply; reply: replies only; tool: replies with a tool call; free: never",
    )
    x.add_argument(
        "--break-tool",
        default="",
        metavar="PATTERN",
        help="with --break tool: only tool names matching this glob",
    )
    x.add_argument(
        "--side",
        choices=["hold", "auto", "model"],
        default=None,
        help="what to do with a harness's own housekeeping calls (title, memory consolidation): hold them, "
        "answer them with a minimal reply, or send them to the upstream unstopped (default: model with "
        "--upstream, else auto)",
    )
    x = ss.add_parser(
        "pi-config", help="write an isolated pi config dir and print the launch command"
    )
    x.add_argument("--dir", help="default: a private dir under the system temp dir")
    x.add_argument("--port", type=int, default=8791)
    x = ss.add_parser(
        "codex-config", help="write an isolated CODEX_HOME and print the launch commands"
    )
    x.add_argument("--dir", help="default: a private dir under the runtime dir")
    x.add_argument("--port", type=int, default=8791)
    s.set_defaults(f=cmd_seat)

    s = sub.add_parser("remap", help="recompute session -> vault project mapping")
    s.add_argument("--days", type=int, help="only sessions unmapped or active in the last N days")
    s.add_argument("--dry-run", action="store_true", help="change nothing; print what would move")
    s.add_argument(
        "--list", action="store_true", help="with --dry-run: one line per changed session"
    )
    s.set_defaults(f=cmd_remap)

    s = sub.add_parser("stats")
    s.set_defaults(f=cmd_stats)

    s = sub.add_parser("sql")
    s.add_argument("query")
    s.set_defaults(f=cmd_sql)

    from .live import cli as live_cli

    live_cli.add(sub.add_parser("live", help="live agent-state view from hooks (tix/live/)"))

    a = p.parse_args(argv)
    a.f(a)


if __name__ == "__main__":
    main()
