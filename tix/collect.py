"""Bring other hosts' agent logs to the indexing host, one folder per host.

    $TIX_LOGS/<host>/.claude/projects/...     the same layout as that host's home
    $TIX_LOGS/<host>/.codex/sessions/...

The folder a log sits in says which host made it. Copies are one-way over ssh and rsync, and nothing
is ever deleted here: a host may prune its own logs, and this copy stays.

A host that also receives other hosts' logs (a shared folder such as Syncthing) must not have those
filed under its name. So a path another host's folder already holds is never taken, and while
Syncthing can still say who made a file, its answer decides. A fresh file it does not know yet waits
for a later run; an old one is something Syncthing never carried, so it is the host's own.
"""

from __future__ import annotations

import os
import re
import shlex
import sqlite3
import subprocess
import time
from collections.abc import Callable, Collection, Iterable, Iterator
from pathlib import Path

HOME = Path.home()
CONFIG = Path(os.environ.get("TIX_COLLECT", HOME / ".config/tix/collect"))
# What to take, relative to a home. Named one by one: these trees sit beside credentials.
TREES = (
    ".claude/projects",
    ".codex/sessions",
    ".codex/archived_sessions",
    ".gemini/antigravity/brain",
    ".gemini/antigravity/conversation_summaries.db",
    ".gemini/antigravity-cli/brain",
    ".gemini/antigravity-cli/conversation_summaries.db",
    ".gemini/antigravity-cli/history.jsonl",
)
# Second copies of a transcript, and Claude's per-host memory.
SKIP_DIRS = ("remote-control", "memory")
SSH = ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10")

Stat = tuple[int, int]  # size, whole seconds of mtime
SETTLED = 86400  # seconds after which Syncthing would know a file it carries
ROLLOUT = re.compile(
    r"\.codex/archived_sessions/(rollout-(\d{4})-(\d\d)-(\d\d)T.*\.jsonl)(\.zst)?$"
)


class CollectError(RuntimeError):
    pass


def logs_dir() -> Path | None:
    v = os.environ.get("TIX_LOGS")
    return Path(v).expanduser() if v else None


def host_of(path: str, logs: Path | None = None) -> str | None:
    """The host whose folder holds path, or None for a path outside the collected logs."""
    logs = logs or logs_dir()
    if logs is None or not path.startswith(f"{logs}/"):
        return None
    return path[len(str(logs)) + 1 :].split("/", 1)[0]


def homes() -> list[Path]:
    """Every collected host's folder, in name order."""
    logs = logs_dir()
    if logs is None or not logs.is_dir():
        return []
    return sorted(d for d in logs.iterdir() if d.is_dir() and not d.name.startswith("."))


def read_config(path: Path = CONFIG) -> dict[str, str]:
    """host name -> ssh destination, from lines of `HOST [DESTINATION]`."""
    out = {}
    try:
        lines = path.read_text().splitlines()
    except OSError as e:
        raise CollectError(f"no host list at {path} ({e.strerror})") from None
    for line in lines:
        parts = line.split("#", 1)[0].split()
        if not parts:
            continue
        host, dest = parts[0], parts[-1]
        if "/" in host or host.startswith((".", "-")) or dest.startswith("-") or len(parts) > 2:
            raise CollectError(f"bad line in {path}: {line!r}")
        out[host] = dest
    return out


def wanted(rel: str) -> bool:
    if not any(rel == t or rel.startswith(t + "/") for t in TREES):
        return False
    parts = rel.split("/")
    return ".." not in parts and not any(d in parts[:-1] for d in SKIP_DIRS)


def scan(home: Path) -> dict[str, Stat]:
    """Log files under a local home: relative path -> (size, mtime)."""
    out = {}
    for tree in TREES:
        top = home / tree
        files: Iterable[str]
        if top.is_file():
            files = [str(top)]
        else:
            files = (os.path.join(d, f) for d, _, fs in os.walk(top) for f in fs)
        for p in files:
            rel = p[len(str(home)) + 1 :]
            if not wanted(rel) or os.path.islink(p):
                continue
            try:
                st = os.stat(p)
            except OSError:
                continue
            out[rel] = (st.st_size, int(st.st_mtime))
    return out


def parse_listing(raw: bytes) -> dict[str, Stat]:
    out = {}
    for row in raw.split(b"\0"):
        if not row:
            continue
        size, mtime, rel = row.split(b" ", 2)
        name = os.fsdecode(rel)
        if wanted(name):
            out[name] = (int(size), int(float(mtime)))
    return out


def remote_scan(dest: str) -> dict[str, Stat]:
    trees = " ".join(shlex.quote(t) for t in TREES)
    # Missing trees are normal; a missing home or a dead link is not, hence the end mark.
    script = (
        f'cd && for t in {trees}; do [ -e "$t" ] && find "$t" -type f'
        " -printf '%s %T@ %p\\0'; done; printf 'END'"
    )
    r = subprocess.run([*SSH, dest, "sh", "-c", shlex.quote(script)], capture_output=True)
    if r.returncode or not r.stdout.endswith(b"END"):
        why = r.stderr.decode(errors="replace").strip().splitlines()
        raise CollectError(why[-1] if why else f"listing stopped early (rc {r.returncode})")
    return parse_listing(r.stdout[:-3])


