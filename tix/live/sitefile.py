"""Site description for the live view: the boxes (machines) agents run on or send work to.

Standalone on purpose (stdlib only, no relative imports) so the hook forwarder can import it by
path when TIX_LIVE_SITE is set. A site file is local configuration and is never committed with real
values; `examples/site.example.json` is the invented example.

Schema (JSON):
  {"boxes": [{
      "id": "gpu-box",              # [a-z0-9._-], unique
      "label": "GPU desktop",       # shown on the page (default: id)
      "kind": "gpu",                # laptop | server | gpu | cluster | node
      "parent": "cluster",          # optional, a node's cluster
      "hosts": ["gpu-box"],         # names an event's `host` may carry when agents run ON this box
      "ssh": ["gpu-box", "gpu-*"],  # ssh/scp/rsync destinations that mean "work sent to this box"
      "patterns": ["^cc-job\\b"],   # regexes matched at the start of a command segment
      "prom": {"selector": "instance=\"gpu-box:9100\"", "gpu_selector": "...",
               "queries": {"cpu": "...", "pods": "..."}}}]}
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex

KINDS = ("laptop", "server", "gpu", "cluster", "node")
ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
QUERY_KEYS = ("up", "cpu", "mem", "gpu", "vram", "rx", "pods")
MAX_BOXES = 64
MAX_LIST = 32


class SiteError(ValueError):
    pass


class Box:
    def __init__(self, d: dict):
        self.id: str = d["id"]
        self.label: str = d["label"]
        self.kind: str = d["kind"]
        self.parent: str = d["parent"]
        self.hosts: list[str] = d["hosts"]
        self.ssh: list[str] = d["ssh"]
        self.patterns: list[re.Pattern] = [re.compile(p) for p in d["patterns"]]
        self.prom: dict = d["prom"]


class Site:
    def __init__(self, boxes: list[Box]):
        self.boxes = boxes
        self.by_id = {b.id: b for b in boxes}

    def public(self) -> list[dict]:
        """What the page may see: identity and structure only, never patterns or selectors."""
        return [
            {"id": b.id, "label": b.label, "kind": b.kind, "parent": b.parent} for b in self.boxes
        ]

    def children(self, box_id: str) -> list[Box]:
        return [b for b in self.boxes if b.parent == box_id]

    def host_box(self, host: str) -> str | None:
        """The box an event's `host` names, or None (the page then shows a generic box)."""
        h = (host or "").strip().lower()
        if not h:
            return None
        for b in self.boxes:
            if h == b.id or h in (x.lower() for x in b.hosts):
                return b.id
        return None

    def match_command(self, command) -> str | None:
        return match_command(self, command)


def _strlist(v, what: str, rx=None) -> list[str]:
    if v is None:
        return []
    if (
        not isinstance(v, list)
        or len(v) > MAX_LIST
        or not all(isinstance(x, str) and x and len(x) <= 200 for x in v)
    ):
        raise SiteError(f"{what}: expected a list of at most {MAX_LIST} short strings")
    if rx is not None and not all(rx.fullmatch(x) for x in v):
        raise SiteError(f"{what}: unexpected characters")
    return v


def _prom(v) -> dict:
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise SiteError("prom: expected an object")
    out: dict = {}
    for k in ("selector", "gpu_selector"):
        if v.get(k) is not None:
            if not isinstance(v[k], str) or len(v[k]) > 300:
                raise SiteError(f"prom.{k}: expected a string")
            out[k] = v[k]
    q = v.get("queries")
    if q is not None:
        if not isinstance(q, dict) or not all(
            k in QUERY_KEYS and isinstance(x, str) and len(x) <= 600 for k, x in q.items()
        ):
            raise SiteError("prom.queries: keys must be one of " + ", ".join(QUERY_KEYS))
        out["queries"] = dict(q)
    return out


def parse(obj) -> Site:
    if not isinstance(obj, dict) or not isinstance(obj.get("boxes"), list):
        raise SiteError('site: expected {"boxes": [...]}')
    if not 0 < len(obj["boxes"]) <= MAX_BOXES:
        raise SiteError(f"site: between 1 and {MAX_BOXES} boxes")
    boxes: list[Box] = []
    seen: set[str] = set()
    for raw in obj["boxes"]:
        if not isinstance(raw, dict):
            raise SiteError("box: expected an object")
        bid = raw.get("id")
        if not isinstance(bid, str) or not ID_RE.fullmatch(bid):
            raise SiteError(f"box id {bid!r}: use [a-z0-9._-], at most 32 characters")
        if bid in seen:
            raise SiteError(f"duplicate box id {bid!r}")
        seen.add(bid)
        kind = raw.get("kind")
        if kind not in KINDS:
            raise SiteError(f"box {bid}: kind must be one of {', '.join(KINDS)}")
        label = raw.get("label", bid)
        if not isinstance(label, str) or not label or len(label) > 40:
            raise SiteError(f"box {bid}: label must be a short string")
        parent = raw.get("parent") or ""
        if not isinstance(parent, str):
            raise SiteError(f"box {bid}: parent must be a box id")
        pats = _strlist(raw.get("patterns"), f"box {bid} patterns")
        for p in pats:
            try:
                re.compile(p)
            except re.error as e:
                raise SiteError(f"box {bid}: bad pattern {p!r}: {e}") from None
        boxes.append(
            Box(
                {
                    "id": bid,
                    "label": label,
                    "kind": kind,
                    "parent": parent,
                    "hosts": _strlist(raw.get("hosts"), f"box {bid} hosts", HOST_RE),
                    "ssh": _strlist(raw.get("ssh"), f"box {bid} ssh"),
                    "patterns": pats,
                    "prom": _prom(raw.get("prom")),
                }
            )
        )
    ids = {b.id: b for b in boxes}
    for b in boxes:
        if b.parent:
            p = ids.get(b.parent)
            if p is None or p.kind != "cluster" or b.kind != "node":
                raise SiteError(f"box {b.id}: parent must be a cluster and the box a node")
        elif b.kind == "node":
            raise SiteError(f"box {b.id}: a node needs a parent cluster")
    return Site(boxes)


