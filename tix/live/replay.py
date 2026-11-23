"""Feed a JSONL of reduced events into a running daemon, at N x speed.

Each line: a reduced event (see state.reduce) with either `t` (seconds from the start of the
file) or `ts` (absolute, as written by `tix live daemon --record`). Events are re-stamped with
the current time when sent, so the page behaves as if they were live. Thresholds do not scale
with --speed: for a short demo run the daemon with --long-tool 8 --very-long-tool 25.
"""

from __future__ import annotations

import json
import math
import time
import urllib.request


def load(path: str) -> list[dict]:
    evs = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            e = json.loads(line)
            if "t" not in e and "ts" in e:
                e["t"] = e["ts"]
            evs.append(e)
    if evs:
        t0 = min(e.get("t", 0.0) for e in evs)
        for e in evs:
            e["t"] = e.get("t", 0.0) - t0
    evs.sort(key=lambda e: e["t"])
    return evs


def post(url: str, e: dict) -> None:
    body = {k: v for k, v in e.items() if k != "t"}
    body["ts"] = time.time()
    req = urllib.request.Request(
        url, json.dumps(body).encode(), {"Content-Type": "application/json"}
    )
    urllib.request.urlopen(req, timeout=2).read()


def run(path: str, url: str, speed: float = 1.0, loop: bool = False) -> int:
    if not math.isfinite(speed) or speed <= 0:
        raise ValueError("speed must be finite and greater than 0")
    evs = load(path)
    if not evs:
        print("no events")
        return 1
    n = 0
    while True:
        start = time.monotonic()
        for e in evs:
            wait = e["t"] / speed - (time.monotonic() - start)
            if wait > 0:
                time.sleep(wait)
            post(url, e)
            n += 1
        if not loop:
            break
        # fresh session ids so a loop does not glue onto the previous pass
        time.sleep(2 / speed)
        for e in evs:
            e["sid"] = e["sid"].split("~")[0] + f"~{n}"
            if "aid" in e:
                e["aid"] = e["aid"].split("~")[0] + f"~{n}"
            if "tuid" in e:
                e["tuid"] = e["tuid"].split("~")[0] + f"~{n}"
    print(f"replayed {n} events from {path} at {speed}x")
    return 0
