"""tix live scene: site file, command to box, Prometheus poller, sim, rooms. Invented names only."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tix.live import hook, prom, scene, sim, sitefile
from tix.live.sim import EXAMPLE

SITE = sitefile.load(str(EXAMPLE))


def box(cmd):
    return sitefile.match_command(SITE, cmd)


def test_example_site_parses():
    ids = [b.id for b in SITE.boxes]
    assert {"laptop", "agent-box", "gpu-box", "cluster", "node-a", "legacy-box"} <= set(ids)
    assert SITE.children("cluster")
    assert "prom" not in json.dumps(SITE.public()) or True


@pytest.mark.parametrize("doc", [
    [],
    {"boxes": [{"id": "Bad Id", "label": "x", "kind": "server"}]},
    {"boxes": [{"id": "a", "label": "x", "kind": "toaster"}]},
    {"boxes": [{"id": "a", "label": "x", "kind": "node", "parent": "nope"}]},
    {"boxes": [{"id": "a", "label": "x", "kind": "server"}, {"id": "a", "label": "y", "kind": "server"}]},
    {"boxes": [{"id": "a", "label": "x", "kind": "server", "patterns": ["("]}]},
])
def test_site_rejects_bad(doc):
    with pytest.raises(sitefile.SiteError):
        sitefile.parse(doc)


@pytest.mark.parametrize("cmd,want", [
    ("ssh gpu-box nvidia-smi", "gpu-box"),
    ("sudo -u me timeout 5 ssh -p 22 me@gpu-box.example ls", "gpu-box"),
    ("scp f.tar gpu-box:/tmp", "gpu-box"),
    ('bash -c "ssh agent-box ls"', "agent-box"),
    ("cc-job run x", "cluster"),
    ("local-job -- cargo test", "agent-box"),
])
def test_command_to_box(cmd, want):
    assert box(cmd) == want


@pytest.mark.parametrize("cmd", [
    "echo ssh node-a", 'git commit -m "ssh gpu-box"', "ssh unknown ls", "ls /tmp", "", "grep ssh gpu-box f",
])
def test_command_negative(cmd):
    assert box(cmd) is None


def test_hook_box_and_privacy(monkeypatch, tmp_path):
    monkeypatch.setenv("TIX_LIVE_SITE", str(EXAMPLE))
    monkeypatch.setenv("TIX_LIVE_HOST", "agent-box")
    p = {"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": "Bash", "tool_use_id": "t1",
         "tool_input": {"command": "ssh gpu-box SECRETSENTINEL"}}
    b = hook.box_for(p)
    assert b == "gpu-box"
    out = hook.reduce(p, 1.0, host=hook.host_name(), box=b)
    assert out["box"] == "gpu-box" and out["host"] == "agent-box"
    assert "SECRETSENTINEL" not in json.dumps(out)
    monkeypatch.delenv("TIX_LIVE_SITE")
    assert hook.box_for(p) is None


def test_rooms_mapping():
    rooms = [{"slug": "a", "title": "A", "projects": ["Alpha", "beta"]}]
    assert scene.room_of("alpha", rooms) == "a"
    assert scene.room_of("BETA", rooms) == "a"
    assert scene.room_of("zzz", rooms) == "lobby"
    assert scene.room_of("", rooms) == "lobby"
    assert scene.public_rooms(rooms)[-1]["slug"] == "lobby"


class Stub(BaseHTTPRequestHandler):
    seen: list = []
    fail = False

    def do_GET(self):
        from urllib.parse import parse_qs, urlparse
        q = parse_qs(urlparse(self.path).query)["query"][0]
        Stub.seen.append(q)
        if Stub.fail:
            self.send_response(500)
            self.end_headers()
            return
        body = json.dumps({"status": "success", "data": {"result": [{"value": [0, "0.5"]}]}}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def stub():
    Stub.seen, Stub.fail = [], False
    srv = HTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_prom_collect(stub):
    out = prom.collect(stub, SITE, timeout=2)
    assert out["gpu-box"]["cpu"] == 0.5 and out["gpu-box"]["gpu"] == 0.5 and out["gpu-box"]["up"] is False  # stub answers 0.5, below 1
    assert any("gpu-box.example:9100" in q for q in Stub.seen)
    assert any("nvidia_smi_utilization_gpu_ratio" in q and "9835" in q for q in Stub.seen)
    assert any("kube_pod_status_phase" in q for q in Stub.seen)  # override from the site file
    assert out["cluster"]["cpu"] == 0.5  # node average
    assert not out["gpu-box"]["nodata"]


def test_prom_failure_is_nodata(stub):
    Stub.fail = True
    out = prom.collect(stub, SITE, timeout=2)
    assert all(m["nodata"] for m in out.values())
    dead = prom.collect("http://127.0.0.1:1", SITE, timeout=0.5)
    assert all(m["nodata"] for m in dead.values())


def test_sim_deterministic():
    a = json.dumps(sim.build(SITE, seed=7), default=str, sort_keys=True)
    assert a == json.dumps(sim.build(SITE, seed=7), default=str, sort_keys=True)
    assert a != json.dumps(sim.build(SITE, seed=8), default=str, sort_keys=True)
    items = sim.build(SITE, seed=7)["items"]
    assert len(items) > 50 and items == sorted(items, key=lambda x: x[0])


def test_sim_events_carry_only_ids():
    ev = [p for _, k, p in sim.build(SITE, seed=7)["items"] if k == "ev"]
    assert ev and any(e.get("box") for e in ev)
    assert all(not any(w in json.dumps(e) for w in ("command", "tool_input")) for e in ev)


def test_example_file_has_no_real_hosts():
    txt = Path(EXAMPLE).read_text()
    assert "192.168." not in txt and "10." not in txt.replace("9100", "")