def load(path: str) -> Site:
    try:
        with open(path, encoding="utf-8") as f:
            return parse(json.load(f))
    except OSError as e:
        raise SiteError(f"cannot read site file: {e.strerror}") from None
    except ValueError as e:
        if isinstance(e, SiteError):
            raise
        raise SiteError(f"site file is not valid JSON: {e}") from None


# ---- command -> box ----------------------------------------------------------------------

_SSH_ARG_OPTS = frozenset("bcDEeFIiJLlmOopQRSWw")  # ssh options that take a value
_WRAPPERS = frozenset(
    [
        "sudo",
        "time",
        "nohup",
        "nice",
        "ionice",
        "exec",
        "command",
        "stdbuf",
        "setsid",
        "timeout",
        "env",
        "doas",
    ]
)
_SUDO_ARG = frozenset({"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U"})
_OPS = frozenset({";", "&&", "||", "|", "&", "|&", "(", ")", ";;"})
_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_REMOTE = re.compile(r"(?:[^@/:\s]+@)?([^@/:\s\[\]]+):")
_SHELLS = frozenset({"bash", "sh", "zsh", "dash"})


def _newlines_to_semicolons(command: str) -> str:
    """An unquoted newline ends a command like `;` does; one inside quotes, or escaped, does not."""
    out, q, i = [], "", 0
    while i < len(command):
        c = command[i]
        if q == "'":
            q = "" if c == "'" else q
        elif q == '"':
            if c == "\\" and i + 1 < len(command):
                out.append(c)
                i += 1
                c = command[i]
            elif c == '"':
                q = ""
        elif c == "\\" and i + 1 < len(command):
            if command[i + 1] == "\n":
                i += 2  # line continuation
                continue
            out.append(c)
            i += 1
            c = command[i]
        elif c in "'\"":
            q = c
        elif c == "\n":
            c = ";"
        out.append(c)
        i += 1
    return "".join(out)


def _segments(command: str) -> list[list[str]]:
    command = _newlines_to_semicolons(command)
    lex = shlex.shlex(command, posix=True, punctuation_chars=";&|()")
    lex.whitespace_split = True
    segs: list[list[str]] = [[]]
    for tok in lex:
        if tok in _OPS:
            segs.append([])
        else:
            segs[-1].append(tok)
    return [s for s in segs if s]


def _ssh_dest(args: list[str]) -> str | None:
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            return args[i + 1] if i + 1 < len(args) else None
        if a.startswith("-") and len(a) > 1:
            # "-p 22" takes the next word; "-p22", "-oX=y" and flag clusters like -vN do not
            i += 2 if (len(a) == 2 and a[1] in _SSH_ARG_OPTS) else 1
            continue
        return a
    return None


def _host_of_dest(dest: str) -> str:
    d = dest.rsplit("@", 1)[-1]
    if d.startswith("ssh://"):
        d = d[6:].rsplit("@", 1)[-1]
    return d.split(":")[0].strip("[]").lower()


def _by_alias(site: Site, host: str) -> str | None:
    if not host:
        return None
    for b in site.boxes:
        for al in b.ssh:
            if host == al.lower() or (
                any(c in al for c in "*?[") and fnmatch.fnmatchcase(host, al.lower())
            ):
                return b.id
    return None


def _segment_box(site: Site, words: list[str], depth: int) -> str | None:
    i = 0
    while i < len(words):
        w = words[i]
        base = os.path.basename(w)
        if _ASSIGN.match(w):
            i += 1
        elif base in _WRAPPERS:
            i += 1
            while i < len(words) and (words[i].startswith("-") or _ASSIGN.match(words[i])):
                i += 2 if (base in ("sudo", "doas") and words[i] in _SUDO_ARG) else 1
            if base == "timeout":
                i += 1  # the duration
        else:
            break
    if i >= len(words):
        return None
    prog, args = os.path.basename(words[i]), words[i + 1 :]
    if prog == "ssh":
        dest = _ssh_dest(args)
        hit = _by_alias(site, _host_of_dest(dest)) if dest else None
        if hit:
            return hit
    elif prog in ("scp", "rsync", "sftp"):
        for a in args:
            if a.startswith("-") or a.startswith("/") or a.startswith("."):
                continue
            m = _REMOTE.match(a)
            if m:
                hit = _by_alias(site, m.group(1).lower())
                if hit:
                    return hit
    elif prog in _SHELLS and depth < 2 and "-c" in args:
        j = args.index("-c")
        if j + 1 < len(args):
            hit = match_command(site, args[j + 1], depth + 1)
            if hit:
                return hit
    text = " ".join(words[i:])
    for b in site.boxes:
        if any(p.match(text) for p in b.patterns):
            return b.id
    return None


def match_command(site: Site, command, depth: int = 0) -> str | None:
    """The box id a shell command sends work to, or None. Looks only at what a command *runs*: the
    program of each simple command (after wrappers like sudo/timeout/env). `echo ssh gpu-box`,
    a quoted argument or a file name never matches. The first matching segment wins."""
    if not isinstance(command, str) or not command.strip() or len(command) > 20000:
        return None
    try:
        segs = _segments(command)
    except ValueError:
        return None
    for words in segs:
        hit = _segment_box(site, words, depth)
        if hit:
            return hit
    return None
