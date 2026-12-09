"""`tix live sim`: a deterministic scripted scenario fed to a running daemon, in the same event and
metric shapes real mode produces (hook events with `host`/`box`, and per-box load samples), so the
iso sketches can be judged without real sessions or Prometheus.

The scenario is built as data first (`build`), then played (`run`). Everything random comes from one
seeded `random.Random`, so the same seed gives the same timeline byte for byte. Times are scenario
seconds at 1x; the daemon's thresholds are set from `cfg` (long tool 15 s, very long 90 s, idle 40 s)
divided by --speed, so a sped-up run crosses them at the same points of the story.

Default scenario (about 3 minutes), 4 rooms (3 plus the lobby), 8 agents on 2 home boxes:
  evolve   starts a cluster sweep (job pods land on nodes, node CPU climbs) and waits on it
  swarm    sends a GPU job (GPU util and VRAM climb, then a long wait)
  ray      sends a GPU job while swarm holds the card: it queues, then runs when swarm is done
  mesh     downloads a large model (network receive rate climbs on its home box)
  cops     is waiting on S
  backup   fills its context window, then compacts
  scratch  falls asleep, then ssh-es to the legacy box right as it goes unreachable
  explorer a subagent of evolve that spawns, calls the legacy box, finishes
"""

from __future__ import annotations

import json
import random
import time
import urllib.request
from pathlib import Path
from typing import Any

from . import sitefile

EXAMPLE = (
    Path(__file__).resolve().parent / "site.example.json"
)  # packaged; examples/ symlinks to it
MODEL = "example-model-a"
LONG, VERY_LONG, IDLE = 15.0, 90.0, 40.0  # scenario-time thresholds
END = 190.0
SAMPLE = 2.0

ROOMS = [
    {
        "slug": "artificial-life",
        "title": "artificial life",
        "order": 1,
        "projects": ["alife-evolve", "swarm-sim"],
    },
    {"slug": "graphics", "title": "graphics", "order": 2, "projects": ["ray-march", "mesh-tools"]},
    {"slug": "homelab", "title": "homelab", "order": 3, "projects": ["cluster-ops", "backup-tool"]},
    {
        "slug": "control",
        "title": "control room",
        "order": 99,
        "projects": ["ops-vault"],
        "control": True,
    },
]


def ramp(t: float, a: float, b: float, rise: float = 8.0, fall: float = 8.0) -> float:
    """0 before a, up to 1 over `rise`, 1 until b, back to 0 over `fall`."""
    if t <= a or t >= b + fall:
        return 0.0
    if t < a + rise:
        return (t - a) / rise
    return 1.0 if t <= b else 1.0 - (t - b) / fall


class Timeline:
    def __init__(self, seed: int, suffix: str = ""):
        self.rng = random.Random(seed)
        self.suffix = suffix
        self.items: list[tuple[float, int, str, dict]] = []  # (t, order, kind, payload)
        self.n = 0
        self.tu = 0

    def add(self, t: float, kind: str, payload: dict) -> None:
        self.n += 1
        self.items.append((round(t, 3), self.n, kind, payload))

    def ev(self, t: float, name: str, sid: str, host: str, cwd: str, aid: str = "", **k) -> None:
        e = {"ev": name, "sid": sid + self.suffix, "host": host, "cwd": cwd}
        if aid:
            e["aid"] = aid + self.suffix
        e.update({a: b for a, b in k.items() if b not in (None, "")})
        self.add(t, "ev", e)

    def tool(self, t0, t1, a: dict, name="Bash", cmd="", box="", ctx=None, aid="") -> None:
        self.tu += 1
        tuid = f"tu-{self.tu:04d}{self.suffix}"
        base: dict[str, Any] = dict(sid=a["sid"], host=a["host"], cwd=a["cwd"], aid=aid)
        self.ev(t0, "PreToolUse", tool=name, tuid=tuid, cmd=cmd, box=box, **base)
        k: dict[str, Any] = {"ctx": ctx, "model": MODEL if ctx else ""}
        self.ev(t1, "PostToolUse", tool=name, tuid=tuid, **k, **base)

    def chatter(self, a: dict, t0: float, t1: float, ctx0: int, ctx1: int, aid="") -> None:
        """Short tool calls filling [t0, t1], context growing from ctx0 to ctx1."""
        t = t0
        names = ["Read", "Grep", "Edit", "Bash", "Read", "Glob"]
        while t < t1 - 1.0:
            d = min(self.rng.uniform(1.5, 5.0), t1 - t - 0.5)
            name = self.rng.choice(names)
            ctx = int(ctx0 + (ctx1 - ctx0) * (t + d - t0) / max(1.0, t1 - t0))
            self.tool(t, t + d, a, name=name, cmd="ls" if name == "Bash" else "", ctx=ctx, aid=aid)
            t += d + self.rng.uniform(0.4, 2.5)

    def start(self, a: dict, t: float) -> None:
        self.ev(t, "SessionStart", a["sid"], a["host"], a["cwd"])
        self.ev(t + 0.5, "UserPromptSubmit", a["sid"], a["host"], a["cwd"])

    def stop(self, a: dict, t: float, ctx=None) -> None:
        self.ev(t, "Stop", a["sid"], a["host"], a["cwd"], ctx=ctx, model=MODEL if ctx else "")

    def prompt(self, a: dict, t: float) -> None:
        self.ev(t, "UserPromptSubmit", a["sid"], a["host"], a["cwd"])


