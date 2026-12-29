"""Mask key material before it reaches the store.

Every text goes through gitleaks (tix/gitleaks.toml); a match becomes `<redacted:RULE:last4>`, or
`<redacted:RULE>` when the secret is short enough that four characters would give much away. It
fails closed: without a working gitleaks nothing is written. TIX_MASK=off turns masking off.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
from collections import Counter
from collections.abc import Callable
from pathlib import Path

CONFIG = Path(__file__).with_name("gitleaks.toml")
LEAK_EXIT = 7
# Longer than the run of blanks any rule allows between a keyword and its value, so that one item's
# last word cannot turn the start of the next into a match.
SEP = "\n" * 12
# Fields that hold identifiers and never free text; masking one would break the link it carries.
PLAIN_KEYS = frozenset(
    ["sid", "parent_sid", "id", "root", "parent", "ts", "service", "role", "kind"]
)
BATCH_CHARS = 4_000_000
WITHHELD = "<redacted:unlocatable-secret: whole message withheld>"
# gitleaks wants the END line, but stored tool output is truncated and often loses it. Matches a
# header followed by real key body, with newlines either literal or JSON-escaped.
PEM = re.compile(
    r"-----BEGIN[ A-Z0-9]{0,40}PRIVATE KEY(?: BLOCK)?-----"
    r"(?:\\[nr]|\s|[A-Za-z0-9+/=]|[A-Za-z-]+: [^\n\\]*(?:\\n|\n)){40,}"
    r"(?:-----END[ A-Z0-9]{0,40}PRIVATE KEY(?: BLOCK)?-----)?"
)
PEM_MARK = "<redacted:private-key>"
Sink = Callable[[int, str, str], None]


class MaskError(RuntimeError):
    """The scan could not run, so the text must not be stored."""


def enabled() -> bool:
    return os.environ.get("TIX_MASK", "").lower() != "off"


def scan(text: str) -> list[tuple[str, str]]:
    """(rule, secret) for each gitleaks finding in text."""
    exe = os.environ.get("TIX_GITLEAKS") or shutil.which("gitleaks")
    if not exe:
        raise MaskError("gitleaks not found (install it, or set TIX_MASK=off to store raw text)")
    cmd = [exe, "stdin", "--config", str(CONFIG), "--no-banner", "--log-level", "error"]
    cmd += ["--ignore-gitleaks-allow", "--exit-code", str(LEAK_EXIT)]
    cmd += ["--report-format", "json", "--report-path", "-"]
    try:
        r = subprocess.run(
            cmd,
            input=text.encode(errors="replace"),
            capture_output=True,
            timeout=300,
            cwd=CONFIG.parent,
        )
        if r.returncode not in (0, LEAK_EXIT):
            raise MaskError(f"gitleaks exited {r.returncode}")
        found = [(f["RuleID"], f["Secret"]) for f in json.loads(r.stdout or b"[]")]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as e:
        raise MaskError(f"gitleaks scan failed ({type(e).__name__})") from None
    if bool(found) != (r.returncode == LEAK_EXIT):
        raise MaskError("gitleaks report does not match its exit code")
    return found


def _mark(rule: str, secret: str) -> str:
    return f"<redacted:{rule}:{secret[-4:]}>" if len(secret) >= 16 else f"<redacted:{rule}>"


def texts(
    items: list[str],
    counts: Counter | None = None,
    scanner: Callable = scan,
    *,
    sink: Sink | None = None,
) -> list[str]:
    """items with every secret masked, same length and order.

    sink is called with (item index, rule, secret) for each match; see tix/leaks.py.
    """
    counts = counts if counts is not None else Counter()
    out = []
    note = sink or (lambda i, rule, secret: None)
    for i, t in enumerate(items):

        def pem(m: re.Match, i: int = i) -> str:
            counts["private-key"] += 1
            note(i, "private-key", m[0])
            return PEM_MARK

        out.append(PEM.sub(pem, t))
    return _gitleaks(out, counts, scanner, note)


def _gitleaks(
    items: list[str], counts: Counter, scanner: Callable, note: Sink, base: int = 0
) -> list[str]:
    """base: the index of items[0] in the list texts() was given."""
    if not any(items):
        return items
    if len(items) > 1 and sum(map(len, items)) > BATCH_CHARS:
        return _halves(items, counts, scanner, note, base)
    found: dict[str, str] = {
        s: r for r, s in scanner(SEP.join(items)) if s and not s.startswith("<redacted:")
    }
    if not found:
        return items
    if any(not any(s in t for t in items) for s in found):
        # A match that spans two messages, or that we cannot find again: look at each alone.
        if len(items) > 1:
            return _halves(items, counts, scanner, note, base)
        counts["withheld"] += 1
        for s, rule in found.items():
            note(base, rule, s)
        return [WITHHELD]
    pat = re.compile("|".join(map(re.escape, sorted(found, key=len, reverse=True))))

    def sub(m: re.Match, i: int) -> str:
        counts[found[m[0]]] += 1
        note(i, found[m[0]], m[0])
        return _mark(found[m[0]], m[0])

    return [pat.sub(lambda m, i=i: sub(m, i), t) for i, t in enumerate(items, base)]


def tree(node, clean: Callable[[list[str]], list[str]] | None = None):
    """A JSON-like value with every string masked: the second check on text leaving a server."""
    found: dict[str, str] = {}

    def walk(x, swap: bool):
        if isinstance(x, str):
            return found[x] if swap else found.setdefault(x, x)
        if isinstance(x, dict):
            return {
                k: v if k in PLAIN_KEYS and isinstance(v, str) else walk(v, swap)
                for k, v in x.items()
            }
        if isinstance(x, (list, tuple)):
            return [walk(v, swap) for v in x]
        return x

    walk(node, False)
    keys = list(found)
    found.update(zip(keys, (clean or texts)(keys), strict=True))
    return walk(node, True)


def _halves(
    items: list[str], counts: Counter, scanner: Callable, note: Sink, base: int
) -> list[str]:
    k = len(items) // 2
    first = _gitleaks(items[:k], counts, scanner, note, base)
    return first + _gitleaks(items[k:], counts, scanner, note, base + k)


def store(con: sqlite3.Connection, dry_run: bool = False) -> tuple[Counter, int]:
    """Mask every message and title already in the store. Returns (matches by rule, rows changed)."""
    from .db import touch

    counts: Counter = Counter()
    changed = last = 0
    while True:
        rows, size = [], 0
        for r in con.execute(
            "SELECT id, text, sid FROM messages WHERE id > ? ORDER BY id", (last,)
        ):
            rows.append((r[0], r[1] or "", r[2]))
            size += len(rows[-1][1])
            if size > BATCH_CHARS:
                break
        if not rows:
            break
        last = rows[-1][0]
        for (i, old, sid), new in zip(rows, texts([r[1] for r in rows], counts), strict=True):
            if old == new:
                continue
            changed += 1
            if not dry_run:
                con.execute("INSERT INTO fts(fts, rowid, text) VALUES ('delete', ?, ?)", (i, old))
                con.execute("UPDATE messages SET text=? WHERE id=?", (new, i))
                con.execute("INSERT INTO fts(rowid, text) VALUES (?, ?)", (i, new))
                touch(con, sid)
        con.commit()
    titles = con.execute("SELECT sid, title FROM sessions WHERE title IS NOT NULL").fetchall()
    for r, new in zip(titles, texts([t[1] for t in titles], counts), strict=True):
        if r[1] != new:
            changed += 1
            if not dry_run:
                con.execute("UPDATE sessions SET title=? WHERE sid=?", (new, r[0]))
    con.commit()
    if changed and not dry_run:
        # Deleted text survives in old FTS segments and free pages until these run.
        con.execute("INSERT INTO fts(fts) VALUES ('optimize')")
        con.commit()
        con.execute("VACUUM")
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return counts, changed
