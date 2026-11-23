"""Make a publishable copy of a tix index for screen demos, and check it for leaks.

    python3 scrub_index.py scrub SRC_DB DST_DB DST_VAULT_DIR [--repo TIX_REPO] [--vault REAL_VAULT]
    python3 scrub_index.py check DST_DB [--text FILE ...] [--repo ...] [--vault REAL_VAULT] SRC_DB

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
import hashlib
import os
import random
import re
import sqlite3
import sys
from pathlib import Path

# ---------------------------------------------------------------- invented vocabulary
ROOMS = [  # (title, project names in order of preference, title objects)
    ("graphics",
     "ray-march shadow-cascade mesh-tools gpu-profiler shader-lab splat-view texture-bake light-probe "
     "uv-unwrap render-farm depth-peel bvh-build tone-map sdf-font".split(),
     ["shadow acne in cascade 2", "BVH refit on the GPU", "normal map seams", "tone mapping curve", "mip bias in the sampler",
      "depth prepass", "SDF font atlas", "light probe baking", "screen-space reflections", "mesh simplifier",
      "UV island packing", "ray-march step count", "TAA ghosting", "texture streaming budget", "gizmo picking", "PBR fresnel term"]),
    ("servers",
     "ops-vault k8s-flux backup-rotor net-mapper dns-split nas-scrub power-meter cert-renew log-ship "
     "wake-relay rack-notes mon-board vlan-plan uptime-kit".split(),
     ["backup rotation schedule", "cert renewal hook", "DNS split horizon", "disk scrub report", "flux reconcile loop",
      "VLAN trunk config", "UPS shutdown script", "log shipping filter", "wake-on-LAN relay", "NAS snapshot pruning",
      "alert routing", "ingress timeouts", "node drain order", "metrics retention", "firewall rule audit", "rack inventory sheet"]),
    ("artificial life",
     "alife-evolve boid-flock cell-grid gene-pool neat-lab slime-trail petri-sim morph-grow swarm-field "
     "coral-reef ant-colony lenia-viz mutate-bits food-web".split(),
     ["mutation rate schedule", "boid separation weight", "genome crossover", "novelty archive", "pheromone decay",
      "cellular automaton rules", "fitness plateau", "species clustering", "morphology encoding", "predator prey cycle",
      "population cap", "Lenia kernel", "niche competition", "seeded replays", "energy budget per cell", "lineage tree view"]),
    ("music",
     "synth-rack chord-graph loop-station midi-bridge sample-chop tempo-map reverb-lab tab-render drum-grid "
     "tune-fork wave-scope mix-bus arp-seq lyric-sync".split(),
     ["envelope release click", "MIDI clock drift", "chord voicing search", "sample slicing", "reverb tail length",
      "tempo detection", "loop crossfade", "arpeggiator patterns", "tab export", "oscilloscope trigger",
      "filter resonance", "drum swing", "latency compensation", "wavetable scan", "mixer bus routing", "pitch tracker"]),
    ("web",
     "tide-table link-saver feed-reader form-kit api-gateway cache-warm auth-proxy site-gen state-chart "
     "query-lab pixel-blog ws-relay rate-gate edge-cdn".split(),
     ["rate limit headers", "cache invalidation", "session cookie flags", "feed parser edge cases", "form validation",
      "websocket reconnect", "SQL migration order", "static site build", "OAuth redirect", "tide chart axis",
      "service worker update", "pagination cursor", "CORS preflight", "image lazy loading", "API error shapes", "query planner hints"]),
    ("vr",
     "hand-track room-scale avatar-rig haptic-pad xr-menu spatial-audio comfort-turn passthrough-kit "
     "grab-physics stage-set vr-locomotion mirror-room hud-kit world-seed".split(),
     ["hand pose smoothing", "comfort vignette", "snap turn", "grab joint stiffness", "spatial audio falloff",
      "passthrough blend", "controller haptics", "menu ray pointer", "avatar IK", "teleport arc",
      "reprojection judder", "scale calibration", "world streaming", "mirror reflection cost", "HUD anchoring", "guardian bounds"]),
]
ADJ = ("quiet amber brisk calm deep eager faint gentle hollow keen lunar mellow nimble odd plain rapid sleek "
       "tidy upbeat vivid wild young bright cobalt dusty early fuzzy golden hushed ivory jolly").split()
NOUN = ("lantern harbor meadow orbit quarry ribbon summit thicket anchor beacon canyon delta ember fjord "
        "glacier haven inlet junction kernel ledger mosaic nebula outpost prism ripple signal tundra vertex "
        "willow yard zephyr").split()
GENERIC_OBJ = ["flaky integration test", "config loader", "retry backoff", "CLI help output", "lint warnings",
               "build cache", "error messages", "release script", "dependency bump", "logging format",
               "startup time", "unit test fixtures", "README examples", "type annotations", "data migration"]
VERBS = ["Fix", "Add", "Refactor", "Profile", "Tune", "Port", "Debug", "Document", "Benchmark", "Clean up",
         "Wire up", "Speed up", "Test", "Rework", "Investigate"]
SUBVERBS = ["Explore", "Review", "Survey", "Check", "Trace", "Compare"]
SERVICES = {"claude-code", "codex", "claude-ai", "chatgpt", "chatgpt-group", "aider", "zed", "duet", "duet-session"}
VENDORS = {"anthropic", "openai", "other"}
SOURCES = {"cc-jsonl", "codex-rollout", "agentsview", "claudeai-export", "chatgpt-export"}
KINDS = {"interactive", "subagent", "exec", "sdk", "automated", "web", "channel", "group"}
SAFE_NAMES = set(
    "Bash Read Write Edit MultiEdit Grep Glob WebFetch WebSearch Agent Task ToolSearch TodoWrite NotebookEdit "
    "Skill exec exec_command shell_command apply_patch write_stdin wait wait_agent send_message js tool_result "
    "SubagentHandback compaction other scheduled start subagent".split()
) | {"S message", "agent/subagent message", "task notification", "side-session note", "reminder-only"}
ISO = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z?$")
MODEL_RE = re.compile(r"^(claude|gpt|codex)-[a-z0-9.\-]+$")
EFFORTS = {"low", "medium", "high", "xhigh", "max", "ultra"}
HOSTS = ["machine-1", "machine-2", "machine-3", "machine-4"]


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
    if os.path.exists(a.dst):
        raise SystemExit("destination exists; use a fresh name")
    dst = tixdb.connect(a.dst)

    # real rooms (title-less use: only their project lists and order)
    real_rooms = []
    if a.vault:
        from tix import rooms as roomsmod
        real_rooms = roomsmod.load_rooms(Path(a.vault).expanduser())
    nsess = dict(src.execute("SELECT project, count(*) FROM sessions WHERE project IS NOT NULL GROUP BY 1"))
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
        for _ in range(500):
            f = f"{rng0.choice(ADJ)}-{rng0.choice(NOUN)}"
            if f not in used and not hits(f, bad):
                break
        pmap[p] = f
        used.add(f)
    # fake vault: the rooms, with invented projects only
    vd = Path(a.dst_vault) / "desk" / "rooms"
    vd.mkdir(parents=True, exist_ok=True)
    for i, rr in enumerate(real_rooms[: len(ROOMS)]):
        title = ROOMS[i][0]
        projs = [pmap[p] for p in dict.fromkeys(rr["projects"]) if p in pmap]
        (vd / f"{title.replace(' ', '-')}.md").write_text(
            f"---\ntitle: {title}\norder: {i + 1}\nprojects: [{', '.join(projs)}]\n---\n")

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
        host = hostmap.setdefault(r["host"], HOSTS[len(hostmap) % len(HOSTS)]) if r["host"] else None
        kind = r["kind"] if r["kind"] in KINDS else None
        rows.append((
            msid(r["sid"]), r["service"] if r["service"] in SERVICES else "other",
            r["vendor"] if r["vendor"] in VENDORS else "other", r["source"] if r["source"] in SOURCES else "other",
            h(a.seed, "n" + str(r["native_id"])), msid(r["parent_sid"]), kind, host,
            f"/home/demo/src/{fproj}" if fproj else "/home/demo", title_of(r["sid"], kind, fproj),
            r["started"], r["ended"], fproj, "demo", None, "{}", None, r["n_msgs"]))
    dst.executemany("INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)

    dropped = [0, 0]

    def name_ok(n):
        if n is None:
            return None
        if n in SAFE_NAMES or MODEL_RE.match(n):
            return n
        dropped[0] += 1
        return None

    batch = []
    for r in src.execute("SELECT sid,t0,t1,state,name,wlen FROM states"):
        batch.append((msid(r[0]), r[1], r[2], r[3], name_ok(r[4]), r[5]))
        if len(batch) >= 50000:
            dst.executemany("INSERT INTO states VALUES(?,?,?,?,?,?)", batch)
            batch = []
    dst.executemany("INSERT INTO states VALUES(?,?,?,?,?,?)", batch)
    batch = []
    for r in src.execute("SELECT usage_key,sid,ts,model,effort,input,cache_read,cache_write,output,reasoning,turn_kind,turn FROM usage"):
        mdl = r[3] if r[3] and MODEL_RE.match(r[3]) else None
        tk = r[10] if r[10] in SAFE_NAMES else None
        batch.append((h(a.seed, "u" + str(r[0])), msid(r[1]), r[2], mdl, r[4] if r[4] in EFFORTS else None,
                      r[5], r[6], r[7], r[8], r[9], tk, r[11]))
        if len(batch) >= 50000:
            dst.executemany("INSERT INTO usage VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", batch)
            batch = []
    dst.executemany("INSERT INTO usage VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", batch)
    dst.commit()
    dst.execute("PRAGMA journal_mode=DELETE")
    dst.execute("VACUUM")
    dst.close()
    n = sqlite3.connect(a.dst)
    print("sessions", n.execute("select count(*) from sessions").fetchone()[0],
          "states", n.execute("select count(*) from states").fetchone()[0],
          "usage", n.execute("select count(*) from usage").fetchone()[0],
          "projects", n.execute("select count(distinct project) from sessions").fetchone()[0],
          "redraws", redraws, "names_dropped", dropped[0], "sensitive_terms", len(bad))


# ---------------------------------------------------------------- check
def main_check(a) -> None:
    bad = sensitive_set(a.src, a.vault)
    con = sqlite3.connect(f"file:{a.dst}?mode=ro", uri=True)
    idcols = {"sid", "parent_sid", "native_id", "usage_key"}
    # columns that hold only fixed public vocabulary (harness, vendor, state, tool and model names)
    # by allowlist; a real term such as a common word can sit inside e.g. a model id legitimately
    vocab = {"service", "vendor", "source", "kind", "state", "name", "model", "effort", "turn_kind"}
    cells, hit_cells = 0, 0
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'fts%'")]
    for t in tables:
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({t})")
                if (r[2] or "").upper() in ("TEXT", "") and r[1] not in idcols | vocab]
        for c in cols:
            vals = [str(v) for (v,) in con.execute(f"SELECT DISTINCT {c} FROM {t} WHERE {c} IS NOT NULL")
                    if not ISO.match(str(v))]  # timestamps are digits only
            cells += len(vals)
            blob = "\n".join(vals).lower()
            hit_cells += sum(1 for b in bad if b in blob)
    # ids are hex hashes behind a service prefix; check the prefixes, and that no free pages or
    # message text are left in the file
    pre = {v.split(":", 1)[0] for (v,) in con.execute("SELECT DISTINCT sid FROM sessions")}
    assert pre <= SERVICES | {"other"}, "unexpected id prefix"
    assert all(re.fullmatch(r"[a-z\-]+:[0-9a-f]{24}", v) for (v,) in con.execute("SELECT DISTINCT sid FROM sessions"))
    free = con.execute("PRAGMA freelist_count").fetchone()[0]
    nmsg = con.execute("SELECT count(*) FROM messages").fetchone()[0]
    raw_hits = free + nmsg
    txt_hits = 0
    # page dumps carry the viewer's own fixed wording; words that occur in the viewer's static files
    # (--ui) are blanked from the dumps first, so only data-derived text is held to the check
    ui = set()
    for f in a.ui:
        ui |= set(re.findall(r"[a-z0-9]+", Path(f).read_text(errors="replace").lower()))
    for f in a.text:
        t = Path(f).read_text(errors="replace").lower()
        t = re.sub(r"claude-[a-z\-]+|chatgpt[a-z\-]*|codex|duet[a-z\-]*", " ", t)  # harness names
        if f.endswith("api.txt"):  # JSON keys are fixed vocabulary
            t = re.sub(r'"[a-z_0-9]+":', " ", t)
        else:
            t = re.sub(r"[a-z0-9]+", lambda m: " " if m.group(0) in ui else m.group(0), t)
        txt_hits += hits(t, bad)
    print(f"sensitive_terms {len(bad)} distinct_text_cells {cells} cell_hits {hit_cells} "
          f"free_pages_plus_messages {raw_hits} text_files {len(a.text)} text_hits {txt_hits}")
    if hit_cells or raw_hits or txt_hits:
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
    a = ap.parse_args()
    {"scrub": main_scrub, "check": main_check}[a.cmd](a)


if __name__ == "__main__":
    main()
