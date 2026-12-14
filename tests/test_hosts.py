from pathlib import Path

from tix import hosts


def test_origin_is_lowest_counter():
    assert hosts.origin_device(["BBBBBBB:1797000100", "AAAAAAA:1797000000"]) == "AAAAAAA"
    assert hosts.origin_device(["AAAAAAA:5"]) == "AAAAAAA"
    assert hosts.origin_device([]) is None
    assert hosts.origin_device(["junk"]) is None


def _config(tmp_path: Path, home: Path) -> Path:
    c = tmp_path / "config.xml"
    c.write_text(
        f"""<configuration>
  <folder id="claude" path="{home}/.claude"/>
  <folder id="deep" path="{home}/.claude/projects/x"/>
  <device id="AAAAAAA-REST" name="one"/>
  <gui tls="false"><address>127.0.0.1:1</address><apikey>k</apikey></gui>
</configuration>"""
    )
    return c


def test_locate_and_names(tmp_path, monkeypatch):
    home = tmp_path / "home" / "me"
    monkeypatch.setattr(hosts, "HOME", home)
    dev = tmp_path / "devices"
    dev.write_text("# relayed peers\nBBBBBBB two\n")
    o = hosts.Origins(str(_config(tmp_path, home)), dev)
    assert o.base == "http://127.0.0.1:1"
    assert o.names == {"AAAAAAA": "one", "BBBBBBB": "two"}
    # longest folder wins; another host's home maps onto this one's tree
    assert o.locate(f"{home}/.claude/projects/x/a.jsonl") == ("deep", "a.jsonl")
    assert o.locate(f"{home}/.claude/projects/y/a.jsonl") == ("claude", "projects/y/a.jsonl")
    assert o.locate("/home/other/.claude/projects/y/a.jsonl") == ("claude", "projects/y/a.jsonl")
    assert o.locate("/tmp/a.jsonl") is None


def test_host_from_rest(tmp_path, monkeypatch):
    home = tmp_path / "home" / "me"
    monkeypatch.setattr(hosts, "HOME", home)
    o = hosts.Origins(str(_config(tmp_path, home)), tmp_path / "none")
    answers = {
        "projects/a.jsonl": {"global": {"version": ["CCCCCCC:9", "AAAAAAA:3"]}},
        "projects/b.jsonl": {"global": {"version": ["DDDDDDD:3"]}},
        "projects/c.jsonl": None,  # 404: not scanned yet, so it was made here
    }
    monkeypatch.setattr(o, "_file", lambda fid, rel: answers[rel])
    assert o.host(f"{home}/.claude/projects/a.jsonl") == "one"
    assert o.host(f"{home}/.claude/projects/b.jsonl") == "syncthing:DDDDDDD"
    assert o.host(f"{home}/.claude/projects/c.jsonl") == hosts.HOST
    assert o.host("/tmp/elsewhere.jsonl") == hosts.HOST

    def down(fid, rel):
        raise OSError("refused")

    o2 = hosts.Origins(str(_config(tmp_path, home)), tmp_path / "none")
    monkeypatch.setattr(o2, "_file", down)
    assert o2.host(f"{home}/.claude/projects/a.jsonl") is None
    assert o2.failed


def test_recorded_only_with_a_record(tmp_path, monkeypatch):
    home = tmp_path / "home" / "me"
    monkeypatch.setattr(hosts, "HOME", home)
    o = hosts.Origins(str(_config(tmp_path, home)), tmp_path / "none")
    answers = {"projects/a.jsonl": {"global": {"version": ["AAAAAAA:3"]}}, "projects/c.jsonl": None}
    monkeypatch.setattr(o, "_file", lambda fid, rel: answers[rel])
    assert o.recorded(f"{home}/.claude/projects/a.jsonl") == "one"
    assert o.recorded(f"{home}/.claude/projects/c.jsonl") is None
