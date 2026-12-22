"""Make a publishable copy of a tix index for screen demos, and check it for leaks.

    python3 scrub_index.py scrub SRC_DB DST_DB DST_VAULT_DIR [--repo TIX_REPO] [--vault REAL_VAULT]
    python3 scrub_index.py check DST_DB SRC_DB [--text FILE ...] [--ui FILE ...] [--dst-vault DIR] [--vault REAL_VAULT]

The copy keeps the shape and the timing of the real data (sessions, parent links, states, token
counts, durations) and replaces every free-text value with an invented one. Only an allowlist of
columns is carried over: ids are re-hashed, timestamps and numbers are kept, tool and model names
survive only when they are on a fixed list of generic names, and everything else is invented or
blank. Messages, spans and quota are not copied at all. Projects are renamed one-to-many onto
invented names, and the real vault's rooms become invented rooms in DST_VAULT_DIR/desk/rooms.

`check` rebuilds the set of real sensitive strings from SRC_DB and the real vault at run time
(project, room, host, title and cwd-basename values of 4+ characters, vault project slugs), never
prints or stores it, and reports only counts of hits in the scrubbed DB's text cells and in any
--text files (page text dumps). `scrub` applies the same set while inventing text, so a candidate
that contains a real string is redrawn.
"""

import argparse
import datetime
import hashlib
import json
import math
import os
import random
import re
import sqlite3
import sys
from pathlib import Path

