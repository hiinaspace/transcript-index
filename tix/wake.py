"""Classify what started a Claude Code turn (ported from quota-per-task/wakes.py)."""

from __future__ import annotations


def turn_kind(text: str, compact: bool = False) -> str | None:
    """Kind of a (non-tool-result) user entry, or None if it is empty."""
    if compact:
        return "compaction"
    if not text.strip():
        return None
    if "side-sessions-event" in text or "finished a turn" in text:
        return "side-session note"
    if "<agent-message" in text or "SubagentHandback" in text:
        return "agent/subagent message"
    if "task-notification" in text:
        return "task notification"
    if "ci-monitor-event" in text:
        return "ci event"
    if "scheduled" in text.lower() and "trigger" in text.lower():
        return "scheduled"
    if (
        text.lstrip().startswith("<system-reminder>")
        and "Linked sessions now" in text
        and len(text) < 3000
    ):
        return "reminder-only"
    return "S message"
