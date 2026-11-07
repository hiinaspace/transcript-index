"""Quota history ingest and $-per-1% calibration.

History comes from ~/.local/state/org-quota/history.jsonl (hourly bars, written by
org-web-status-push, outside the vault). Costs use pricing.py (ASSUMED list prices).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo

HISTORY = Path(
    os.environ.get("TIX_QUOTA_HISTORY", Path.home() / ".local/state/org-quota/history.jsonl")
)

# Plan timeline (UTC iso start, plan, weekly allotment relative to Ultra). Default: Ultra throughout.
# When S switches, record it in data/plans.json (or $TIX_PLANS), e.g.
#   [["0000","ultra",1.0],["2026-11-08T03:00:00","max",0.5]]
# so `tix calibrate` splits $/% per tier. (Max is assumed to be half Ultra's weekly allotment.)
PLANS_DEFAULT = [("0000", "ultra", 1.0)]
PLANS_FILE = Path(__file__).resolve().parent.parent / "data/plans.json"


def plans() -> list[tuple[str, str, float]]:
    p = os.environ.get("TIX_PLANS") or str(PLANS_FILE)
    if os.path.exists(p):
        return [tuple(x) for x in json.load(open(p))]  # type: ignore[misc]
    return PLANS_DEFAULT


def plan_at(ts: str) -> tuple[str, float]:
    cur = plans()[0]
    for pl in plans():
        if ts >= pl[0]:
            cur = pl
    return cur[1], cur[2]


_RE = re.compile(r"([A-Z][a-z]{2}) (\d+), (\d+)(?::(\d+))?(am|pm) \(([^)]+)\)")


def parse_reset(s: str, near: dt.datetime) -> dt.datetime | None:
    """'Nov 11, 1:59am (America/Denver)' -> UTC datetime (year taken from `near`)."""
    m = _RE.fullmatch(s.strip())
    if not m:
        return None
    mon, day, h, mi, ap, tz = m.groups()
    h = int(h) % 12 + (12 if ap == "pm" else 0)
    month = dt.datetime.strptime(mon, "%b").month
    for year in (near.year, near.year + 1):
        d = dt.datetime(year, month, int(day), h, int(mi or 0), tzinfo=ZoneInfo(tz)).astimezone(
            dt.UTC
        )
        if d >= near - dt.timedelta(days=1):
            return d
    return None


def ingest_history(con, path: Path = HISTORY) -> int:
    if not path.exists():
        return 0
    n = 0
    for line in path.read_text().splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        at = dt.datetime.fromisoformat(d["at"]).astimezone(dt.UTC)
        q, c = d.get("quota") or {}, d.get("codex") or {}
        wa = q.get("week_all") or {}
        wf = q.get("week_fable") or {}
        reset = parse_reset(wa.get("resets", ""), at)
        ws = (reset - dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S") if reset else None
        cur = con.execute(
            "INSERT OR IGNORE INTO quota(at, week_all, week_fable, resets, week_start, codex_week, codex_5h, raw)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                at.strftime("%Y-%m-%dT%H:%M:%S"),
                wa.get("pct"),
                wf.get("pct"),
                wa.get("resets"),
                ws,
                (c.get("week") or {}).get("pct"),
                (c.get("five_hour") or {}).get("pct"),
                line,
            ),
        )
        n += cur.rowcount
    con.commit()
    return n