# ---------------------------------------------------------------- invented vocabulary
ROOMS = [  # (title, project names in order of preference, title objects)
    (
        "graphics",
        [
            "ray-march",
            "shadow-cascade",
            "mesh-tools",
            "gpu-profiler",
            "shader-lab",
            "splat-view",
            "texture-bake",
            "light-probe",
            "uv-unwrap",
            "render-farm",
            "depth-peel",
            "bvh-build",
            "tone-map",
            "sdf-font",
        ],
        [
            "shadow acne in cascade 2",
            "BVH refit on the GPU",
            "normal map seams",
            "tone mapping curve",
            "mip bias in the sampler",
            "depth prepass",
            "SDF font atlas",
            "light probe baking",
            "screen-space reflections",
            "mesh simplifier",
            "UV island packing",
            "ray-march step count",
            "TAA ghosting",
            "texture streaming budget",
            "gizmo picking",
            "PBR fresnel term",
        ],
    ),
    (
        "servers",
        [
            "ops-vault",
            "k8s-flux",
            "backup-rotor",
            "net-mapper",
            "dns-split",
            "nas-scrub",
            "power-meter",
            "cert-renew",
            "log-ship",
            "wake-relay",
            "rack-notes",
            "mon-board",
            "vlan-plan",
            "uptime-kit",
        ],
        [
            "backup rotation schedule",
            "cert renewal hook",
            "DNS split horizon",
            "disk scrub report",
            "flux reconcile loop",
            "VLAN trunk config",
            "UPS shutdown script",
            "log shipping filter",
            "wake-on-LAN relay",
            "NAS snapshot pruning",
            "alert routing",
            "ingress timeouts",
            "node drain order",
            "metrics retention",
            "firewall rule audit",
            "rack inventory sheet",
        ],
    ),
    (
        "artificial life",
        [
            "alife-evolve",
            "boid-flock",
            "cell-grid",
            "gene-pool",
            "neat-lab",
            "slime-trail",
            "petri-sim",
            "morph-grow",
            "swarm-field",
            "coral-reef",
            "ant-colony",
            "lenia-viz",
            "mutate-bits",
            "food-web",
        ],
        [
            "mutation rate schedule",
            "boid separation weight",
            "genome crossover",
            "novelty archive",
            "pheromone decay",
            "cellular automaton rules",
            "fitness plateau",
            "species clustering",
            "morphology encoding",
            "predator prey cycle",
            "population cap",
            "Lenia kernel",
            "niche competition",
            "seeded replays",
            "energy budget per cell",
            "lineage tree view",
        ],
    ),
    (
        "music",
        [
            "synth-rack",
            "chord-graph",
            "loop-station",
            "midi-bridge",
            "sample-chop",
            "tempo-map",
            "reverb-lab",
            "tab-render",
            "drum-grid",
            "tune-fork",
            "wave-scope",
            "mix-bus",
            "arp-seq",
            "lyric-sync",
        ],
        [
            "envelope release click",
            "MIDI clock drift",
            "chord voicing search",
            "sample slicing",
            "reverb tail length",
            "tempo detection",
            "loop crossfade",
            "arpeggiator patterns",
            "tab export",
            "oscilloscope trigger",
            "filter resonance",
            "drum swing",
            "latency compensation",
            "wavetable scan",
            "mixer bus routing",
            "pitch tracker",
        ],
    ),
    (
        "web",
        [
            "tide-table",
            "link-saver",
            "feed-reader",
            "form-kit",
            "api-gateway",
            "cache-warm",
            "auth-proxy",
            "site-gen",
            "state-chart",
            "query-lab",
            "pixel-blog",
            "ws-relay",
            "rate-gate",
            "edge-cdn",
        ],
        [
            "rate limit headers",
            "cache invalidation",
            "session cookie flags",
            "feed parser edge cases",
            "form validation",
            "websocket reconnect",
            "SQL migration order",
            "static site build",
            "OAuth redirect",
            "tide chart axis",
            "service worker update",
            "pagination cursor",
            "CORS preflight",
            "image lazy loading",
            "API error shapes",
            "query planner hints",
        ],
    ),
    (
        "vr",
        [
            "hand-track",
            "room-scale",
            "avatar-rig",
            "haptic-pad",
            "xr-menu",
            "spatial-audio",
            "comfort-turn",
            "passthrough-kit",
            "grab-physics",
            "stage-set",
            "vr-locomotion",
            "mirror-room",
            "hud-kit",
            "world-seed",
        ],
        [
            "hand pose smoothing",
            "comfort vignette",
            "snap turn",
            "grab joint stiffness",
            "spatial audio falloff",
            "passthrough blend",
            "controller haptics",
            "menu ray pointer",
            "avatar IK",
            "teleport arc",
            "reprojection judder",
            "scale calibration",
            "world streaming",
            "mirror reflection cost",
            "HUD anchoring",
            "guardian bounds",
        ],
    ),
]
ADJ = [
    "quiet",
    "amber",
    "brisk",
    "calm",
    "deep",
    "eager",
    "faint",
    "gentle",
    "hollow",
    "keen",
    "lunar",
    "mellow",
    "nimble",
    "odd",
    "plain",
    "rapid",
    "sleek",
    "tidy",
    "upbeat",
    "vivid",
    "wild",
    "young",
    "bright",
    "cobalt",
    "dusty",
    "early",
    "fuzzy",
    "golden",
    "hushed",
    "ivory",
    "jolly",
]
NOUN = [
    "lantern",
    "harbor",
    "meadow",
    "orbit",
    "quarry",
    "ribbon",
    "summit",
    "thicket",
    "anchor",
    "beacon",
    "canyon",
    "delta",
    "ember",
    "fjord",
    "glacier",
    "haven",
    "inlet",
    "junction",
    "kernel",
    "ledger",
    "mosaic",
    "nebula",
    "outpost",
    "prism",
    "ripple",
    "signal",
    "tundra",
    "vertex",
    "willow",
    "yard",
    "zephyr",
]
GENERIC_OBJ = [
    "flaky integration test",
    "config loader",
    "retry backoff",
    "CLI help output",
    "lint warnings",
    "build cache",
    "error messages",
    "release script",
    "dependency bump",
    "logging format",
    "startup time",
    "unit test fixtures",
    "README examples",
    "type annotations",
    "data migration",
]
VERBS = [
    "Fix",
    "Add",
    "Refactor",
    "Profile",
    "Tune",
    "Port",
    "Debug",
    "Document",
    "Benchmark",
    "Clean up",
    "Wire up",
    "Speed up",
    "Test",
    "Rework",
    "Investigate",
]
SUBVERBS = ["Explore", "Review", "Survey", "Check", "Trace", "Compare"]
SERVICES = {
    "claude-code",
    "codex",
    "claude-ai",
    "chatgpt",
    "chatgpt-group",
    "aider",
    "zed",
    "duet",
    "duet-session",
}
VENDORS = {"anthropic", "openai", "other"}
SOURCES = {"cc-jsonl", "codex-rollout", "agentsview", "claudeai-export", "chatgpt-export"}
KINDS = {"interactive", "subagent", "exec", "sdk", "automated", "web", "channel", "group"}
SAFE_NAMES = set(
    [
        "Bash",
        "Read",
        "Write",
        "Edit",
        "MultiEdit",
        "Grep",
        "Glob",
        "WebFetch",
        "WebSearch",
        "Agent",
        "Task",
        "ToolSearch",
        "TodoWrite",
        "NotebookEdit",
        "Skill",
        "exec",
        "exec_command",
        "shell_command",
        "apply_patch",
        "write_stdin",
        "wait",
        "wait_agent",
        "send_message",
        "js",
        "tool_result",
        "SubagentHandback",
        "compaction",
        "other",
        "scheduled",
        "start",
        "subagent",
    ]
) | {
    "S message",
    "agent/subagent message",
    "task notification",
    "side-session note",
    "reminder-only",
}
STATES = {
    "inference",
    "tool",
    "subagent",
    "wait_background",
    "wait_s",
    "wait_other",
    "harness",
    "gap",
}
ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z")
# a public model id is a family, then only version numbers and words from this fixed list; a private
# alias such as gpt-<client>-<project> has a word that is not on it and is dropped
MODEL_FAMILIES = {"claude", "gpt", "codex"}
MODEL_WORDS = {
    "opus",
    "sonnet",
    "haiku",
    "fable",
    "codex",
    "mini",
    "nano",
    "pro",
    "astra",
    "max",
    "spark",
    "preview",
    "latest",
    "turbo",
    "instant",
}
MODEL_NUM = re.compile(r"\d+(\.\d+)?(\[1m\])?")
EFFORTS = {"low", "medium", "high", "xhigh", "max", "ultra"}
HOSTS = ["machine-1", "machine-2", "machine-3", "machine-4"]


