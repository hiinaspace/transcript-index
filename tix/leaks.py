"""Leak sensor: a ledger of the secrets ingest masks, and one alert for each new one.

mask.py keeps a secret out of the index, but the raw log and the model provider already have it, so
someone has to hear about it. While ingest masks a session it hands each match to a Ledger, which
stores a keyed hash (never the text), where it was seen, and whether it has been dealt with.

Grouping   One secret is one row, whatever sessions, hosts or rules it turns up under, and it alerts
           once. A private key is hashed by its body, so line breaks, JSON escapes, base64 around the
           PEM and a cut-off end don't make it a new secret.
First run  The ledger remembers when it was created. A match in a message older than that is
           recorded without an alert, so a new ledger over an old index stays quiet.
Noise      Rules that match by shape or context (QUIET, plus $TIX_LEAK_QUIET) are recorded and
           never alert. `tix leaks ignore ID` allowlists one value; `tix leaks done ID` marks one
           rotated. Neither changes what is masked.
Hooks      Claude Code writes a hook_error_during_execution attachment when it throws away a
           PostToolUse hook's replacement and keeps the original output. If that hook redacts
           secrets, one may have got through unseen, so each session, hook and day with such a
           record is a row too.
Alerts     $TIX_LEAK_ALERT is a command. {text} and {key} (a stable id for retries) in its arguments
           are replaced; without {text} the text goes to stdin. A failed command is tried again on
           the next ingest. With no command nothing is sent: alerts are listed as `held`.

The ledger is leaks.db beside the index ($TIX_LEAKS, or `off`). Its key is ~/.config/tix/leak-key
($TIX_LEAK_KEY), made on first use and kept apart so that a copied ledger can't be used to test guesses.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import hmac
import os
import re
import shlex
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from . import mask
from .model import Session

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS leaks(
  id TEXT PRIMARY KEY,                  -- keyed hash of the secret (or of session, hook and day)
  rule TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',  -- open | done (rotated) | ignored (not a secret)
  alert TEXT NOT NULL DEFAULT 'none',   -- none | held (no command set) | due | sent
  sid TEXT NOT NULL, host TEXT, seq INTEGER, ts TEXT,  -- the message alerted on, else the first seen
  recorded TEXT NOT NULL, sent TEXT, closed TEXT
);
CREATE TABLE IF NOT EXISTS sightings(
  id TEXT NOT NULL, sid TEXT NOT NULL, host TEXT, seq INTEGER, ts TEXT,
  PRIMARY KEY(id, sid)
);
"""
HOOK_RULE = "redaction-ignored"
QUIET = frozenset(
    ["generic-api-key", "curl-auth-header", "curl-auth-user", "jwt", "jwt-base64"]
    + ["kubernetes-secret-yaml", "sourcegraph-access-token"]
)
ALERT_MAX = 480  # characters; chat bridges cap a message, and a phone shows little more
SEND_TIMEOUT = 60
B64_PEM = "LS0tLS1CRUdJTi"  # base64 of "-----BEGIN"
# Two keys of one type start alike: an OpenSSH ed25519 key differs only after 83 characters.
KEY_CHARS = 200


class LeakError(RuntimeError):
    """The ledger can't be trusted, so ingest must not carry on as if leaks were being watched."""


def now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds")[:-6] + "Z"