def roles(site: sitefile.Site) -> dict:
    """Which site boxes play which part. Missing parts are skipped by the scenario."""
    of = lambda kind: [b for b in site.boxes if b.kind == kind]  # noqa: E731
    servers = of("server")
    cl = (of("cluster") or [None])[0]
    return {
        "home1": (of("laptop") or servers or [None])[0],
        "home2": (servers or of("laptop") or [None])[0],
        "legacy": servers[1] if len(servers) > 1 else None,
        "gpu": (of("gpu") or [None])[0],
        "cluster": cl,
        "nodes": site.children(cl.id) if cl else [],
    }


def _host(b) -> str:
    return b.hosts[0] if b and b.hosts else b.id if b else "unknown-host"


def build(site: sitefile.Site, seed: int = 7, suffix: str = "", end_sessions: bool = False) -> dict:
    r = roles(site)
    tl = Timeline(seed, suffix)
    h1, h2 = _host(r["home1"]), _host(r["home2"])
    gpu = r["gpu"].id if r["gpu"] else ""
    cluster = r["cluster"].id if r["cluster"] else ""
    legacy = r["legacy"].id if r["legacy"] else ""

    def ag(name, proj, host):
        return {"sid": f"sess-{name}-01", "cwd": f"/work/{proj}", "host": host}

    evolve, swarm = ag("evolve", "alife-evolve", h2), ag("swarm", "swarm-sim", h1)
    ray, mesh = ag("ray", "ray-march", h2), ag("mesh", "mesh-tools", h1)
    cops, backup = ag("cops", "cluster-ops", h2), ag("backup", "backup-tool", h1)
    scratch = ag("scratch", "scratch", h2)
    ops = ag("ops", "ops-vault", h1)

    # evolve: a cluster sweep, with a subagent that pokes the legacy box on the side
    tl.start(evolve, 0)
    tl.chatter(evolve, 2, 17, 30_000, 60_000)
    tl.tool(18, 150, evolve, cmd="cc-job", box=cluster, ctx=70_000)
    xp = {"sid": evolve["sid"], "host": h2, "cwd": evolve["cwd"]}
    tl.ev(
        30,
        "SubagentStart",
        evolve["sid"],
        h2,
        evolve["cwd"],
        aid="agent-explore-01",
        atype="explorer",
    )
    tl.chatter(xp, 31, 37, 5_000, 20_000, aid="agent-explore-01")
    tl.tool(38, 80, xp, cmd="ssh", box=legacy, ctx=24_000, aid="agent-explore-01")
    tl.ev(
        82,
        "SubagentStop",
        evolve["sid"],
        h2,
        evolve["cwd"],
        aid="agent-explore-01",
        ctx=26_000,
        model=MODEL,
    )
    tl.chatter(evolve, 151, 165, 70_000, 110_000)
    tl.stop(evolve, 168, 110_000)

    # swarm: the first GPU job, then a long wait
    tl.start(swarm, 3)
    tl.chatter(swarm, 4, 35, 20_000, 45_000)
    tl.tool(36, 128, swarm, cmd="ssh", box=gpu, ctx=48_000)
    tl.chatter(swarm, 129, 150, 48_000, 70_000)
    tl.stop(swarm, 152, 70_000)

    # ray: wants the GPU while swarm holds it
    tl.start(ray, 8)
    tl.chatter(ray, 9, 60, 40_000, 80_000)
    tl.tool(62, 172, ray, cmd="ssh", box=gpu, ctx=84_000)
    tl.stop(ray, 175, 120_000)

    # mesh: a large download on its own box (no remote box: the network rate shows it)
    tl.start(mesh, 5)
    tl.chatter(mesh, 6, 74, 25_000, 60_000)
    tl.tool(76, 124, mesh, cmd="curl", ctx=62_000)
    tl.chatter(mesh, 125, 160, 62_000, 90_000)
    tl.stop(mesh, 163, 90_000)

    # cops: waiting on S for most of the run
    tl.start(cops, 10)
    tl.chatter(cops, 11, 48, 30_000, 55_000)
    tl.ev(
        49,
        "PreToolUse",
        cops["sid"],
        h2,
        cops["cwd"],
        tool="Bash",
        tuid="tu-cops" + suffix,
        cmd="rm",
    )
    tl.ev(50, "Notification", cops["sid"], h2, cops["cwd"], ntype="permission_prompt")
    tl.ev(157, "PostToolUse", cops["sid"], h2, cops["cwd"], tool="Bash", tuid="tu-cops" + suffix)
    tl.chatter(cops, 159, 182, 55_000, 60_000)

    # backup: context fills, then compacts
    tl.start(backup, 12)
    tl.chatter(backup, 13, 98, 40_000, 190_000)
    tl.tool(98.5, 99.5, backup, name="Read", ctx=192_000)
    tl.tool(100.5, 101.5, backup, name="Read", ctx=28_000)
    tl.chatter(backup, 102, 140, 28_000, 45_000)
    tl.stop(backup, 142, 45_000)

    # scratch: stops, falls asleep, then ssh-es to a box that has just gone dark
    tl.start(scratch, 15)
    tl.chatter(scratch, 16, 38, 10_000, 18_000)
    tl.stop(scratch, 40, 18_000)
    tl.prompt(scratch, 117)
    tl.ev(
        117.5,
        "PreToolUse",
        scratch["sid"],
        h2,
        scratch["cwd"],
        tool="Bash",
        tuid="tu-dead" + suffix,
        cmd="ssh",
        box=legacy,
    )

    # ops: the control room's agent hands work to two subagents, one of which sends a job to the cluster
    tl.start(ops, 4)
    tl.chatter(ops, 5, 24, 15_000, 30_000)
    tl.tool(25, 135, ops, name="Task", ctx=34_000)
    ox = {"sid": ops["sid"], "host": h1, "cwd": ops["cwd"]}
    tl.ev(26, "SubagentStart", ops["sid"], h1, ops["cwd"], aid="agent-plan-01", atype="planner")
    tl.chatter(ox, 27, 70, 4_000, 20_000, aid="agent-plan-01")
    tl.ev(
        72, "SubagentStop", ops["sid"], h1, ops["cwd"], aid="agent-plan-01", ctx=22_000, model=MODEL
    )
    tl.ev(60, "SubagentStart", ops["sid"], h1, ops["cwd"], aid="agent-run-01", atype="runner")
    tl.chatter(ox, 61, 80, 4_000, 16_000, aid="agent-run-01")
    tl.tool(82, 128, ox, cmd="cc-job", box=cluster, ctx=18_000, aid="agent-run-01")
    tl.ev(
        131, "SubagentStop", ops["sid"], h1, ops["cwd"], aid="agent-run-01", ctx=20_000, model=MODEL
    )
    tl.chatter(ops, 137, 170, 34_000, 52_000)
    tl.stop(ops, 172, 52_000)

    if end_sessions:
        for a in (evolve, swarm, ray, mesh, cops, backup, scratch, ops):
            tl.ev(END, "SessionEnd", a["sid"], a["host"], a["cwd"])

    # metrics: a sample every SAMPLE seconds, each box a base plus the effect of whatever is running
    samples = []
    rng = tl.rng
    nodes = r["nodes"]
    node_peak = [0.85, 0.75, 0.55, 0.45]
    node_pods = [5, 4, 3, 2]
    n = int(END / SAMPLE) + 1
    for i in range(n):
        t = i * SAMPLE
        g = lambda s=0.02: rng.gauss(0, s)  # noqa: E731
        boxes: dict = {}
        if r["home1"]:
            dl = ramp(t, 76, 124, 6, 4)
            boxes[r["home1"].id] = {
                "up": True,
                "cpu": 0.14 + 0.05 * dl + g(),
                "mem": 0.46 + g(0.01),
                "rx": 2e5 * (1 + g(1)) ** 2 + dl * 78e6 * (1 + g(0.08)),
            }
        if r["home2"]:
            boxes[r["home2"].id] = {
                "up": True,
                "cpu": 0.22 + 0.1 * ramp(t, 20, 150) + g(),
                "mem": 0.52 + g(0.01),
                "rx": 3e5 * (1 + g(1)) ** 2,
            }
        if r["gpu"]:
            busy = max(ramp(t, 38, 128, 10, 3), ramp(t, 130, 172, 8, 8))
            boxes[gpu] = {
                "up": True,
                "cpu": 0.05 + 0.2 * busy + g(),
                "mem": 0.3 + 0.2 * busy + g(0.01),
                "gpu": 0.03 + 0.9 * busy + g(0.03),
                "vram": 0.08 + 0.66 * busy + g(0.01),
                "rx": 1e5 * (1 + g(1)) ** 2,
            }
        if r["cluster"]:
            sweep = ramp(t, 20, 150, 14, 10)
            tot = 0
            for k, nd in enumerate(nodes):
                pk = node_peak[k % 4]
                pods = round(node_pods[k % 4] * ramp(t, 22 + 4 * k, 150, 18, 4))
                tot += pods
                boxes[nd.id] = {
                    "up": True,
                    "cpu": 0.07 + pk * sweep * (1 + g(0.05)) + g(0.015),
                    "mem": 0.3 + 0.3 * sweep + g(0.01),
                    "rx": 2e5 * (1 + g(1)) ** 2,
                    "pods": pods,
                }
            boxes[cluster] = {
                "up": True,
                "pods": tot,
                "cpu": sum(boxes[nd.id]["cpu"] for nd in nodes) / max(1, len(nodes)),
            }
        if r["legacy"]:
            down = 115 <= t < 178
            boxes[legacy] = (
                {"up": False}
                if down
                else {"up": True, "cpu": 0.03 + abs(g(0.01)), "mem": 0.2 + g(0.005), "rx": 4e4}
            )
        for m in boxes.values():
            for k in ("cpu", "mem", "gpu", "vram"):
                if m.get(k) is not None:
                    m[k] = round(min(1.0, max(0.0, m[k])), 4)
            if m.get("rx") is not None:
                m["rx"] = round(max(0.0, m["rx"]), 1)
        samples.append((t, {"boxes": boxes}))
    for t, body in samples:
        tl.add(t, "metrics", body)
    tl.items.sort(key=lambda x: (x[0], x[1]))
    return {"items": [(t, kind, p) for t, _, kind, p in tl.items], "rooms": ROOMS}