def former_paths(rel: str) -> list[str]:
    """Where an archived Codex rollout was before: shared folders carry sessions/, not the archive."""
    m = ROLLOUT.fullmatch(rel)
    if not m:
        return []
    at = f".codex/sessions/{m[2]}/{m[3]}/{m[4]}/{m[1]}"
    return [at, at + ".zst"]


def claims(logs: Path, but: str) -> set[str]:
    """Paths that a host other than `but` already has."""
    if not logs.is_dir():
        return set()
    others = (d for d in logs.iterdir() if d.is_dir() and d.name != but)
    return {rel for d in others if not d.name.startswith(".") for rel in scan(d)}


def plan(
    host: str,
    theirs: dict[str, Stat],
    ours: dict[str, Stat],
    taken: set[str],
    maker: Callable[[str], str | None] | None = None,
    now: float | None = None,
    here: Collection[str] = (),
) -> tuple[list[str], int, int]:
    """(paths to copy, how many belong to another host, how many have no known maker yet).

    `here` is what this host's own home holds. Once Syncthing is gone nothing says who made a file,
    but one that sits in both homes and in no host's folder is this host's, left behind over there.
    """
    todo, foreign, unknown = [], 0, 0
    now = time.time() if now is None else now
    for rel, st in theirs.items():
        if rel in ours:
            if ours[rel] != st:
                todo.append(rel)
            continue
        if rel in taken:
            foreign += 1
            continue
        if maker is not None:
            who = maker(rel)
            if who is None and rel in here:
                foreign += 1
                continue
            if who is None and now - st[1] < SETTLED:
                unknown += 1
                continue
            if who not in (None, host):
                foreign += 1
                continue
        todo.append(rel)
    return sorted(todo), foreign, unknown


def fetch(dest: str, into: Path, rels: list[str]) -> None:
    into.mkdir(parents=True, exist_ok=True, mode=0o700)
    cmd = ["rsync", "-t", "--from0", "--files-from=-", "--ignore-missing-args", "--no-implied-dirs"]
    cmd += ["-e", shlex.join(SSH), f"{dest}:", f"{into}/"]
    r = subprocess.run(cmd, input=b"\0".join(map(os.fsencode, rels)), capture_output=True)
    if r.returncode == 4 and len(rels) > 1 and b"rejecting unrequested" in r.stderr:
        # rsync 3.5.2 sometimes refuses a whole valid list, naming a parent folder of one entry.
        # Cause unknown; it depends on which names are listed together, and smaller lists pass.
        half = len(rels) // 2
        fetch(dest, into, rels[:half])
        fetch(dest, into, rels[half:])
        return
    # 24: a file vanished between the listing and the copy, which a live host does all day.
    if r.returncode not in (0, 24):
        why = r.stderr.decode(errors="replace").strip().splitlines()
        raise CollectError(f"rsync rc {r.returncode}: {why[-1] if why else ''}")


def seed(
    home: Path, logs: Path, here: str, maker: Callable[[str], str | None]
) -> Iterator[tuple[str, str]]:
    """File this home's copies of other hosts' logs under their makers: yields (host, path).

    Hard links, so it costs no space. Syncthing and rsync both replace a file by renaming a new one
    over it, so neither side ever changes the other's bytes.
    """
    for rel in scan(home):
        who = maker(rel)
        if who is None or who == here:
            continue
        dst = logs / who / rel
        if dst.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.link(home / rel, dst)
        yield who, rel


def check(home: Path, logs: Path, here: str, maker: Callable[[str], str | None]) -> dict[str, dict]:
    """Per host: this home's copies of its logs against its folder. `behind` differs in size or
    time, which for a session still being written only says which copy ran last."""
    out: dict[str, dict] = {}
    held: dict[str, dict[str, Stat]] = {}
    for rel, st in scan(home).items():
        who = maker(rel)
        if who is None or who == here:
            continue
        r = out.setdefault(who, {"same": 0, "behind": 0, "missing": []})
        if who not in held:
            held[who] = scan(logs / who)
        have = held[who].get(rel)
        if have is None:
            r["missing"].append(rel)
        elif have == st:
            r["same"] += 1
        else:
            r["behind"] += 1
    return out


def adopt(con: sqlite3.Connection, home: Path, logs: Path) -> int:
    """Rewrite index paths from this home's copy to the collected one. Returns files moved."""
    moved = {
        str(home / rel): str(d / rel)
        for d in sorted(p for p in logs.iterdir() if p.is_dir() and not p.name.startswith("."))
        for rel in scan(d)
    }
    n = 0
    for (old,) in con.execute("SELECT path FROM files").fetchall():
        if new := moved.get(old):
            con.execute("UPDATE OR REPLACE files SET path=? WHERE path=?", (new, old))
            n += 1
    for sid, old in con.execute("SELECT sid, file FROM sessions").fetchall():
        if new := moved.get(old):
            con.execute("UPDATE sessions SET file=? WHERE sid=?", (new, sid))
    con.commit()
    return n
