"""Accept one user-requested Firefox capture over Native Messaging."""

import datetime as dt
import json
import os
import re
import shlex
import shutil
import sqlite3
import struct
import sys
from contextlib import closing
from pathlib import Path
from typing import BinaryIO

from . import db
from .model import Msg, Session, write

EXTENSION_ID = "tix-chatgpt@hiina.space"
HOST_NAME = "tix_chatgpt"
MAX_BYTES = 16 * 1024 * 1024
CHAT_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)

# Firefox outlives this file between reloads. Keep ChatGPT's layout conventions
# here so the next click uses updated selectors without reinstalling the add-on.
CAPTURE_RULES = {
    "roots": '[data-thread-find-target="conversation"], [data-app-action-timeline-scroll], main',
    "streaming": '[data-testid="stop-button"], [data-testid="fruitjuice-stop-button"], '
    'form[data-chatgpt-composer] button[aria-label="Stop"], '
    '.result-streaming, [data-is-streaming="true"]',
    "turns": [
        {
            "role": "user",
            "selector": '[data-user-message-bubble="true"], '
            '[data-message-author-role="user"], [data-content-search-unit-key$=":user"], '
            '[data-chatgpt-search-unit-key$=":user"], article[data-turn="user"]',
            "body": '[data-user-message-bubble="true"], .whitespace-pre-wrap',
        },
        {
            "role": "assistant",
            "selector": '[data-markdown-text-style="assistant-message"], '
            '[data-message-author-role="assistant"], [data-content-search-unit-key$=":assistant"], '
            '[data-chatgpt-search-unit-key$=":assistant"], article[data-turn="assistant"]',
            "body": '[data-markdown-text-style="assistant-message"], .markdown',
        },
    ],
}


def read_request(stream: BinaryIO) -> dict:
    header = stream.read(4)
    if len(header) != 4:
        raise ValueError("Missing capture size.")
    size = struct.unpack("=I", header)[0]
    if not 0 < size <= MAX_BYTES:
        raise ValueError("Capture exceeds the 16 MiB limit.")
    payload = stream.read(size)
    if len(payload) != size:
        raise ValueError("Incomplete capture.")
    data = json.loads(payload)
    if not isinstance(data, dict) or data.get("version") not in (1, 2):
        raise ValueError("Unsupported capture format.")
    return data


def parse_capture(data: dict) -> Session:
    chat_id, title, messages = (data.get(key) for key in ("id", "title", "messages"))
    if not isinstance(chat_id, str) or not CHAT_ID.fullmatch(chat_id):
        raise ValueError("Invalid ChatGPT conversation ID.")
    if not isinstance(title, str) or not isinstance(messages, list):
        raise ValueError("Invalid conversation title or messages.")

    # Browser text is a separate snapshot keyed by the same native ID as the ZIP
    # so a partial DOM capture can never replace a structured export.
    chat_id = chat_id.lower()
    title = title.strip().removesuffix(" | ChatGPT")
    session = Session(
        sid=f"chatgpt-browser:{chat_id}",
        service="chatgpt",
        vendor="openai",
        source="chatgpt-browser",
        native_id=chat_id,
        kind="web",
        title=title if title != "ChatGPT" else None,
    )
    captured_at = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S")
    for message in messages:
        if not isinstance(message, dict):
            raise ValueError("Invalid message.")
        role, text = message.get("role"), message.get("text")
        if role not in ("user", "assistant") or not isinstance(text, str):
            raise ValueError("Invalid message role or text.")
        session.add(Msg(captured_at, role, "text", text, owner=role == "user"))
    if not any(message.owner for message in session.msgs):
        raise ValueError("The snapshot has no user turns.")
    return session


