"""`tix live ...` subcommands. Kept out of tix/cli.py so that file takes one small block."""

from __future__ import annotations

import argparse
import json
import math
import shlex
import sys
from pathlib import Path

HOOK = Path(__file__).with_name("hook.py")
EVENTS = [
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "PostToolBatch",
    "PermissionRequest",
    "PermissionDenied",
    "Notification",
    "SubagentStart",
    "SubagentStop",
    "Stop",
    "StopFailure",
    "SessionEnd",
]


def settings_fragment(hook_path: str = str(HOOK)) -> dict:
    # the interpreter that generated the fragment (not a bare python3 on the session's PATH);
    # hook.py itself imports nothing from tix, so any Python 3 can start it
    cmd = {"type": "command", "command": shlex.join([sys.executable, str(hook_path)]), "timeout": 2}
    return {"hooks": {ev: [{"hooks": [dict(cmd)]}] for ev in EVENTS}}


def _daemon(a):
    from . import daemon, sitefile
    from .state import Config

    cfg = Config(
        long_tool=a.long_tool,
        very_long_tool=a.very_long_tool,
        idle_after=a.idle_after,
        expire_after=a.expire_after,
        ctx_limit=a.context_limit,
    )
    site = None
    if a.site:
        try:
            site = sitefile.load(a.site)
        except sitefile.SiteError as e:
            sys.exit(f"tix live daemon: {e}")
    if a.prometheus and not site:
        sys.exit("tix live daemon: --prometheus needs --site (the site file holds the queries)")
    from ..rooms import vault_path

    daemon.serve(
        a.host,
        a.port,
        cfg,
        a.record,
        tuple(a.allow_host),
        a.hook_grace * 60,
        site=site,
        vault=vault_path(a.vault),
        prometheus=a.prometheus,
        prom_interval=a.prom_interval,
    )


def _pos_float(v: str) -> float:
    try:
        x = float(v)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {v!r}") from None
    if not math.isfinite(x) or x <= 0:
        raise argparse.ArgumentTypeError("must be finite and greater than 0")
    return x


def _tail(a):
    from . import tail

    sys.exit(tail.run(a.url, a.root, a.since, a.site, a.machine, a.include_foreign))


def _hook(a):
    from . import hook

    hook.main()


def _replay(a):
    from . import replay

    sys.exit(replay.run(a.file, f"http://{a.host}:{a.port}/hook", a.speed, a.loop))


def _sim(a):
    from . import sim

    sys.exit(sim.run(f"http://{a.host}:{a.port}", a.site, a.scenario, a.speed, a.loop, a.seed))


def _settings(a):
    json.dump(settings_fragment(), sys.stdout, indent=2)
    print()


def add(s) -> None:
    sub = s.add_subparsers(dest="live_cmd", required=True)
    d = sub.add_parser("daemon", help="HTTP ingest + SSE + the page (stdlib only)")
    d.add_argument("--host", default="127.0.0.1")
    d.add_argument("--port", type=int, default=8766)
    d.add_argument(
        "--allow-host",
        action="append",
        default=[],
        metavar="NAME",
        help="also accept this Host header name (repeatable); a non-loopback --host "
        "is accepted by its own literal. No authentication either way.",
    )
    d.add_argument("--long-tool", type=_pos_float, default=60.0, help="seconds before long_tool")
    d.add_argument("--very-long-tool", type=_pos_float, default=600.0)
    d.add_argument(
        "--idle-after", type=_pos_float, default=90.0, help="Stop-wait shown as idle after"
    )
    d.add_argument("--expire-after", type=_pos_float, default=1800.0, help="drop silent sessions")
    d.add_argument(
        "--context-limit",
        type=lambda v: int(_pos_float(v)),
        default=None,
        metavar="TOKENS",
        help="context window size to show every agent against (default: by model id, "
        "200k, or 1M for 1M variants or counts past 200k)",
    )
    d.add_argument(
        "--hook-grace",
        type=_pos_float,
        default=5.0,
        metavar="MINUTES",
        help="tail events for a session are ignored this long after its last hook event",
    )
    d.add_argument("--record", metavar="FILE", help="append reduced events as JSONL")
    d.add_argument(
        "--site",
        metavar="FILE",
        help="site description JSON (boxes the iso sketches draw; see examples/site.example.json)",
    )
    d.add_argument(
        "--vault",
        metavar="DIR",
        help="notes vault whose desk/rooms/*.md define the rooms (default $TIX_VAULT, then ~/org)",
    )
    d.add_argument(
        "--prometheus", metavar="URL", help="poll this Prometheus for box load (needs --site)"
    )
    d.add_argument("--prom-interval", type=_pos_float, default=10.0, metavar="SECONDS")
    d.set_defaults(f=_daemon)
    h = sub.add_parser(
        "hook",
        help="forwarder: hook JSON on stdin, always exits 0 (slow start; "
        "prefer `python3 tix/live/hook.py`)",
    )
    h.set_defaults(f=_hook)
    r = sub.add_parser("replay", help="feed a JSONL into a running daemon")
    r.add_argument("file")
    r.add_argument("--speed", type=_pos_float, default=1.0)
    r.add_argument("--host", default="127.0.0.1")
    r.add_argument("--port", type=int, default=8766)
    r.add_argument("--loop", action="store_true")
    r.set_defaults(f=_replay)
    t = sub.add_parser(
        "tail",
        help="no hooks needed: follow transcript files of running sessions "
        "and feed the daemon (states are inferred)",
    )
    t.add_argument(
        "--url", default=None, help="daemon /hook URL (default: TIX_LIVE_URL or loopback)"
    )
    t.add_argument(
        "--root",
        action="append",
        default=[],
        metavar="DIR",
        help="transcript root (repeatable; default ~/.claude/projects and ~/.codex/sessions)",
    )
    t.add_argument(
        "--since",
        type=_pos_float,
        default=30.0,
        metavar="MINUTES",
        help="follow files modified within this many minutes (default 30)",
    )
    t.add_argument(
        "--site",
        default=None,
        metavar="FILE",
        help="site description: derive the box a Bash "
        "command sends work to (only the box id is sent; default $TIX_LIVE_SITE)",
    )
    t.add_argument(
        "--machine",
        default=None,
        metavar="NAME",
        help="name this machine is reported as (default $TIX_LIVE_HOST, then the hostname)",
    )
    t.add_argument(
        "--include-foreign",
        action="store_true",
        help="also follow transcripts whose recorded "
        "cwd does not exist here (synced copies of another machine's sessions are skipped)",
    )
    t.set_defaults(f=_tail)
    m = sub.add_parser("sim", help="feed a daemon a scripted, seeded scenario (events and metrics)")
    m.add_argument(
        "--site", default=None, metavar="FILE", help="site file (default: the built-in example)"
    )
    m.add_argument("--scenario", default="default")
    m.add_argument("--speed", type=_pos_float, default=1.0)
    m.add_argument("--loop", action="store_true")
    m.add_argument("--seed", type=int, default=7)
    m.add_argument("--host", default="127.0.0.1")
    m.add_argument("--port", type=int, default=8766)
    m.set_defaults(f=_sim)
    g = sub.add_parser("settings", help="print the hooks settings fragment for `claude --settings`")
    g.set_defaults(f=_settings)