def public_model(n) -> bool:
    if not isinstance(n, str) or len(n) > 64:
        return False
    head, *rest = n.split("-")
    return (
        head in MODEL_FAMILIES
        and bool(rest)
        and all(p in MODEL_WORDS or MODEL_NUM.fullmatch(p) for p in rest)
    )


def safe_name(n) -> bool:
    return isinstance(n, str) and (n in SAFE_NAMES or public_model(n))


def iso_ok(v) -> bool:
    """A real timestamp in the normalized form, not just something that looks like one."""
    if not isinstance(v, str) or not ISO.fullmatch(v):
        return False
    try:
        datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def num_ok(v, integer: bool = False) -> bool:
    """A finite non-negative number of the right type (SQLite columns can hold text)."""
    if isinstance(v, bool) or not isinstance(v, int if integer else (int, float)):
        return False
    return math.isfinite(v) and v >= 0


def alias_for(rng, used: set[str], bad: set[str]) -> str:
    """An unused invented project name with no real string in it; raises when none is left."""
    for _ in range(500):
        f = f"{rng.choice(ADJ)}-{rng.choice(NOUN)}"
        if f not in used and not hits(f, bad):
            return f
    for a in ADJ:  # random draws gave out: walk the whole pool before giving up
        for n in NOUN:
            f = f"{a}-{n}"
            if f not in used and not hits(f, bad):
                return f
    raise SystemExit(
        "no clean unused project alias left; extend ADJ/NOUN or trim the sensitive set"
    )


def room_title(i: int, bad: set[str]) -> str:
    for t in (ROOMS[i][0], f"workspace {i + 1}", f"area {i + 1}"):
        if not hits(t, bad):
            return t
    raise SystemExit("no clean room title")


def check_fresh(dst_db: str, dst_vault: str, vault: str | None) -> None:
    """Refuse a reused destination: output goes to new places only, never over or beside real notes."""
    if os.path.exists(dst_db):
        raise SystemExit("destination exists; use a fresh name")
    v = Path(dst_vault).expanduser().resolve()
    if v.exists() and (not v.is_dir() or any(v.iterdir())):
        raise SystemExit("destination vault must be a new or empty directory")
    if vault:
        rv = Path(vault).expanduser().resolve()
        if v == rv or rv in v.parents or v in rv.parents:
            raise SystemExit("destination vault overlaps the real vault")


