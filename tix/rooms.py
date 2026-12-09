"""Rooms: the notes vault's grouping of projects, read from `<vault>/desk/rooms/<slug>.md`.

Only a tiny subset of YAML is understood, on purpose (no yaml dependency): a `---` fenced
block of top-level `key: value` lines; `title:` and `order:` scalars and a flow list
`projects: [a, b, c]`. Indented lines, block lists and every other key are ignored.
"""

from __future__ import annotations

import math
import os
from pathlib import Path

DEFAULT_VAULT = "~/org"


def vault_path(arg: str | None = None) -> Path:
    """The vault directory: --vault, else $TIX_VAULT, else ~/org."""
    return Path(arg or os.environ.get("TIX_VAULT") or DEFAULT_VAULT).expanduser()


def _unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        return s[1:-1]
    return s


def parse_front(text: str) -> dict:
    """Top-level scalar and flow-list values of the leading `---` block."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out: dict = {}
    for ln in lines[1:]:
        if ln.strip() == "---":
            break
        if not ln.strip() or ln[0] in " \t#-" or ":" not in ln:
            continue
        k, _, v = ln.partition(":")
        k, v = k.strip(), v.strip()
        if v.startswith("["):
            if not v.endswith("]"):
                continue  # a list spread over several lines: not supported, ignored
            out[k] = [_unquote(x) for x in v[1:-1].split(",") if x.strip()]
        elif v:
            out[k] = _unquote(v)
    return out


def load_rooms(vault: Path | None) -> list[dict]:
    """[{slug, title, order, projects}] sorted by (order, slug); [] when there is no vault."""
    if vault is None:
        return []
    d = Path(vault) / "desk" / "rooms"
    try:
        files = sorted(d.glob("*.md"))
    except OSError:
        return []
    rooms = []
    for f in files:
        try:
            fm = parse_front(f.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        projects = fm.get("projects")
        if not isinstance(projects, list) or not projects:
            continue
        try:
            order = float(fm.get("order", 1e9))
        except TypeError, ValueError:
            order = 1e9
        if not math.isfinite(order):  # NaN/Infinity would serialize as non-JSON
            order = 1e9
        title = fm.get("title") if isinstance(fm.get("title"), str) else f.stem
        rooms.append(
            {"slug": f.stem, "title": title or f.stem, "order": order, "projects": projects}
        )
    rooms.sort(key=lambda r: (r["order"], r["slug"]))
    return rooms


def stamp(vault: Path | None) -> tuple:
    """Changes when a room file is added, removed or edited (for the response cache)."""
    if vault is None:
        return ()
    d = Path(vault) / "desk" / "rooms"
    out = []
    try:
        for f in sorted(d.glob("*.md")):
            st = f.stat()
            out.append((f.name, st.st_mtime_ns, st.st_size))
    except OSError:
        pass
    return tuple(out)
