"""What the iso scene adds on top of the session snapshot: rooms and the box catalogue."""

from __future__ import annotations

import os
from pathlib import Path

LOBBY = {"slug": "lobby", "title": "lobby", "order": 1e12, "projects": []}


def room_of(label: str, rooms: list[dict]) -> str:
    """Slug of the room whose project list names this session's project label (the cwd basename,
    case-insensitive), else "lobby"."""
    lab = (label or "").strip().lower()
    for r in rooms:
        if lab and lab in (p.lower() for p in r.get("projects", ())):
            return r["slug"]
    return "lobby"


CONTROL = "control"


def is_control(label: str, cwd: str, vault) -> bool:
    """The session is working on the vault itself: its project label is the vault directory's name,
    or its cwd is inside the vault. Nothing here names a particular vault."""
    if not vault:
        return False
    v = Path(os.path.abspath(str(vault)))
    if label and label.lower() == v.name.lower():
        return True
    if cwd and os.path.isabs(cwd):
        try:
            Path(os.path.normpath(cwd)).relative_to(v)
            return True
        except ValueError:
            return False
    return False


def room_for(label: str, cwd: str, rooms: list[dict], vault=None) -> str:
    """A room file that lists the project wins; otherwise a vault session is in the control room;
    otherwise the lobby."""
    r = room_of(label, rooms)
    if r != "lobby":
        return r
    return CONTROL if is_control(label, cwd, vault) else "lobby"


def public_rooms(rooms: list[dict], control: bool = False) -> list[dict]:
    """Rooms for the page, always ending with the lobby; with a vault, the control room before it."""
    out = [
        {
            "slug": r["slug"],
            "title": r["title"],
            "projects": list(r["projects"]),
            **({"control": True} if r.get("control") else {}),
        }
        for r in rooms
    ]
    if control and not any(r["slug"] == CONTROL for r in out):
        out.append({"slug": CONTROL, "title": "control room", "projects": [], "control": True})
    out.append({"slug": "lobby", "title": "lobby", "projects": []})
    return out