def capture_evidence(data: dict, session: Session) -> tuple[str, str] | None:
    if data["version"] == 1:
        return None
    coverage = data.get("coverage")
    if coverage not in ("swept", "visible-only"):
        raise ValueError("Invalid capture coverage.")
    ids = []
    seen = set()
    for message in data["messages"]:
        if not message["text"].strip():
            continue
        native_id = message.get("id")
        if native_id is not None and (
            not isinstance(native_id, str) or not native_id or len(native_id) > 256
        ):
            raise ValueError("Invalid capture turn identifier.")
        key = (message["role"], native_id)
        if coverage == "swept" and (native_id is None or key in seen):
            raise ValueError("The scan has missing or duplicate turn identifiers.")
        seen.add(key)
        ids.append(native_id)
    if len(ids) != len(session.msgs):
        raise ValueError("Capture evidence does not match the saved turns.")
    return coverage, json.dumps(ids)


def store_capture(con: sqlite3.Connection, data: dict, session: Session) -> dict:
    evidence = capture_evidence(data, session)
    con.execute(
        """CREATE TABLE IF NOT EXISTS chatgpt_browser_captures(
               sid TEXT PRIMARY KEY, coverage TEXT NOT NULL, message_ids TEXT NOT NULL
           )"""
    )
    previous = con.execute(
        "SELECT role, text FROM messages WHERE sid=? ORDER BY seq", (session.sid,)
    ).fetchall()
    current = [(msg.role, msg.text) for msg in session.msgs]
    prior = con.execute(
        "SELECT coverage FROM chatgpt_browser_captures WHERE sid=?", (session.sid,)
    ).fetchone()
    unchanged = [tuple(row) for row in previous] == current
    if not unchanged and (
        len(previous) > len(current)
        or (prior and prior[0] == "swept" and (not evidence or evidence[0] != "swept"))
    ):
        return {"ok": True, "messages": len(previous), "kept": True}

    if not unchanged:
        write(con, session)
        con.execute("DELETE FROM chatgpt_browser_captures WHERE sid=?", (session.sid,))
    if evidence and (not unchanged or not prior or prior[0] != "swept" or evidence[0] == "swept"):
        con.execute(
            "INSERT OR REPLACE INTO chatgpt_browser_captures VALUES (?,?,?)",
            (session.sid, *evidence),
        )
    return {"ok": True, "messages": len(session.msgs)}


def serve(path: str | Path, input_stream: BinaryIO, output_stream: BinaryIO) -> None:
    try:
        request = read_request(input_stream)
        if request.get("action") == "capture_rules":
            result = {"ok": True, "rules": CAPTURE_RULES}
        else:
            session = parse_capture(request)
            with closing(db.connect(path)) as con, con:
                con.execute("BEGIN IMMEDIATE")
                result = store_capture(con, request, session)
    except ValueError, RecursionError:
        result = {"ok": False, "error": "Firefox sent an invalid or oversized capture."}
    except OSError, sqlite3.Error:
        result = {
            "ok": False,
            "error": "Could not write the tix database. Check its path and try again.",
        }
    encoded = json.dumps(result).encode()
    output_stream.write(struct.pack("=I", len(encoded)) + encoded)
    output_stream.flush()


def main() -> None:
    os.umask(0o077)
    if sys.argv[1:] == ["--install"]:
        install(Path.home() / ".mozilla" / "native-messaging-hosts")
        return
    serve(db.DEFAULT_DB, sys.stdin.buffer, sys.stdout.buffer)


def install(directory: Path) -> None:
    uv = shutil.which("uv")
    if not uv:
        raise SystemExit("uv is required to run the Firefox helper.")
    root = Path(__file__).resolve().parent.parent
    directory.mkdir(parents=True, exist_ok=True)
    launcher = directory / HOST_NAME
    command = [
        uv,
        "--directory",
        str(root),
        "run",
        "--offline",
        "--no-sync",
        "-m",
        "tix.chatgpt_browser",
    ]
    launcher.write_text("#!/bin/sh\nexec " + shlex.join(command) + "\n", encoding="utf-8")
    launcher.chmod(0o700)
    manifest = directory / f"{HOST_NAME}.json"
    manifest.write_text(
        json.dumps(
            {
                "name": HOST_NAME,
                "description": "Save ChatGPT conversations to tix locally",
                "path": str(launcher),
                "type": "stdio",
                "allowed_extensions": [EXTENSION_ID],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"Registered Firefox native host at {manifest}")


if __name__ == "__main__":
    main()
