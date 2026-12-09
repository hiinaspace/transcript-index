"""Synthetic store for the viewer perf script: `uv run python tests/perfdb.py OUT.db [N]`.

N sessions (default 20000) over the year ending now, invented project names, roughly a quarter
of them subagent threads, states written straight into the `states` table (no transcripts)."""

from __future__ import annotations

import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tix import db, util  # noqa: E402

DAY = 86400.0


def build(path: str, n: int = 20000, seed: int = 7, end: float | None = None) -> None:
    rng = random.Random(seed)
    end = end if end is not None else time.time()
    start = end - 365 * DAY
    projects = [f"proj-{i:03d}" for i in range(90)]
    weights = [1 / (i + 1) ** 0.9 for i in range(len(projects))]
    con = db.connect(path)
    sess, st, use = [], [], []
    roots: list[tuple[str, float, float, str | None]] = []
    n_roots = int(n * 0.72)
    for i in range(n):
        is_sub = i >= n_roots and roots
        if is_sub:
            psid, pa, pb, pproj = rng.choice(roots)
            a = rng.uniform(pa, max(pa, pb - 60))
            dur = rng.uniform(30, 900)
            sid, parent, proj = f"claude-code:s{i:06d}", psid, None
        else:
            day = rng.uniform(start, end)
            day -= day % DAY
            a = day + rng.gauss(15, 4) % 24 * 3600  # most work in the afternoon, UTC
            dur = min(36 * 3600, rng.lognormvariate(7.8, 1.3))
            sid, parent = f"claude-code:s{i:06d}", None
            proj = None if rng.random() < 0.06 else rng.choices(projects, weights)[0]
        a = min(a, end - 120)
        b = min(end, a + dur)
        if not is_sub:
            roots.append((sid, a, b, proj))
        sess.append(
            (
                sid,
                "claude-code",
                "x",
                "x",
                parent,
                "subagent" if parent else "interactive",
                f"session {i}",
                util.iso(a),
                util.iso(b),
                proj,
            )
        )
        t = a
        k = 0
        while t < b - 1:
            r = rng.random()
            if r < 0.30:
                kind, ln, name = "inference", rng.uniform(3, 90), "m"
            elif r < 0.62:
                kind, ln, name = "tool", rng.uniform(1, 600), rng.choice(["Bash", "Read", "Edit"])
            elif r < 0.68:
                kind, ln, name = "wait_background", rng.uniform(20, 1200), "bg"
            elif r < 0.84:
                kind, ln, name = (
                    "wait_s",
                    rng.choice([20, 120, 900, 3000, 9000]) * rng.random() + 5,
                    None,
                )
            elif r < 0.92:
                kind, ln, name = "subagent", rng.uniform(30, 900), None
            else:
                kind, ln, name = "wait_other", rng.uniform(5, 300), None
            e = min(b, t + ln)
            st.append((sid, t, e, kind, name, (e - t) if kind == "wait_s" else None))
            t = e
            k += 1
        for j in range(3):
            use.append(
                (
                    f"u{i}-{j}",
                    sid,
                    util.iso(rng.uniform(a, b)),
                    rng.randrange(10, 400),
                    rng.randrange(0, 90000),
                    5,
                    rng.randrange(20, 3000),
                )
            )
    con.executemany(
        "INSERT INTO sessions(sid, service, vendor, source, parent_sid, kind, title, started, ended, project) VALUES (?,?,?,?,?,?,?,?,?,?)",
        sess,
    )
    con.executemany("INSERT INTO states(sid, t0, t1, state, name, wlen) VALUES (?,?,?,?,?,?)", st)
    con.executemany(
        "INSERT INTO usage(usage_key, sid, ts, input, cache_read, cache_write, output) VALUES (?,?,?,?,?,?,?)",
        use,
    )
    con.commit()
    con.close()


if __name__ == "__main__":
    build(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 20000)
