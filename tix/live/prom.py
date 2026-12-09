"""Optional Prometheus poller for the live view's boxes (stdlib only).

One round = a plain HTTP GET of `<url>/api/v1/query?query=...` per box and metric, with a short
timeout. A failure is data, not an error: that metric (or the whole box) is `None` and the page
shows "no data". Which queries run comes from the site file; the only built-in knowledge is the
documented defaults below for node_exporter (cpu, mem, rx, up) and nvidia_gpu_exporter
(`nvidia_smi_*`: gpu, vram), used when a box gives a `selector` and no override.

Metrics per box (all fractions 0..1 except rx in bytes/s and pods as a count):
  up, cpu, mem, gpu, vram, rx, pods
"""

from __future__ import annotations

import json
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .sitefile import Box, Site

NET_SKIP = "lo|veth.*|docker.*|br-.*|cni.*|flannel.*|cali.*|virbr.*"


def _lbl(*parts: str) -> str:
    inner = ",".join(p for p in parts if p)
    return "{" + inner + "}" if inner else ""


def default_queries(box: Box) -> dict[str, str]:
    """Documented defaults, built from the box's selectors. Empty when it has none."""
    p = box.prom
    sel, gsel = p.get("selector", ""), p.get("gpu_selector", p.get("selector", ""))
    q: dict[str, str] = {}
    if sel:
        q["up"] = f"min(up{_lbl(sel)})"
        idle = _lbl('mode="idle"', sel)
        q["cpu"] = f"1 - avg(rate(node_cpu_seconds_total{idle}[1m]))"
        q["mem"] = (
            f"1 - sum(node_memory_MemAvailable_bytes{_lbl(sel)}) / sum(node_memory_MemTotal_bytes{_lbl(sel)})"
        )
        nic = _lbl(f'device!~"{NET_SKIP}"', sel)
        q["rx"] = f"sum(rate(node_network_receive_bytes_total{nic}[1m]))"
    if box.kind == "gpu" and gsel:
        q["gpu"] = f"avg(nvidia_smi_utilization_gpu_ratio{_lbl(gsel)})"
        q["vram"] = (
            f"sum(nvidia_smi_memory_used_bytes{_lbl(gsel)}) / sum(nvidia_smi_memory_total_bytes{_lbl(gsel)})"
        )
    return q


def queries_for(box: Box) -> dict[str, str]:
    """Defaults overlaid with the site file's own queries ({sel} and {gsel} are substituted)."""
    q = default_queries(box)
    sel = box.prom.get("selector", "")
    gsel = box.prom.get("gpu_selector", sel)
    for k, v in box.prom.get("queries", {}).items():
        q[k] = v.replace("{sel}", sel).replace("{gsel}", gsel)
    return q


def fetch(url: str, query: str, timeout: float) -> float | None:
    """One instant query -> the first sample as a float, or None (no series, NaN, odd shape).
    Network and HTTP failures raise OSError/ValueError for the caller to count."""
    u = url.rstrip("/") + "/api/v1/query?" + urllib.parse.urlencode({"query": query})
    with urllib.request.urlopen(
        urllib.request.Request(u, headers={"Accept": "application/json"}), timeout=timeout
    ) as r:
        d = json.loads(r.read(1 << 20))
    if not isinstance(d, dict) or d.get("status") != "success":
        raise ValueError("query failed")
    res = (d.get("data") or {}).get("result")
    if not isinstance(res, list) or not res:
        return None
    v: Any = res[0].get("value") if isinstance(res[0], dict) else None
    try:
        x = float(v[1])
    except TypeError, ValueError, IndexError:
        return None
    return x if math.isfinite(x) else None


def collect(url: str, site: Site, timeout: float = 3.0, fetcher=None) -> dict:
    """One polling round -> {box id: {up, cpu, mem, gpu, vram, rx, pods, nodata}}."""
    fetcher = fetcher or fetch
    jobs = [(b.id, k, q) for b in site.boxes for k, q in queries_for(b).items()]
    failed = {"n": 0}

    def one(job):
        bid, k, q = job
        try:
            return bid, k, fetcher(url, q, timeout)
        except OSError, ValueError, urllib.error.URLError:
            failed["n"] += 1
            return bid, k, None

    out: dict[str, dict] = {b.id: {} for b in site.boxes}
    if jobs:
        with ThreadPoolExecutor(max_workers=6) as ex:
            for bid, k, v in ex.map(one, jobs):
                out[bid][k] = v
    for b in site.boxes:
        m = out[b.id]
        if b.kind == "cluster" and m.get("cpu") is None:
            cs = [out[c.id].get("cpu") for c in site.children(b.id)]
            cs = [c for c in cs if c is not None]
            if cs:
                m["cpu"] = sum(cs) / len(cs)
        up = m.get("up")
        m["up"] = None if up is None else up >= 1
        for k in ("cpu", "mem", "gpu", "vram"):
            if m.get(k) is not None:
                m[k] = min(1.0, max(0.0, m[k]))
        if m.get("pods") is not None:
            m["pods"] = max(0, int(round(m["pods"])))
        m["nodata"] = all(
            m.get(k) is None for k in ("cpu", "mem", "gpu", "vram", "rx", "pods", "up")
        )
    return out


class Poller(threading.Thread):
    def __init__(
        self, url: str, site: Site, push, interval: float = 10.0, timeout: float = 3.0, fetcher=None
    ):
        super().__init__(daemon=True)
        self.url, self.site, self.push = url, site, push
        self.interval, self.timeout, self.fetcher = interval, timeout, fetcher
        self.stop_ev = threading.Event()

    def run(self) -> None:
        while not self.stop_ev.is_set():
            t0 = time.time()
            try:  # noqa: SIM105
                self.push(collect(self.url, self.site, self.timeout, self.fetcher), "prom")
            except Exception:  # noqa: BLE001 - a bad round must never kill the poller
                pass
            self.stop_ev.wait(max(1.0, self.interval - (time.time() - t0)))