# ---------------------------------------------------------------- real sensitive set (never printed)
def sensitive_set(src_db: str, vault: str | None) -> set[str]:
    con = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True)
    out: set[str] = set()
    for col in ("project", "hint", "host", "title"):
        for (v,) in con.execute(f"SELECT DISTINCT {col} FROM sessions WHERE {col} IS NOT NULL"):
            out.add(str(v))
    for (v,) in con.execute("SELECT DISTINCT cwd FROM sessions WHERE cwd IS NOT NULL"):
        out.add(os.path.basename(str(v).rstrip("/")))
    con.close()
    if vault:
        v = Path(vault).expanduser()
        if not v.is_dir():
            raise SystemExit("vault is not a directory; the sensitive set would be incomplete")
        for f in (v / "projects").glob("*.md"):
            out.add(f.stem)
        for f in (v / "desk" / "rooms").glob("*.md"):
            out.add(f.stem)
            m = re.search(r"^title:\s*(.+)$", f.read_text(errors="replace"), re.M)
            if m:
                out.add(m.group(1).strip().strip("\"'"))
            m = re.search(r"^projects:\s*\[(.*)\]", f.read_text(errors="replace"), re.M)
            if m:
                out |= {x.strip().strip("\"'") for x in m.group(1).split(",")}
    return {s.lower() for s in out if len(s) >= 4}


def hits(text: str, bad: set[str]) -> int:
    t = text.lower()
    return sum(1 for b in bad if b in t)


# ---------------------------------------------------------------- scrub
def h(seed: str, s: str, n: int = 24) -> str:
    return hashlib.sha256(f"{seed}|{s}".encode()).hexdigest()[:n]


