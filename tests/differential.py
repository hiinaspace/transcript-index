"""Differential check: parsers must keep producing identical messages and usage.

Not collected by pytest (real transcripts are private). Run:
    uv run python tests/differential.py [--old-ref main] FILE...
Files ending in .jsonl under ~/.codex are parsed as Codex rollouts, the rest as Claude Code.
It exports the old ref's `tix` package to a temp dir, dumps msgs/usage/paths/session fields from
both versions in separate processes, and reports the number of sessions compared.
"""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

DUMP = r"""
import json, sys
from tix import sources
out = {}
for f in sys.argv[1:]:
    s = (sources.parse_codex if "/.codex/" in f else sources.parse_claude_code)(f)
    if s is None:
        out[f] = None
        continue
    out[f] = {
        "sid": s.sid, "kind": s.kind, "parent": s.parent_sid, "title": s.title, "cwd": s.cwd,
        "msgs": [[m.ts, m.role, m.kind, m.text, m.model, m.effort, m.owner, m.usage_key] for m in s.msgs],
        "usage": {k: vars(u) for k, u in s.usage.items()},
        "paths": dict(s.paths),
    }
json.dump(out, sys.stdout, sort_keys=True)
"""


def dump(pkg_root: str, files: list[str]) -> dict:
    r = subprocess.run(
        [sys.executable, "-c", DUMP, *files],
        env={"PYTHONPATH": pkg_root, "PATH": "/usr/bin:/bin", "HOME": str(Path.home())},
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(r.stdout)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--old-ref", default="main")
    ap.add_argument("files", nargs="+")
    a = ap.parse_args()
    root = Path(__file__).resolve().parent.parent
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            f"git -C {root} archive {a.old_ref} tix | tar -x -C {tmp}", shell=True, check=True
        )
        old = dump(tmp, a.files)
    new = dump(str(root), a.files)
    bad = [f for f in a.files if old[f] != new[f]]
    n = sum(1 for f in a.files if new[f] is not None)
    nm = sum(len(v["msgs"]) for v in new.values() if v)
    nu = sum(len(v["usage"]) for v in new.values() if v)
    print(f"compared {n} sessions, {nm} messages, {nu} usage rows; {len(bad)} differ")
    for f in bad:
        print("DIFF", f)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
