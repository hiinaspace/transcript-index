"""What the iso sketches add on top of the session snapshot: rooms and the box catalogue."""

from __future__ import annotations

LOBBY = {"slug": "lobby", "title": "lobby", "order": 1e12, "projects": []}


def room_of(label: str, rooms: list[dict]) -> str:
    """Slug of the room whose project list names this session's project label (the cwd basename,
    case-insensitive), else "lobby"."""
    lab = (label or "").strip().lower()
    for r in rooms:
        if lab and lab in (p.lower() for p in r.get("projects", ())):
            return r["slug"]
    return "lobby"


def public_rooms(rooms: list[dict]) -> list[dict]:
    """Rooms for the page, always ending with the lobby."""
    out = [{"slug": r["slug"], "title": r["title"], "projects": list(r["projects"])} for r in rooms]
    out.append({"slug": "lobby", "title": "lobby", "projects": []})
    return out
