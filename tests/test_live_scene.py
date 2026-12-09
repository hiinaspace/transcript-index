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
    pub = SITE.public()
    assert all(set(b) == {"id", "label", "kind", "parent"} for b in pub)
    assert "prom" not in json.dumps(pub)


@pytest.mark.parametrize(
    "doc",
    [
        [],
        {"boxes": [{"id": "Bad Id", "label": "x", "kind": "server"}]},
        {"boxes": [{"id": "a", "label": "x", "kind": "toaster"}]},
        {"boxes": [{"id": "a", "label": "x", "kind": "node", "parent": "nope"}]},
        {
            "boxes": [
                {"id": "a", "label": "x", "kind": "server"},
                {"id": "a", "label": "y", "kind": "server"},
            ]
        },
        {"boxes": [{"id": "a", "label": "x", "kind": "server", "patterns": ["("]}]},
    ],
)
def test_site_rejects_bad(doc):
    with pytest.raises(sitefile.SiteError):
        sitefile.parse(doc)


@pytest.mark.parametrize(
    "cmd,want",
    [
        ("ssh gpu-box nvidia-smi", "gpu-box"),
        ("sudo -u me timeout 5 ssh -p 22 me@gpu-box.example ls", "gpu-box"),
        ("scp f.tar gpu-box:/tmp", "gpu-box"),
        ('bash -c "ssh agent-box ls"', "agent-box"),
        ("cc-job run x", "cluster"),
        ("local-job -- cargo test", "agent-box"),
        ("cd /work\nssh gpu-box nvidia-smi", "gpu-box"),
        ("cd /work &&\\\n ssh gpu-box ls", "gpu-box"),
    ],
)
def test_command_to_box(cmd, want):
    assert box(cmd) == want


@pytest.mark.parametrize(
    "cmd",
    [
        "echo ssh node-a",
        'git commit -m "ssh gpu-box"',
        "ssh unknown ls",
        "ls /tmp",
        "",
        "grep ssh gpu-box f",
        'echo "a\nssh gpu-box ls"',
        "echo a \\\n ssh gpu-box",
    ],
)
def test_command_negative(cmd):
    assert box(cmd) is None


def test_hook_box_and_privacy(monkeypatch, tmp_path):
    monkeypatch.setenv("TIX_LIVE_SITE", str(EXAMPLE))
    monkeypatch.setenv("TIX_LIVE_HOST", "agent-box")
    p = {
        "hook_event_name": "PreToolUse",
        "session_id": "s1",
        "tool_name": "Bash",
        "tool_use_id": "t1",
        "tool_input": {"command": "ssh gpu-box SECRETSENTINEL"},
    }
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
        body = json.dumps(
            {"status": "success", "data": {"result": [{"value": [0, "0.5"]}]}}
        ).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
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
    assert (
        out["gpu-box"]["cpu"] == 0.5
        and out["gpu-box"]["gpu"] == 0.5
        and out["gpu-box"]["up"] is False
    )  # stub answers 0.5, below 1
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


def _feed(cwd, **kw):
    from tix.live import tail

    f = tail.F("/x/a.jsonl", "claude")
    out: list = []
    tail.Mapper(f).feed(
        {
            "type": "user",
            "sessionId": "s-1",
            "cwd": cwd,
            "timestamp": "2026-01-01T00:00:00Z",
            "message": {"role": "user", "content": "hi"},
        },
        out,
    )
    return out


def test_tail_skips_foreign_transcripts(tmp_path, monkeypatch):
    from tix.live import tail

    monkeypatch.setattr(tail, "INCLUDE_FOREIGN", False)
    here = tmp_path / "proj"
    here.mkdir()
    assert _feed(str(here))
    assert _feed("/home/other-user-xyz/never/here") == []
    monkeypatch.setattr(tail, "INCLUDE_FOREIGN", True)
    assert _feed("/home/other-user-xyz/never/here")


