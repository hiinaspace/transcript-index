"""`tix slow`: tests, builds and waits that take more wall-clock time than they should.

Replays agents' shell commands in time order and applies four rules, using only what was
known at each moment. One finding per (rule, project, subject) per day:

- slow     a test or build command took 5 minutes or more
- slower   a test or build took over twice the median of its last 4-12 runs, that median is
           at least 20 s, and it lost at least a minute
- waiting  one project's agents spent 90 agent-minutes or more blocked in waits within 24 h
- refused  20 or more job refusals within an hour in one launcher log (--refusals)

It names the command, not the cause. Not seen: background jobs, time inside CI, and all but
the first wait of a Codex command that is polled later.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from collections import defaultdict, deque
from collections.abc import Iterable, Iterator
from pathlib import Path
from statistics import median
from typing import NamedTuple

from .util import epoch

HISTORY_DAYS = 30
SHELL_TOOLS = ("Bash", "exec", "exec_command", "shell", "shell_command", "local_shell")

HEREDOC = re.compile(r"<<-?\s*\\?['\"]?(\w+)['\"]?.*?\n.*?\n\s*\1\b", re.S)
MESSAGE = re.compile(r"""(?:-m|-am|-qm|-qam|--title|--body)\s+("(?:[^"\\]|\\.)*"|'[^']*')""", re.S)
SEARCH = re.compile(
    r"""\b(?:grep|rg|echo|printf|pgrep|pmatch)\b(?:\s+-\S+)*\s+("[^"]*"|'[^']*'|\S+)"""
)
WAIT_LOOP = re.compile(r"\b(?:until|while)\b[^\n]*?\bdone\b|\bwaitfor\b[^\n]*")
AGENT = re.compile(r"\bcodex exec|\bclaude\s+(?:-p|--print)|\bagy\s+(?:-\S+\s+)*-p\b")
TEST = re.compile(
    r"cargo\s+(?:\+\S+\s+)?(?:nextest|test)|npm\s+(?:run\s+)?(?:test|verify)\b"
    r"|playwright\s+test|\bvitest\b|\bpytest\b(?![./]\w)|\bctest\b|-m unittest|\bgo test"
    r"|node\s+--import tsx --test|[\w-]+\.spec\.ts\b|\b(?:run-?tests?|run-headless|smoke)\S*\.sh"
    r"|\btest[-_][\w-]+\.(?:gd|sh|py)\b"
)
BUILD = re.compile(
    r"cargo\s+(?:\S+\s+)?(?:build|check|clippy)|\bninja\b|\bmeson\b|(?<![\w/.-])make(?![\w(.-])|\bscons\b"
    r"|\bcmake\b|nix\s+build|nixos-rebuild|(?:podman|docker) build|npm\s+run\s+build|\btsc\b"
    r"|\bbuild[\w-]*\.sh|npm (?:ci|install)|flutter build"
)
WAIT = re.compile(
    r"\bwaitfor\b|\buntil\b[^\n]{0,400}?\bdo\b|\bwhile\b[^\n]{0,300}?\bsleep\b"
    r"|\bfor \w+ in \$\(seq[^\n]{0,400}?\bsleep\b|\bsleep\s+(?:[2-9]\d|\d{3,})|gh run watch"
    r"|\bjob wait\b|cc-job (?:wait|logs)|tail\s+--pid|time\.sleep\(\d{2,}"
    r"|kubectl [^\n;|]*\bwait\b|rollout status"
)
REPO = re.compile(r"(?:~|\$HOME|/home/\w+)?/?\bcode/([A-Za-z0-9_.-]+)")
REFUSAL = re.compile(r"(\S+T\S+) (\w+) refused")


class Cmd(NamedTuple):
    t1: float
    project: str
    text: str
    seconds: float


class Finding(NamedTuple):
    t: float
    rule: str
    project: str
    subject: str
    message: str

    @property
    def key(self) -> str:
        return f"{dt.date.fromtimestamp(self.t)} {self.rule} {self.project} {self.subject}".strip()

    def line(self) -> str:
        when = dt.datetime.fromtimestamp(self.t).strftime("%Y-%m-%d %H:%M")
        return f"{when} {self.rule:8}{self.project}: {self.message}"


def kind(text: str) -> str | None:
    """test, build or wait; None for anything else. Text that is only quoted doesn't count."""
    s = SEARCH.sub(" ", MESSAGE.sub(" ", HEREDOC.sub(" ", text)))
    work = WAIT_LOOP.sub(" ", s)
    if AGENT.search(work):
        return None
    k = "test" if TEST.search(work) else "build" if BUILD.search(work) else None
    if WAIT.search(s):
        return None if k else "wait"  # a run mixed with a wait measures neither
    return k


def family(text: str) -> str:
    """The test or build command with paths, ids and tuning flags removed, to compare runs."""
    s = SEARCH.sub(" ", MESSAGE.sub(" ", HEREDOC.sub(" ", text)))
    m = re.search(rf"(?:{TEST.pattern}|{BUILD.pattern})[^;&|\n]*", s)
    s = m.group(0) if m else s
    s = re.sub(r"\d*>{1,2}\s*\S*", " ", s)
    s = re.sub(r"/tmp/\S+|/home/\S+|~/\S+|\$\w+", "P", s)
    s = re.sub(
        r"--(?:port|workers|test-threads|output|reporter|jobs)[= ]\S+|-[jn] ?\d+|\d+$", "", s
    )
    s = re.sub(r"[0-9a-f]{7,40}|\d{4,}", "N", s)
    return re.sub(r"[\s'\"\\]+", " ", s).strip()[:120]


