import json
import os
import struct
import subprocess
import sys

from tix import db
from tix.model import Msg, Session, write

CID = "00000000-0000-4000-8000-000000000001"


def native_save(database, payload):
    body = json.dumps(payload).encode()
    reply = subprocess.run(
        [sys.executable, "-m", "tix.chatgpt_browser"],
        env={**os.environ, "TIX_DB": str(database)},
        input=struct.pack("=I", len(body)) + body,
        capture_output=True,
        check=True,
    ).stdout
    assert struct.unpack("=I", reply[:4])[0] == len(reply[4:])
    return json.loads(reply[4:])


def search(database, phrase, *options):
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "tix.cli",
            "--db",
            str(database),
            "search",
            phrase,
            "--service",
            "chatgpt",
            *options,
        ],
        capture_output=True,
        check=True,
        text=True,
    ).stdout


def test_browser_snapshot_visible_in_tix_and_preserves_export(tmp_path):
    database = tmp_path / "test.db"
    with db.connect(database) as con:
        exported = Session(f"chatgpt:{CID}", "chatgpt", "openai", "chatgpt-export", CID, "web")
        exported.add(Msg(None, "assistant", "text", "original export evidence"))
        write(con, exported)

    payload = {
        "version": 1,
        "id": CID,
        "title": "Fixture",
        "messages": [
            {"role": "user", "text": "my distinctive question"},
            {
                "role": "assistant",
                "text": "a" * 21000 + "\noriginal reply tail\n\nLinks:\n"
                "- Paper — https://example.org/unique-citation-destination",
            },
        ],
    }
    assert native_save(database, payload) == {"ok": True, "messages": 2}
    assert "1 sessions match" in search(database, "original reply tail")
    assert "1 sessions match" in search(database, "unique citation destination")
    assert "1 sessions match" in search(database, "my distinctive question", "--owner")
    assert "0 sessions match" in search(database, "original reply tail", "--owner")

    payload["messages"][1]["text"] = "changed reply tail"
    assert native_save(database, payload)["ok"]
    assert native_save(database, payload)["ok"]
    assert "1 sessions match" in search(database, "changed reply tail")
    assert "0 sessions match" in search(database, "original reply tail")

    payload["id"] = "../other"
    assert native_save(database, payload)["ok"] is False
    assert "1 sessions match" in search(database, "original export evidence")
    with db.connect(database, readonly=True) as con:
        assert con.execute("SELECT count(*) FROM sessions").fetchone()[0] == 2


def test_capture_rules_request_does_not_open_the_database(tmp_path):
    database = tmp_path / "test.db"
    reply = native_save(database, {"version": 1, "action": "capture_rules"})
    assert reply["ok"]
    assert {rule["role"] for rule in reply["rules"]["turns"]} == {"user", "assistant"}
    assert not database.exists()


def test_native_host_retains_sweep_ids_and_keeps_more_complete_snapshot(tmp_path):
    database = tmp_path / "test.db"
    messages = [
        {"id": "turn-one", "role": "user", "text": "original question"},
        {"id": "turn-two", "role": "assistant", "text": "answer before retry"},
    ]
    payload = {
        "version": 2,
        "id": CID,
        "title": "Sweep",
        "coverage": "swept",
        "messages": messages,
    }
    assert native_save(database, payload) == {"ok": True, "messages": 2}
    partial = {
        **payload,
        "coverage": "visible-only",
        "messages": [
            {"id": None, "role": "user", "text": "partial question"},
            {"id": None, "role": "assistant", "text": "partial answer"},
        ],
    }
    assert native_save(database, partial) == {"ok": True, "messages": 2, "kept": True}
    assert native_save(database, {**payload, "messages": messages[:1]})["kept"]
    assert not native_save(database, {**payload, "messages": partial["messages"]})["ok"]

    messages[1].update(id="turn-three", text="regenerated answer after retry")
    assert native_save(database, payload)["ok"]
    assert "1 sessions match" in search(database, "regenerated answer after retry")
    assert "0 sessions match" in search(database, "partial answer")
    with db.connect(database, readonly=True) as con:
        capture = con.execute(
            "SELECT coverage,message_ids FROM chatgpt_browser_captures"
        ).fetchone()
        assert capture["coverage"] == "swept"
        assert json.loads(capture["message_ids"]) == ["turn-one", "turn-three"]
