"""Which machine a transcript file came from.

Session logs reach the indexing host by Syncthing, so the file's location says
nothing about where the session ran. Syncthing does: every file carries a
version vector with one counter per device that ever changed it, and the
counters are clock-based, so the device with the lowest counter created the
file. That device is the session's host. A file Syncthing does not know (not
in a shared folder, or not scanned yet) is this host's.

Device names come from this host's Syncthing config. A device this host never
talks to directly (its files arrive through a relay peer) is named by a local
file, $TIX_DEVICES or ~/.config/tix/devices, one `SHORTID name` per line.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from . import collect

HOST = os.uname().nodename
HOME = Path.home()
CONFIGS = (
    os.environ.get("TIX_SYNCTHING_CONFIG", ""),
    str(HOME / ".config/syncthing/config.xml"),
    str(HOME / ".local/state/syncthing/config.xml"),
)
DEVICES_FILE = Path(os.environ.get("TIX_DEVICES", HOME / ".config/tix/devices"))
OTHER_HOME = re.compile(r"^/home/[^/]+/")


def origin_device(version: list[str]) -> str | None:
    """Short device id with the lowest counter in a Syncthing version vector ("ID:counter")."""
    best = None
    for v in version or []:
        dev, _, n = v.rpartition(":")
        if dev and n.isdigit() and (best is None or int(n) < best[0]):
            best = (int(n), dev)
    return best[1] if best else None


def read_devices_file(path: Path) -> dict[str, str]:
    out = {}
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        parts = line.split("#", 1)[0].split()
        if len(parts) >= 2:
            out[parts[0][:7].upper()] = parts[1]
    return out


class Origins:
    """Resolve file paths to host names through the local Syncthing REST API."""

    def __init__(self, config: str | None = None, devices_file: Path | None = None):
        self.base = self.key = None
        self.folders: list[tuple[str, str]] = []  # (path with trailing /, folder id), longest first
        self.names: dict[str, str] = {}
        for c in [config] if config else CONFIGS:
            if c and os.path.exists(c):
                self._load(c)
                break
        self.names.update(read_devices_file(devices_file or DEVICES_FILE))
        self.cache: dict[str, str | None] = {}
        self.failed = False

    def _load(self, path: str) -> None:
        root = ET.parse(path).getroot()
        gui = root.find("gui")
        if gui is not None and gui.findtext("apikey"):
            addr = gui.findtext("address") or "127.0.0.1:8384"
            scheme = "https" if gui.get("tls") == "true" else "http"
            self.base, self.key = f"{scheme}://{addr}", gui.findtext("apikey")
        for f in root.findall("folder"):
            if f.findtext("paused") == "true":
                continue  # its files cannot be asked about; treat them as not shared
            p = os.path.expanduser(f.get("path", "")).rstrip("/") + "/"
            self.folders.append((p, f.get("id", "")))
        self.folders.sort(key=lambda x: -len(x[0]))
        for d in root.findall("device"):
            self.names[d.get("id", "")[:7]] = d.get("name") or d.get("id", "")[:7]

    def locate(self, path: str) -> tuple[str, str] | None:
        """(folder id, path inside it) for a local path, or for another host's path under /home/X/
        when the same tree is a shared folder here."""
        for cand in (path, OTHER_HOME.sub(str(HOME) + "/", path)):
            for prefix, fid in self.folders:
                if cand.startswith(prefix):
                    return fid, cand[len(prefix) :]
        return None

    def _file(self, fid: str, rel: str) -> dict | None:
        q = urllib.parse.urlencode({"folder": fid, "file": rel})
        req = urllib.request.Request(
            f"{self.base}/rest/db/file?{q}", headers={"X-API-Key": self.key or ""}
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise

    def device(self, path: str) -> str | None:
        """Short id of the device that created path, or None if Syncthing can't say."""
        if not self.base or self.failed:
            return None
        loc = self.locate(path)
        if not loc:
            return None
        if path in self.cache:
            return self.cache[path]
        try:
            info = self._file(*loc)
        except OSError, ValueError:
            self.failed = True  # Syncthing down: don't pay a timeout per file
            return None
        dev = origin_device((info or {}).get("global", {}).get("version")) if info else None
        self.cache[path] = dev
        return dev

    def name(self, dev: str) -> str:
        return self.names.get(dev, f"syncthing:{dev}")

    def recorded(self, path: str) -> str | None:
        """Host that created path if there is a record of it (even deleted), else None."""
        if kept := collect.host_of(path):
            return kept
        dev = self.device(path)
        return self.name(dev) if dev else None

    def host(self, path: str) -> str | None:
        """Host that created path; this host for a file Syncthing doesn't know; None when
        Syncthing can't be asked (the caller keeps whatever host it had). A collected log's folder
        names its host, whatever Syncthing says."""
        if kept := collect.host_of(path):
            return kept
        dev = self.device(path)
        if dev is None:
            return None if self.failed else HOST
        return self.name(dev)