def test_host_first_writer_wins(capsys):
    from tix.live.state import Config, Machine

    m = Machine(Config(long_tool=60, very_long_tool=600, idle_after=90))
    base = {"ev": "SessionStart", "sid": "s-9", "ts": 1.0}
    m.apply({**base, "src": "tail", "host": "box-one"}, now=1.0)
    m.apply({**base, "src": "tail", "host": "box-two"}, now=2.0)
    m.apply({**base, "src": "tail", "host": "box-two"}, now=3.0)
    assert m.sessions["s-9"].host == "box-one"
    assert capsys.readouterr().err.count("keeping box-one") == 1  # logged once
    m.apply({**base, "host": "box-three"}, now=4.0)  # a hook beats a tailer
    assert m.sessions["s-9"].host == "box-three"
    m.apply({**base, "src": "tail", "host": "box-one"}, now=5.0)  # but not the other way round
    assert m.sessions["s-9"].host == "box-three"


def test_vault_named_project_uses_room_that_lists_it_else_lobby():
    listed = [{"slug": "meta", "title": "Meta", "projects": ["vault-dir"]}]
    assert scene.room_of("vault-dir", listed) == "meta"
    assert (
        scene.room_of("vault-dir", [{"slug": "x", "title": "X", "projects": ["other"]}]) == "lobby"
    )


def test_control_room_mapping(tmp_path):
    vault = tmp_path / "my-vault"
    inside = str(vault / "projects" / "x")
    assert scene.is_control("my-vault", "", vault)
    assert scene.is_control("My-Vault", "", vault)
    assert scene.is_control("other", inside, vault)
    assert not scene.is_control("other", str(tmp_path / "my-vault-2"), vault)
    assert not scene.is_control("my-vault", inside, None)
    rooms = [{"slug": "meta", "title": "Meta", "projects": ["my-vault"]}]
    assert scene.room_for("my-vault", "", rooms, vault) == "meta"  # a listed room wins
    assert scene.room_for("my-vault", "", [], vault) == scene.CONTROL
    assert scene.room_for("other", inside, [], vault) == scene.CONTROL
    assert scene.room_for("other", "/elsewhere", [], vault) == "lobby"
    assert scene.room_for("my-vault", "", [], None) == "lobby"


def test_public_rooms_adds_control_only_with_vault():
    slugs = lambda rs: [r["slug"] for r in rs]  # noqa: E731
    assert slugs(scene.public_rooms([])) == ["lobby"]
    with_c = scene.public_rooms([], control=True)
    assert slugs(with_c) == ["control", "lobby"] and with_c[0]["control"] is True


def test_iso_routes_serve_one_scene():
    from tix.live import daemon

    assert set(daemon.ROUTES) == {"/iso", "/iso/a", "/iso/b"}
    assert set(daemon.ROUTES.values()) == {"scene.html"}
    for f in (
        "scene.js",
        "view.js",
        "layout_a.js",
        "layout_b.js",
        "iso.js",
        "iso.css",
        "mascot.js",
    ):
        assert (daemon.WEB / f).exists()


def test_sim_has_control_room_session():
    evs = [e for e in sim.scenario("default", seed=7)] if hasattr(sim, "scenario") else []
    text = json.dumps(evs) if evs else Path(sim.__file__).read_text()
    assert "ops-vault" in text


def test_default_sim_site_ships_inside_the_package_and_daemon_flags_reject_non_finite():
    from tix.live import cli, sim

    assert sim.EXAMPLE.parent.name == "live" and sim.EXAMPLE.is_file()
    assert sitefile.load(str(sim.EXAMPLE)).boxes
    import argparse

    p = argparse.ArgumentParser()
    cli.add(p.add_subparsers().add_parser("live"))
    for bad in ("nan", "inf", "-1", "0"):
        for flag in ("--long-tool", "--very-long-tool", "--idle-after", "--expire-after"):
            with pytest.raises(SystemExit):
                p.parse_args(["live", "daemon", flag, bad])
