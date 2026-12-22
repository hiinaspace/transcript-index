"""The materialized exclusive partition: table `states`.

`tix util` classifies every instant of a thread into one state from its spans (see util.py).
This module persists that partition so binning and rollups are plain SQL:

    states(sid, t0, t1, state, name, wlen)     -- t0/t1 are epoch seconds (float)

- One thread's rows tile [session started, session ended] exactly, `gap` included.
- `state` is inference | tool | subagent | wait_background | wait_s | wait_other | harness | gap.
- Waiting on S is one state, `wait_s`, and `wlen` holds the full length (s) of the wait it
  belongs to, so short/long is `wlen > :long` at query time (`tix util` default: 1800).
  `wlen` is NULL for every other state.
- Rows are rewritten for a session whenever its spans are (model.write), and by
  `tix states --rebuild`.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time

from . import util
from .db import touch

# Table and indexes also live in db.SCHEMA; repeated here so a store opened read-write by an
# older version can be upgraded by `tix states --rebuild`.
DDL = """
CREATE TABLE IF NOT EXISTS states(
  sid TEXT NOT NULL, t0 REAL NOT NULL, t1 REAL NOT NULL,
  state TEXT NOT NULL, name TEXT, wlen REAL
);
CREATE INDEX IF NOT EXISTS states_t0 ON states(t0);
CREATE INDEX IF NOT EXISTS states_t1 ON states(t1);
CREATE INDEX IF NOT EXISTS states_sid ON states(sid, t0);
"""


def tspans(rows) -> list[util.TSpan]:
    """TSpans from `spans` rows (sid, t0, t1, kind, name, ref, detail), full_len set."""
    out = []
    for _sid, t0, t1, kind, name, ref, detail in rows:
        try:  # sources keep unparseable timestamps as written; such a span is skipped
            sp = util.TSpan(
                util.epoch(t0),
                util.epoch(t1),
                kind,
                name,
                json.loads(detail) if detail else {},
                None,
                ref,
            )
        except ValueError, TypeError:
            continue
        sp.full_len = sp.t1 - sp.t0
        out.append(sp)
    return out


def materialize(spans: list[util.TSpan], lo: float, hi: float) -> list[tuple]:
    """Rows (t0, t1, state, name, wlen) for one thread living in [lo, hi]."""
    return [(a, b, st, nm, ln) for a, b, st, nm, ln in util.partition_keep_len(spans, lo, hi)]


def rebuild_session(con: sqlite3.Connection, sid: str) -> int:
    """Rewrite the states of one session from its spans. Returns the number of rows."""
    get = "SELECT t0, t1, state, name, wlen FROM states WHERE sid=? ORDER BY rowid"
    old = [tuple(r) for r in con.execute(get, (sid,))]
    con.execute("DELETE FROM states WHERE sid=?", (sid,))
    n = _insert(con, sid)
    if old != [tuple(r) for r in con.execute(get, (sid,))]:
        touch(con, sid)  # so the next push carries it
    return n


def _insert(con: sqlite3.Connection, sid: str) -> int:
    m = con.execute("SELECT started, ended FROM sessions WHERE sid=?", (sid,)).fetchone()
    if m is None or not m[0] or not m[1]:
        return 0
    rows = con.execute(
        "SELECT sid, t0, t1, kind, name, ref, detail FROM spans WHERE sid=?", (sid,)
    ).fetchall()
    if not rows:
        return 0
    try:
        lo, hi = util.epoch(m[0]), util.epoch(m[1])
    except ValueError:
        return 0
    segs = materialize(tspans(rows), lo, hi)
    con.executemany(
        "INSERT INTO states(sid, t0, t1, state, name, wlen) VALUES (?,?,?,?,?,?)",
        [(sid, a, b, st, nm, ln) for a, b, st, nm, ln in segs],
    )
    return len(segs)


def rebuild(con: sqlite3.Connection, days: int | None = None, log=None) -> tuple[int, int]:
    """Rebuild states for every session that has spans (or ended in the last `days` days).
    Returns (sessions, rows)."""
    con.executescript(DDL)
    where, args = "", []
    if days:
        cutoff = time.time() - days * 86400
        where = " WHERE unixepoch(s.ended) >= ?"
        args = [cutoff]
    sids = [
        r[0]
        for r in con.execute(
            "SELECT s.sid FROM sessions s"
            f"{where} {'AND' if where else 'WHERE'} EXISTS (SELECT 1 FROM spans p WHERE p.sid = s.sid)",
            args,
        )
    ]
    if not days:
        gone = "SELECT DISTINCT sid FROM states WHERE sid NOT IN (SELECT sid FROM spans)"
        for r in con.execute(gone).fetchall():
            con.execute("DELETE FROM states WHERE sid=?", (r[0],))
            touch(con, r[0])
    n_rows = 0
    for i, sid in enumerate(sids):
        n_rows += rebuild_session(con, sid)
        if i % 500 == 499:
            con.commit()
            if log:
                log(f"  {i + 1}/{len(sids)} sessions")
    # sessions that lost their spans keep no rows
    con.execute("DELETE FROM states WHERE sid NOT IN (SELECT sid FROM sessions)")
    con.commit()
    return len(sids), n_rows


def cmd_states(a, con: sqlite3.Connection) -> int:
    if not a.rebuild:
        have = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='states'")
        if not have.fetchone():
            print("no states table yet: run `tix states --rebuild`")
            return 0
        n = con.execute("SELECT count(*) FROM states").fetchone()[0]
        print(f"{n} state rows (use --rebuild to recompute)")
        return 0
    t = time.time()
    ns, nr = rebuild(con, a.days, lambda m: print(m, file=sys.stderr, flush=True))
    print(f"{ns} sessions, {nr} state rows in {time.time() - t:.1f}s", file=sys.stderr)
    return 0