def _post(url: str, body) -> None:
    req = urllib.request.Request(
        url, json.dumps(body).encode(), {"Content-Type": "application/json"}
    )
    urllib.request.urlopen(req, timeout=3).read()


def run(
    base: str,
    site_path: str | None,
    scenario: str = "default",
    speed: float = 1.0,
    loop: bool = False,
    seed: int = 7,
) -> int:
    if scenario != "default":
        print(f"unknown scenario {scenario!r} (known: default)")
        return 2
    path = site_path or str(EXAMPLE)
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
        site = sitefile.parse(doc)
    except (OSError, ValueError) as e:
        print(f"tix live sim: cannot use site file: {e}")
        return 2
    cfg = {
        "long_tool": LONG / speed,
        "very_long_tool": VERY_LONG / speed,
        "idle_after": IDLE / speed,
    }
    n = 0
    while True:
        tl = build(site, seed, suffix=f"~{n}" if n else "", end_sessions=loop)
        _post(base + "/config", {"site": doc, "rooms": tl["rooms"], "cfg": cfg})
        t0 = time.monotonic()
        for t, kind, payload in tl["items"]:
            wait = t / speed - (time.monotonic() - t0)
            if wait > 0:
                time.sleep(wait)
            if kind == "ev":
                _post(base + "/hook", dict(payload, ts=time.time()))
            else:
                _post(base + "/metrics", payload)
        n += 1
        if not loop:
            break
        time.sleep(3 / speed)
    print(f"sim: played {n} pass(es) of the default scenario at {speed}x")
    return 0
