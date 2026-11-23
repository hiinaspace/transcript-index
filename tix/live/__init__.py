"""tix live: a live "what are my agents doing right now" view fed by Claude Code hooks.

hook.py     standalone forwarder (stdlib only, imports nothing from tix, exits 0 always)
state.py    reducer + per-(session, agent) state machine
daemon.py   HTTP ingest, SSE stream, page
replay.py   feed a JSONL into a running daemon
page.html   the dashboard (no build step, no CDN)
"""
