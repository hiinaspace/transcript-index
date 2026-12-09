"""Smoke test for dual/ip.mjs: pi (print mode) on one pty-less side, ip driven through a pty.

Runs only when TIX_SEAT_PI points at a pi binary and TIX_DUAL_NODE at node, and `npm install` has
been run in dual/. Synthetic content only; loopback only.
"""

import fcntl
import os
import pty
import re
import shutil
import signal
import struct
import subprocess
import termios
import threading
import time
from pathlib import Path

import pytest

from tix.seat import piconfig, server

PI = os.environ.get("TIX_SEAT_PI")
NODE = os.environ.get("TIX_DUAL_NODE")
DUAL = Path(__file__).resolve().parent.parent / "dual"
ANSI = re.compile(
    r"\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b_[^\x1b]*\x1b\\|\x1b[()][A-Z0-9]|\x1b[=>]"
)

needs = pytest.mark.skipif(
    not (
        PI and NODE and shutil.which(PI) and shutil.which(NODE) and (DUAL / "node_modules").is_dir()
    ),
    reason="set TIX_SEAT_PI and TIX_DUAL_NODE and run `npm install` in dual/",
)
needs_node = pytest.mark.skipif(
    not (NODE and shutil.which(NODE) and (DUAL / "node_modules").is_dir()),
    reason="set TIX_DUAL_NODE and run `npm ci` in dual/",
)


def _req(text, system="you are inside box"):
    msgs = [{"role": "user", "text": text}]
    return {
        "messages": msgs,
        "tools": [
            {
                "name": "read",
                "description": "read a file",
                "parameters": {
                    "type": "object",
                    "required": ["path"],
                    "properties": {"path": {"type": "string"}},
                },
            }
        ],
        "system": system,
        "raw": "{}",
    }


class Pty:
    def __init__(self, argv, env, cwd):
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(cwd)
            os.execvpe(argv[0], argv, env)
        self.pid, self.fd, self.raw = pid, fd, b""
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 0, 0))
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        while True:
            try:
                d = os.read(self.fd, 65536)
            except OSError:
                return
            if not d:
                return
            self.raw += d

    def text(self):
        return ANSI.sub("", self.raw.decode("utf-8", "replace"))

    def send(self, s):
        os.write(self.fd, s.encode())

    def wait(self, needle, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            if needle in self.text():
                return True
            time.sleep(0.1)
        return False

    def close(self):
        try:
            os.kill(self.pid, signal.SIGTERM)
            os.waitpid(self.pid, 0)
        except OSError:
            pass


@needs
def test_ip_drives_pi_through_the_seat(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    home.mkdir()
    (work / "notes.txt").write_text("alpha\nbeta\ngamma\n")
    seat = server.Seat(answer_timeout=60)
    srv = server.start(seat)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    piconfig.write(tmp_path / "cfg", seat.port)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "PI_CODING_AGENT_DIR": str(tmp_path / "cfg"),
        "PI_OFFLINE": "1",
        "PI_SKIP_VERSION_CHECK": "1",
        "PI_TELEMETRY": "0",
        "TERM": "xterm-256color",
    }
    pi_out = {}
    assert PI and NODE

    def run_pi():
        assert PI is not None
        p = subprocess.run(
            [
                PI,
                "--provider",
                "seat",
                "--model",
                "seat",
                "--no-session",
                "-p",
                "count the lines in notes.txt",
            ],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        pi_out["p"] = p

    ip = Pty([NODE, str(DUAL / "ip.mjs"), f"--url=http://127.0.0.1:{seat.port}"], env, work)
    t = threading.Thread(target=run_pi)
    try:
        assert ip.wait("Waiting for the harness", 15), ip.text()
        t.start()
        # the harness's prompt lands in ip as if spoken
        assert ip.wait("count the lines in notes.txt", 20), ip.text()
        assert "tools offered: read, bash, edit, write" in ip.text()
        ip.send("/read notes.txt")
        time.sleep(0.3)
        ip.send("\r")
        time.sleep(0.3)
        ip.send("!wc -l notes.txt")
        time.sleep(0.3)
        ip.send("\r")
        time.sleep(0.3)
        ip.send("\x13")  # ctrl+s
        # pi ran both calls and the results came back into ip
        assert ip.wait("3 notes.txt", 20), ip.text()
        assert "alpha" in ip.text() and "gamma" in ip.text()
        ip.send("It has 3 lines.")
        time.sleep(0.3)
        ip.send("\r")
        t.join(40)
        assert not t.is_alive()
        assert pi_out["p"].returncode == 0, pi_out["p"].stderr
        assert "It has 3 lines." in pi_out["p"].stdout
        # what pi sent: one user prompt, then our two calls paired with two results
        turn2 = seat.store.get(2)
        assert turn2 is not None
        msgs = turn2["request"]["messages"]
        assert [m["role"] for m in msgs] == ["user", "assistant", "tool", "tool"]
        assert [c["name"] for c in msgs[1]["tool_calls"]] == ["read", "bash"]
        assert msgs[1]["tool_calls"][1]["arguments"] in (
            '{"command":"wc -l notes.txt"}',
            {"command": "wc -l notes.txt"},
        )
    finally:
        ip.close()
        seat.stop.set()
        srv.shutdown()
        srv.server_close()


@needs_node
def test_ip_escapes_seat_text_and_survives_a_seat_restart(tmp_path):
    seat = server.Seat(answer_timeout=60)
    srv = server.start(seat)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    assert NODE
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "TERM": "xterm-256color"}
    ip = Pty([NODE, str(DUAL / "ip.mjs"), f"--url=http://127.0.0.1:{seat.port}"], env, tmp_path)
    try:
        assert ip.wait("Waiting for the harness", 15), ip.text()
        seat.store.add_turn(
            _req("first \x1b]0;pwned\x07 prompt\x1b[2J", system="sys \x1b]0;pwned2\x07")
        )
        assert ip.wait("first", 20), ip.text()
        assert b"\x1b]0;pwned" not in ip.raw
        ip.send("/system")
        time.sleep(0.3)
        ip.send("\r")
        assert ip.wait("sys", 10)
        assert b"pwned2\x07" not in ip.raw
        ip.send("hello")
        time.sleep(0.3)
        ip.send("\r")
        end = time.time() + 10
        while time.time() < end and (seat.store.get(1) or {}).get("state") != "answered":
            time.sleep(0.1)
        first = seat.store.get(1)
        assert first is not None and first["reply"]["text"] == "hello"
        # a seat restart: turn ids start over under a new boot id; ip must take the new turn 1
        seat.boot = "restarted"
        with seat.store._cv:
            seat.store._turns.clear()
            seat.store._alias.clear()
            seat.store._last.clear()
            seat.store._actions.clear()
        seat.store.add_turn(_req("second session prompt"))
        assert ip.wait("second session prompt", 20), ip.text()
        ip.send("again")
        time.sleep(0.3)
        ip.send("\r")
        end = time.time() + 10
        while time.time() < end and (seat.store.get(1) or {}).get("state") != "answered":
            time.sleep(0.1)
        second = seat.store.get(1)
        assert second is not None and second["reply"]["text"] == "again"
    finally:
        ip.close()
        seat.stop.set()
        srv.shutdown()
        srv.server_close()