def main_scrub(a) -> None:
    sys.path.insert(0, str(Path(a.repo).expanduser()))
    from tix import db as tixdb  # the real schema, so the copy loads in any viewer version

    check_fresh(a.dst, a.dst_vault, a.vault)
    bad = sensitive_set(a.src, a.vault)
    redraws = 0

    def clean(fn, rng):
        """Draw from fn until the text holds no real sensitive string."""
        nonlocal redraws
        for _ in range(200):
            s = fn(rng)
            if not hits(s, bad):
                return s
            redraws += 1
        raise SystemExit("could not draw a clean string")

    src = sqlite3.connect(f"file:{a.src}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    dst = tixdb.connect(a.dst)

    # real rooms (title-less use: only their project lists and order)
    real_rooms = []
    if a.vault:
        from tix import rooms as roomsmod

        real_rooms = roomsmod.load_rooms(Path(a.vault).expanduser())
    nsess = dict(
        src.execute("SELECT project, count(*) FROM sessions WHERE project IS NOT NULL GROUP BY 1")
    )
    pmap: dict[str, str] = {}
    pool_room: dict[str, int] = {}  # fake project -> room index
    used: set[str] = set()
    for i, rr in enumerate(real_rooms[: len(ROOMS)]):
        names = [n for n in ROOMS[i][1] if not hits(n, bad)]
        for p in sorted(dict.fromkeys(rr["projects"]), key=lambda p: -nsess.get(p, 0)):
            if p in nsess and p not in pmap and names:
                f = names.pop(0)
                pmap[p], pool_room[f] = f, i
                used.add(f)
    rng0 = random.Random("names")
    for p in sorted(nsess, key=lambda p: (-nsess[p], p)):
        if p in pmap:
            continue
        f = alias_for(rng0, used, bad)
        pmap[p] = f
        used.add(f)
    # fake vault: the rooms, with invented projects only
    vd = Path(a.dst_vault) / "desk" / "rooms"
    vd.mkdir(parents=True, exist_ok=True)
    for i, rr in enumerate(real_rooms[: len(ROOMS)]):
        title = room_title(i, bad)
        projs = [pmap[p] for p in dict.fromkeys(rr["projects"]) if p in pmap]
        (vd / f"{title.replace(' ', '-')}.md").write_text(
            f"---\ntitle: {title}\norder: {i + 1}\nprojects: [{', '.join(projs)}]\n---\n"
        )

    hostmap: dict[str, str] = {}

    def title_of(sid, kind, fproj):
        rng = random.Random(h("t", sid))
        room = pool_room.get(fproj)
        objs = ROOMS[room][2] if room is not None else GENERIC_OBJ

        def draw(r):
            verb = r.choice(SUBVERBS if kind == "subagent" else VERBS)
            s = f"{verb} {r.choice(objs)}"
            return s + (f" (round {r.randint(2, 4)})" if r.random() < 0.12 else "")

        return clean(draw, rng)

    sidmap: dict[str, str] = {}

    def msid(s):
        if s is None:
            return None
        if s not in sidmap:
            svc = s.split(":", 1)[0]
            sidmap[s] = (svc if svc in SERVICES else "other") + ":" + h(a.seed, s)
        return sidmap[s]

    rows = []
    for r in src.execute("SELECT * FROM sessions"):
        fproj = pmap.get(r["project"]) if r["project"] else None
        host = (
            hostmap.setdefault(r["host"], HOSTS[len(hostmap) % len(HOSTS)]) if r["host"] else None
        )
        kind = r["kind"] if r["kind"] in KINDS else None
        rows.append(
            (
                msid(r["sid"]),
                r["service"] if r["service"] in SERVICES else "other",
                r["vendor"] if r["vendor"] in VENDORS else "other",
                r["source"] if r["source"] in SOURCES else "other",
                h(a.seed, "n" + str(r["native_id"])),
                msid(r["parent_sid"]),
                kind,
                host,
                f"/home/demo/src/{fproj}" if fproj else "/home/demo",
                title_of(r["sid"], kind, fproj),
                r["started"] if iso_ok(r["started"]) else None,
                r["ended"] if iso_ok(r["ended"]) else None,
                fproj,
                "demo",
                None,
                "{}",
                None,
                r["n_msgs"] if num_ok(r["n_msgs"], True) else None,
            )
        )
    dst.executemany("INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)

    dropped = [0, 0]  # names dropped, values dropped or rows skipped for a wrong type

    def name_ok(n):
        if n is None:
            return None
        if safe_name(n):
            return n
        dropped[0] += 1
        return None

    def keep(ok, v):
        if v is None or ok:
            return v
        dropped[1] += 1
        return None

    batch = []
    for r in src.execute("SELECT sid,t0,t1,state,name,wlen FROM states"):
        if not (num_ok(r[1]) and num_ok(r[2]) and r[3] in STATES):
            dropped[1] += 1
            continue
        batch.append((msid(r[0]), r[1], r[2], r[3], name_ok(r[4]), keep(num_ok(r[5]), r[5])))
        if len(batch) >= 50000:
            dst.executemany("INSERT INTO states VALUES(?,?,?,?,?,?)", batch)
            batch = []
    dst.executemany("INSERT INTO states VALUES(?,?,?,?,?,?)", batch)
    batch = []
    for r in src.execute(
        "SELECT usage_key,sid,ts,model,effort,input,cache_read,cache_write,output,reasoning,turn_kind,turn FROM usage"
    ):
        mdl = r[3] if public_model(r[3]) else None
        tk = r[10] if r[10] in SAFE_NAMES else None
        ints = [keep(num_ok(v, True), v) for v in (r[5], r[6], r[7], r[8], r[9], r[11])]
        batch.append(
            (
                h(a.seed, "u" + str(r[0])),
                msid(r[1]),
                keep(iso_ok(r[2]), r[2]),
                mdl,
                r[4] if r[4] in EFFORTS else None,
                *ints[:5],
                tk,
                ints[5],
            )
        )
        if len(batch) >= 50000:
            dst.executemany("INSERT INTO usage VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", batch)
            batch = []
    dst.executemany("INSERT INTO usage VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", batch)
    for t in ("changes", "meta", "peers"):  # sync bookkeeping, filled by triggers
        dst.execute(f"DELETE FROM {t}")
    dst.commit()
    dst.execute("PRAGMA journal_mode=DELETE")
    dst.execute("VACUUM")
    dst.close()
    n = sqlite3.connect(a.dst)
    print(
        "sessions",
        n.execute("select count(*) from sessions").fetchone()[0],
        "states",
        n.execute("select count(*) from states").fetchone()[0],
        "usage",
        n.execute("select count(*) from usage").fetchone()[0],
        "projects",
        n.execute("select count(distinct project) from sessions").fetchone()[0],
        "redraws",
        redraws,
        "names_dropped",
        dropped[0],
        "sensitive_terms",
        len(bad),
    )


# ---------------------------------------------------------------- check
COMPOUND = re.compile(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*")
SID_RE = re.compile(r"[a-z\-]+:[0-9a-f]{24}")
HEX_RE = re.compile(r"[0-9a-f]{24}")
CWD_RE = re.compile(r"/home/demo(/src/[a-z0-9\-]+)?")
# every column the scrub fills, by exact allowed values (None = NULL only; a function = validator)
EXACT = {
    ("sessions", "service"): lambda v: v in SERVICES | {"other"},
    ("sessions", "vendor"): lambda v: v in VENDORS,
    ("sessions", "source"): lambda v: v in SOURCES | {"other"},
    ("sessions", "kind"): lambda v: v in KINDS,
    ("sessions", "host"): lambda v: v in HOSTS,
    ("sessions", "map_how"): lambda v: v == "demo",
    ("sessions", "paths"): lambda v: v == "{}",
    ("sessions", "hint"): lambda v: False,
    ("sessions", "file"): lambda v: False,
    ("sessions", "cwd"): lambda v: bool(CWD_RE.fullmatch(v)),
    ("sessions", "sid"): lambda v: bool(SID_RE.fullmatch(v)),
    ("sessions", "parent_sid"): lambda v: bool(SID_RE.fullmatch(v)),
    ("sessions", "native_id"): lambda v: bool(HEX_RE.fullmatch(v)),
    ("sessions", "started"): iso_ok,
    ("sessions", "ended"): iso_ok,
    ("states", "sid"): lambda v: bool(SID_RE.fullmatch(v)),
    ("states", "state"): lambda v: v in STATES,
    ("states", "name"): safe_name,
    ("usage", "sid"): lambda v: bool(SID_RE.fullmatch(v)),
    ("usage", "usage_key"): lambda v: bool(HEX_RE.fullmatch(v)),
    ("usage", "ts"): iso_ok,
    ("usage", "model"): public_model,
    ("usage", "effort"): lambda v: v in EFFORTS,
    ("usage", "turn_kind"): lambda v: v in SAFE_NAMES,
}
FILLED = {"sessions", "states", "usage"}


def public_vocab(v: str) -> bool:
    return (
        v in SAFE_NAMES
        or v in SERVICES
        or v in VENDORS
        or v in SOURCES
        or v in KINDS
        or v in STATES
        or v in EFFORTS
        or v in HOSTS
        or public_model(v)
    )


def api_hits(text: str, bad: set[str], ui: set[str]) -> int:
    """Hits in captured API bodies (one JSON document per line). Values are checked whole: only an
    exact public-vocabulary value is exempt. Keys are exempt only when the viewer's own files spell
    them. A line that is not JSON is checked as plain text with no exemption."""
    n = 0
    stack = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            stack.append(json.loads(line))
        except ValueError:
            n += hits(line, bad)
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            for k, v in o.items():
                if str(k).lower() not in ui:
                    n += hits(str(k), bad)
                stack.append(v)
        elif isinstance(o, list):
            stack.extend(o)
        elif isinstance(o, str) and not public_vocab(o):
            n += hits(o, bad)
    return n


def dom_hits(text: str, bad: set[str], ui: set[str]) -> int:
    """Hits in a page text dump. A whole word or hyphen/dot/underscore-joined compound is blanked
    only when it is, as spelled, in the viewer's own files (ui) or is public vocabulary; a sensitive
    term inside a longer data compound (theme-private) is therefore still seen."""
    t = COMPOUND.sub(
        lambda m: " " if m.group(0) in ui or public_vocab(m.group(0)) else m.group(0), text.lower()
    )
    return hits(t, bad)


def ui_vocab_from_text(text: str) -> set[str]:
    ui: set[str] = set()
    for c in COMPOUND.findall(text.lower()):
        ui.add(c)
        if re.fullmatch(r"[a-z0-9]+(\.[a-z0-9]+)+", c):  # state.theme also spells the word theme
            ui.update(c.split("."))
    return ui


def ui_vocab(files) -> set[str]:
    ui: set[str] = set()
    for f in files:
        ui |= ui_vocab_from_text(Path(f).read_text(errors="replace"))
    return ui


def vault_hits(root: Path, bad: set[str]) -> int:
    """Hits in the invented vault's file names and contents; it may hold only desk/rooms/*.md."""
    n = 0
    for f in root.rglob("*"):
        rel = f.relative_to(root)
        n += hits(str(rel), bad)
        if f.is_file():
            if not (
                len(rel.parts) == 3 and rel.parts[:2] == ("desk", "rooms") and f.suffix == ".md"
            ):
                n += 1  # a file that should not be there
            else:
                n += hits(f.read_text(errors="replace"), bad)
    return n


def db_problems(con, bad: set[str]) -> tuple[int, int, int]:
    """(distinct text cells scanned, cells with a real string in them, values breaking the schema)."""
    cells = hit_cells = bad_vals = 0
    tables = [
        r[0]
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'fts%' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    for t in tables:
        if t not in FILLED:  # messages, spans, quota, files and anything else must be empty
            bad_vals += con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            continue
        for _, c, typ, *_r in con.execute(f"PRAGMA table_info({t})"):
            typ = (typ or "").upper()
            if typ in ("INTEGER", "REAL"):  # non-STRICT columns can hold text
                bad_vals += con.execute(
                    f"SELECT count(*) FROM {t} WHERE typeof({c}) NOT IN ('integer','real','null')"
                ).fetchone()[0]
                continue
            exact = EXACT.get((t, c))
            vals = [
                v for (v,) in con.execute(f"SELECT DISTINCT {c} FROM {t} WHERE {c} IS NOT NULL")
            ]
            if exact:
                bad_vals += sum(1 for v in vals if not (isinstance(v, str) and exact(v)))
                continue
            vals = [str(v) for v in vals]
            cells += len(vals)
            blob = "\n".join(vals).lower()
            hit_cells += sum(1 for b in bad if b in blob)
    return cells, hit_cells, bad_vals


def main_check(a) -> None:
    bad = sensitive_set(a.src, a.vault)
    if not bad:
        raise SystemExit(
            "sensitive set is empty (wrong source or vault?); refusing to report a pass"
        )
    con = sqlite3.connect(f"file:{a.dst}?mode=ro", uri=True)
    cells, hit_cells, bad_vals = db_problems(con, bad)
    free = con.execute("PRAGMA freelist_count").fetchone()[0]
    nmsg = con.execute("SELECT count(*) FROM messages").fetchone()[0]
    raw_hits = free + nmsg
    ui = ui_vocab(a.ui)
    txt_hits = 0
    for f in a.text:
        t = Path(f).read_text(errors="replace")
        txt_hits += api_hits(t, bad, ui) if f.endswith("api.txt") else dom_hits(t, bad, ui)
    vh = vault_hits(Path(a.dst_vault), bad) if a.dst_vault else 0
    print(
        f"sensitive_terms {len(bad)} distinct_text_cells {cells} cell_hits {hit_cells} bad_values {bad_vals} "
        f"free_pages_plus_messages {raw_hits} text_files {len(a.text)} text_hits {txt_hits} vault_hits {vh}"
    )
    if hit_cells or bad_vals or raw_hits or txt_hits or vh:
        sys.exit(1)


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scrub")
    s.add_argument("src")
    s.add_argument("dst")
    s.add_argument("dst_vault")
    s.add_argument("--repo", default="~/code/transcript-index")
    s.add_argument("--vault", default="~/org")
    s.add_argument("--seed", default="demo")
    c = sub.add_parser("check")
    c.add_argument("dst")
    c.add_argument("src")
    c.add_argument("--vault", default="~/org")
    c.add_argument("--text", action="append", default=[])
    c.add_argument("--ui", action="append", default=[])
    c.add_argument(
        "--dst-vault", default=None, help="the invented vault written by scrub; checked too"
    )
    a = ap.parse_args()
    {"scrub": main_scrub, "check": main_check}[a.cmd](a)


if __name__ == "__main__":
    main()