def canonical(secret: str) -> str:
    """The part of a secret that stays the same however it was printed."""
    s = secret.strip()
    if s.startswith(B64_PEM):
        whole = re.sub(r"[^A-Za-z0-9+/]", "", s)
        try:
            s = base64.b64decode(whole[: len(whole) // 4 * 4]).decode("ascii", "replace")
        except binascii.Error:
            return s
    m = re.search(r"-----BEGIN[ A-Z0-9]*PRIVATE KEY(?: BLOCK)?-----(.*?)(?:-----END|\Z)", s, re.S)
    if not m:
        return s
    body = re.sub(r"\\[nr]", "\n", m[1])
    body = re.sub(r"(?m)^[A-Za-z-]+: .*$", "", body)
    return re.sub(r"[^A-Za-z0-9+/]", "", body)[:KEY_CHARS]


def _hash(key: bytes, *parts: str) -> str:
    return hmac.new(key, "\0".join(parts).encode(errors="replace"), hashlib.sha256).hexdigest()[:16]


def secret_id(key: bytes, secret: str) -> str:
    return _hash(key, "secret", canonical(secret))


def key_path() -> Path:
    return Path(os.environ.get("TIX_LEAK_KEY") or Path.home() / ".config/tix/leak-key")


def _read_key(create: bool) -> bytes:
    p = key_path()
    if create and not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(os.urandom(32).hex() + "\n")
    try:
        key = bytes.fromhex(p.read_text().strip())
    except (OSError, ValueError) as e:
        raise LeakError(f"cannot read the leak ledger's key ({type(e).__name__})") from None
    if len(key) < 32:
        raise LeakError("the leak ledger's key is too short")
    return key


def quiet_rules() -> frozenset[str]:
    more = os.environ.get("TIX_LEAK_QUIET", "").replace(",", " ").split()
    return QUIET.union(more)


class Ledger:
    def __init__(self, path: Path | str, key: bytes | None = None, since: str | None = None):
        new = str(path) == ":memory:" or not Path(path).exists()
        self.key = key or _read_key(create=new)
        if new and str(path) != ":memory:":
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
        self.con = sqlite3.connect(path)
        self.con.row_factory = sqlite3.Row
        with self.con:
            self.con.executescript(SCHEMA)
            put = "INSERT OR IGNORE INTO meta VALUES (?, ?)"
            self.con.execute(put, ("since", since or now()))
            self.con.execute(put, ("key", _hash(self.key, "check")))
        meta = dict(self.con.execute("SELECT key, value FROM meta").fetchall())
        if meta["key"] != _hash(self.key, "check"):
            raise LeakError("the leak ledger was written with another key; restore that key")
        self.since = meta["since"]
        self.quiet = quiet_rules()
        self.command = os.environ.get("TIX_LEAK_ALERT", "").strip()

    def record(
        self, id: str, rule: str, sid: str, host: str | None, seq: int | None, ts: str | None
    ) -> None:
        """Note one sighting. Repeating it changes nothing, so a log can be read again."""
        at = (sid, host, seq, ts)
        self.con.execute(
            "INSERT OR IGNORE INTO leaks(id, rule, sid, host, seq, ts, recorded)"
            " VALUES (?,?,?,?,?,?,?)",
            (id, rule, *at, now()),
        )
        self.con.execute("INSERT OR IGNORE INTO sightings VALUES (?,?,?,?,?)", (id, *at))
        if rule not in self.quiet and (ts is None or ts >= self.since):
            self.con.execute(
                "UPDATE leaks SET alert=?, rule=?, sid=?, host=?, seq=?, ts=?"
                " WHERE id=? AND status='open' AND alert='none'",
                ("due" if self.command else "held", rule, *at, id),
            )

    def sink(self, s: Session) -> Callable[[int, str, str], None]:
        """For mask.texts over s's messages and then its title. The secret is hashed on arrival."""
        tss = [m.ts for m in s.msgs]
        last = max((t for t in tss if t), default=None)

        def hit(i: int, rule: str, secret: str) -> None:
            inside = i < len(tss)
            ts = (tss[i] if inside else None) or last
            self.record(secret_id(self.key, secret), rule, s.sid, s.host, i if inside else None, ts)

        return hit

    def hooks(self, s: Session) -> None:
        for ts, hook in s.ignored_hooks:
            id = _hash(self.key, "hook", s.sid, hook, (ts or "")[:10])
            self.record(id, HOOK_RULE, s.sid, s.host, None, ts)

    def commit(self) -> None:
        self.con.commit()

    def rows(self, everything: bool = False) -> list[sqlite3.Row]:
        where = "" if everything else "WHERE status = 'open' AND alert != 'none'"
        return self.con.execute(
            "SELECT *, (SELECT count(*) FROM sightings x WHERE x.id = leaks.id) sessions"
            f" FROM leaks {where} ORDER BY ts, id"
        ).fetchall()

    def close_out(self, prefix: str, status: str) -> str:
        """Set the status of the one leak whose id starts with prefix; returns its id."""
        found = [r[0] for r in self.con.execute("SELECT id FROM leaks") if r[0].startswith(prefix)]
        if len(found) != 1 or len(prefix) < 6:
            raise LeakError(f"{prefix}: {len(found)} leaks match (give at least 6 characters)")
        with self.con:
            closed = None if status == "open" else now()
            self.con.execute(
                "UPDATE leaks SET status=?, closed=? WHERE id=?", (status, closed, found[0])
            )
        return found[0]

    def deliver(self, log: Callable[[str], None] = lambda m: print(m, file=sys.stderr)) -> int:
        """Send everything due as one message. What isn't accepted stays due for the next run."""
        due = self.con.execute(
            "SELECT * FROM leaks WHERE status='open' AND alert='due' ORDER BY ts, id"
        ).fetchall()
        if not due or not self.command:
            return 0
        text = alert_text(due)
        values = {"{text}": text, "{key}": "tix-leaks-" + _hash(self.key, *(r["id"] for r in due))}
        args = shlex.split(self.command)
        on_stdin = not any("{text}" in a for a in args)
        args = [re.sub(r"\{text\}|\{key\}", lambda m: values[m[0]], a) for a in args]
        try:
            r = subprocess.run(
                args,
                input=text if on_stdin else "",
                text=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=SEND_TIMEOUT,
            )
            problem = f"exit {r.returncode}" if r.returncode else ""
        except (OSError, subprocess.TimeoutExpired) as e:
            problem = type(e).__name__
        if problem:
            log(f"leaks: alert not sent ({problem}); {len(due)} waiting for the next run")
            return 0
        with self.con:
            self.con.executemany(
                "UPDATE leaks SET alert='sent', sent=? WHERE id=?", [(now(), r["id"]) for r in due]
            )
        log(f"leaks: alert sent for {len(due)}")
        return len(due)


def line(r: sqlite3.Row) -> str:
    where = r["sid"] + (f" {r['seq']}" if r["seq"] is not None else "")
    return f"{r['rule']} {r['id'][:12]} · {r['host'] or '?'} · {(r['ts'] or '?')[:16]}Z · {where}"


def alert_text(rows: list[sqlite3.Row]) -> str:
    """The message for these rows: as many lines as fit, then a count of the rest."""
    head = f"{len(rows)} new in agent transcripts:"
    foot = f"Rotate, then on {os.uname().nodename}: tix leaks done ID"
    lines: list[str] = []
    for i, r in enumerate(rows):
        more = len(rows) - i - 1
        rest = [f"+{more} more: tix leaks"] if more else []
        if lines and len("\n".join([head, *lines, line(r), *rest, foot])) > ALERT_MAX:
            lines.append(f"+{more + 1} more: tix leaks")
            break
        lines.append(line(r))
    return "\n".join([head, *lines, foot])[:ALERT_MAX]


def path_for(con: sqlite3.Connection) -> Path | None:
    """The ledger that goes with this index, or None when the sensor is off."""
    env = os.environ.get("TIX_LEAKS", "")
    if env.lower() == "off" or not mask.enabled():
        return None
    index = con.execute("PRAGMA database_list").fetchone()[2]
    return Path(env) if env else Path(index).with_name("leaks.db") if index else None


def open_for(con: sqlite3.Connection) -> Ledger | None:
    p = path_for(con)
    return Ledger(p) if p else None


# ---------------------------------------------------------------- dry run


def _scan_file(job: tuple[str, str, str, bytes]) -> list[tuple]:
    """Sightings in one log's messages since a time. Only hashes leave this function."""
    from . import sources

    parser, path, since, key = job
    s = getattr(sources, parser)(path)
    if s is None:
        return []
    kept = [(i, m) for i, m in enumerate(s.msgs) if (m.ts or "") >= since]
    out: list[tuple] = []

    def hit(i: int, rule: str, secret: str) -> None:
        seq, m = kept[i]
        out.append((secret_id(key, secret), rule, s.sid, s.host, seq, m.ts))

    mask.texts([m.text for _, m in kept], sink=hit)
    for ts, hook in s.ignored_hooks:
        if (ts or "") >= since:
            id = _hash(key, "hook", s.sid, hook, (ts or "")[:10])
            out.append((id, HOOK_RULE, s.sid, s.host, None, ts))
    return out


def scan(days: float, workers: int = 4) -> tuple[Ledger, int]:
    """What the sensor would have recorded over recent live logs, in a ledger kept in memory."""
    from concurrent.futures import ProcessPoolExecutor

    from . import sources as S

    start = dt.datetime.now(dt.UTC) - dt.timedelta(days=days)
    since = start.isoformat(timespec="milliseconds")[:-6] + "Z"
    led = Ledger(":memory:", key=os.urandom(32), since=since)
    jobs = [
        (parser, p, since, led.key)
        for parser, files in (
            ("parse_claude_code", S.claude_code_files()),
            ("parse_codex", S.codex_files()),
            ("parse_antigravity", S.antigravity_files()),
        )
        for p in files
        if os.path.exists(p) and os.stat(p).st_mtime >= start.timestamp()
    ]
    with ProcessPoolExecutor(workers) as ex:
        for found in ex.map(_scan_file, jobs, chunksize=4):
            for f in found:
                led.record(*f)
    return led, len(jobs)