def command_text(message: str) -> str:
    """The shell text in a stored tool_use message ('Bash {"command": ...}')."""
    body = message.partition(" ")[2]
    try:
        d = json.loads(body)
    except ValueError:
        return body
    c = (d.get("command") or d.get("cmd") or "") if isinstance(d, dict) else body
    return c if isinstance(c, str) else " ".join(map(str, c))


def commands(con: sqlite3.Connection, since: str) -> Iterator[Cmd]:
    """Finished foreground shell commands since an ISO time, by end time."""
    marks = ",".join("?" * len(SHELL_TOOLS))
    texts: dict[tuple[str, str], list[str]] = defaultdict(list)
    for sid, ts, text in con.execute(
        "SELECT sid, ts, text FROM messages WHERE kind='tool_use' AND ts>=? ORDER BY id", (since,)
    ):
        if text.partition(" ")[0] in SHELL_TOOLS:
            texts[sid, ts].append(text)
    last: dict[str, str] = {}
    out = []
    for sid, t0, t1, detail, project, cwd in con.execute(
        "SELECT p.sid, p.t0, p.t1, p.detail, s.project, s.cwd FROM spans p JOIN sessions s USING(sid)"
        f" WHERE p.kind='tool' AND p.name IN ({marks}) AND p.t0>=? ORDER BY p.t0, p.rowid",
        (*SHELL_TOOLS, since),
    ):
        queue = texts.get((sid, t0))
        if not queue:
            continue
        text = command_text(queue.pop(0))
        d = json.loads(detail) if detail else {}
        if m := REPO.search(text):
            last[sid] = m.group(1)
        if d.get("bg") or d.get("unpaired"):
            continue
        here = REPO.search(cwd or "")
        name = last.get(sid) or (here.group(1) if here else None) or project or "?"
        out.append(Cmd(epoch(t1), name, text, epoch(t1) - epoch(t0)))
    out.sort(key=lambda c: c.t1)
    yield from out


def refusals(paths: Iterable[Path]) -> list[tuple[float, str]]:
    """(time, host) of each refusal in launcher logs ('<iso time> <host> refused ...')."""
    out = []
    for p in paths:
        for line in p.read_text(errors="replace").splitlines():
            if m := REFUSAL.match(line):
                out.append((dt.datetime.fromisoformat(m[1]).timestamp(), m[2]))
    return sorted(out)


def find(cmds: Iterable[Cmd], refused: Iterable[tuple[float, str]] = ()) -> list[Finding]:
    seen: set[str] = set()
    out: list[Finding] = []

    def add(*a) -> None:
        f = Finding(*a)
        if f.key not in seen:
            seen.add(f.key)
            out.append(f)

    runs: dict[tuple[str, str], deque[float]] = defaultdict(lambda: deque(maxlen=12))
    waits: dict[str, deque[tuple[float, float]]] = defaultdict(deque)
    for c in cmds:
        k = kind(c.text)
        if k in ("test", "build"):
            fam = family(c.text)
            past = runs[c.project, fam]
            if c.seconds >= 300:
                add(c.t1, "slow", c.project, k, f"{c.seconds:.0f} s: {fam}")
            if len(past) >= 4:
                usual = median(past)
                if usual >= 20 and c.seconds > 2 * usual and c.seconds - usual >= 60:
                    msg = f"{c.seconds:.0f} s, usually {usual:.0f} s: {fam}"
                    add(c.t1, "slower", c.project, fam, msg)
            past.append(c.seconds)
        elif k == "wait":
            w = waits[c.project]
            w.append((c.t1, c.seconds))
            while w[0][0] < c.t1 - 86400:
                w.popleft()
            total = sum(s for _, s in w)
            if total >= 5400:
                msg = f"{total / 60:.0f} agent-minutes in 24 h over {len(w)} waits"
                add(c.t1, "waiting", c.project, "", msg)
    recent: dict[str, deque[float]] = defaultdict(deque)
    for t, host in refused:
        r = recent[host]
        r.append(t)
        while r[0] < t - 3600:
            r.popleft()
        if len(r) >= 20:
            add(t, "refused", host, "", f"{len(r)} refused jobs in an hour")
    return sorted(out)


def append_log(path: Path, findings: Iterable[Finding]) -> int:
    """Append findings not logged before (matched by day, rule, project, subject)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    known = set()
    if path.exists():
        known = {json.loads(x)["key"] for x in path.read_text().splitlines() if x.strip()}
    new = [f for f in findings if f.key not in known]
    with path.open("a") as fh:
        for f in new:
            at = dt.datetime.fromtimestamp(f.t).astimezone().isoformat(timespec="seconds")
            row = {"at": at, "rule": f.rule, "project": f.project, "what": f.message, "key": f.key}
            fh.write(json.dumps(row) + "\n")
    return len(new)


def report(con: sqlite3.Connection, days: float, logs: list[Path], log: Path | None) -> None:
    now = dt.datetime.now(dt.UTC)
    since = (now - dt.timedelta(days=days + HISTORY_DAYS)).isoformat(timespec="milliseconds")
    since = since[:-6] + "Z"
    start = now.timestamp() - days * 86400
    found = [f for f in find(commands(con, since), refusals(logs)) if f.t >= start]
    if log:
        print(f"{append_log(log, found)} new of {len(found)} findings -> {log}")
        return
    for f in found:
        print(f.line())
    print(f"{len(found)} findings in {days:g} days")
