"""SQLite store: sessions, messages (+FTS5), usage, files."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DEFAULT_DB = Path(os.environ.get("TIX_DB", Path.home() / "code/transcript-index/data/tix.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(
  sid TEXT PRIMARY KEY,       -- '<service>:<native id>'
  service TEXT NOT NULL,      -- claude-code | codex | claude-ai | duet | duet-session | chatgpt | chatgpt-group | aider | zed
  vendor TEXT NOT NULL,       -- anthropic | openai | other
  source TEXT NOT NULL,       -- cc-jsonl | codex-rollout | agentsview | claudeai-export | chatgpt-export
  native_id TEXT,
  parent_sid TEXT,
  kind TEXT,                  -- interactive | subagent | exec | sdk | automated | web | channel | group
  host TEXT,
  cwd TEXT,
  title TEXT,
  started TEXT,
  ended TEXT,
  project TEXT,
  map_how TEXT,
  hint TEXT,                  -- source's own project label (agentsview), mapping fallback
  paths TEXT,                 -- JSON {path: count}, top touched paths (for project mapping)
  file TEXT,
  n_msgs INTEGER
);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY,
  sid TEXT NOT NULL,
  seq INTEGER NOT NULL,
  ts TEXT,
  role TEXT,                  -- user | assistant | tool | system | member
  kind TEXT,                  -- text | thinking | tool_use | tool_result | notice
  model TEXT,
  effort TEXT,
  text TEXT,
  owner INTEGER NOT NULL DEFAULT 0,   -- 1 = S's own typed words
  usage_key TEXT,
  UNIQUE(sid, seq)
);
CREATE INDEX IF NOT EXISTS messages_ts ON messages(ts);
CREATE INDEX IF NOT EXISTS messages_owner ON messages(owner, ts) WHERE owner = 1;
-- One row per billed model response. Token columns are normalized:
-- input = uncached input, cache_read, cache_write, output (output includes reasoning).
CREATE TABLE IF NOT EXISTS usage(
  usage_key TEXT PRIMARY KEY,
  sid TEXT NOT NULL,
  ts TEXT,
  model TEXT,
  effort TEXT,
  input INTEGER, cache_read INTEGER, cache_write INTEGER, output INTEGER, reasoning INTEGER
);
CREATE INDEX IF NOT EXISTS usage_ts ON usage(ts);
CREATE INDEX IF NOT EXISTS usage_sid ON usage(sid);
CREATE TABLE IF NOT EXISTS files(
  path TEXT PRIMARY KEY, size INTEGER, mtime REAL, source TEXT, ingested TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  text, content='messages', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
  INSERT INTO fts(fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
"""


def connect(path: Path | str = DEFAULT_DB, readonly: bool = False) -> sqlite3.Connection:
    path = Path(path)
    if readonly:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(path)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.executescript(SCHEMA)
    con.row_factory = sqlite3.Row
    return con


def drop_session(con: sqlite3.Connection, sid: str) -> None:
    con.execute("DELETE FROM messages WHERE sid=?", (sid,))
    con.execute("DELETE FROM usage WHERE sid=?", (sid,))
    con.execute("DELETE FROM sessions WHERE sid=?", (sid,))
