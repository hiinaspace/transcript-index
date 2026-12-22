"""SQLite store: sessions, messages (+FTS5), usage, files."""

from __future__ import annotations

import os
import secrets
import sqlite3
from pathlib import Path

DEFAULT_DB = Path(os.environ.get("TIX_DB", Path.home() / "code/transcript-index/data/tix.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(
  sid TEXT PRIMARY KEY,       -- '<service>:<native id>'
  service TEXT NOT NULL,      -- claude-code | codex | antigravity | antigravity-cli | claude-ai | duet | duet-session | chatgpt | chatgpt-group | aider | zed
  vendor TEXT NOT NULL,       -- anthropic | openai | google | other
  source TEXT NOT NULL,       -- cc-jsonl | codex-rollout | agy-brain | agentsview | claudeai-export | chatgpt-export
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
  input INTEGER, cache_read INTEGER, cache_write INTEGER, output INTEGER, reasoning INTEGER,
  turn_kind TEXT,             -- Claude Code: what started the turn (see wake.py); subagent calls = 'subagent'
  turn INTEGER                -- turn index within the session
);
-- Timed intervals per thread (a session or a subagent session), written at parse time.
-- kind: inference | tool | background | wait. t0/t1 use the same ISO format as messages.ts.
-- Sessions ingested before this table existed have no spans until re-parsed (tix ingest --respan).
CREATE TABLE IF NOT EXISTS spans(
  sid TEXT NOT NULL,
  t0 TEXT NOT NULL,
  t1 TEXT NOT NULL,
  kind TEXT NOT NULL,
  name TEXT,                  -- model | tool name | what ended the wait (wake.turn_kind)
  ref TEXT,                   -- child session sid for Agent calls
  detail TEXT                 -- small JSON: bg, unpaired, open, task ids
);
CREATE INDEX IF NOT EXISTS spans_sid ON spans(sid, t0);
CREATE INDEX IF NOT EXISTS spans_t0 ON spans(t0);
-- The exclusive partition of each thread's lifetime (see tix/states.py), epoch seconds.
-- wait_s is one state; wlen is the full length of the wait, so short/long is a query-time split.
CREATE TABLE IF NOT EXISTS states(
  sid TEXT NOT NULL, t0 REAL NOT NULL, t1 REAL NOT NULL,
  state TEXT NOT NULL, name TEXT, wlen REAL
);
CREATE INDEX IF NOT EXISTS states_t0 ON states(t0);
CREATE INDEX IF NOT EXISTS states_t1 ON states(t1);
CREATE INDEX IF NOT EXISTS states_sid ON states(sid, t0);
CREATE TABLE IF NOT EXISTS quota(
  at TEXT PRIMARY KEY,        -- reading time (UTC iso)
  week_all REAL, week_fable REAL,   -- % of weekly bars
  resets TEXT,                -- bar reset as the UI reported it
  week_start TEXT,            -- derived: resets - 7d (UTC iso)
  codex_week REAL, codex_5h REAL,
  raw TEXT
);
CREATE INDEX IF NOT EXISTS usage_ts ON usage(ts);
CREATE INDEX IF NOT EXISTS usage_sid ON usage(sid);
CREATE TABLE IF NOT EXISTS files(
  path TEXT PRIMARY KEY, size INTEGER, mtime REAL, source TEXT, ingested TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  text, content='messages', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
-- For tix/sync.py. changes: a session gets a new, higher n whenever its row changes.
-- peers: on a server, the highest n applied from each source index.
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS peers(source TEXT PRIMARY KEY, n INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS changes(n INTEGER PRIMARY KEY AUTOINCREMENT, sid TEXT UNIQUE NOT NULL);
CREATE TRIGGER IF NOT EXISTS sessions_ai AFTER INSERT ON sessions BEGIN
  DELETE FROM changes WHERE sid = new.sid;
  INSERT INTO changes(sid) VALUES (new.sid);
END;
CREATE TRIGGER IF NOT EXISTS sessions_ad AFTER DELETE ON sessions BEGIN
  DELETE FROM changes WHERE sid = old.sid;
  INSERT INTO changes(sid) VALUES (old.sid);
END;
CREATE TRIGGER IF NOT EXISTS sessions_au AFTER UPDATE ON sessions
WHEN (new.project, new.map_how, new.host, new.title, new.kind, new.file)
  IS NOT (old.project, old.map_how, old.host, old.title, old.kind, old.file) BEGIN
  DELETE FROM changes WHERE sid = new.sid;
  INSERT INTO changes(sid) VALUES (new.sid);
END;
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
        cols = {r[1] for r in con.execute("PRAGMA table_info(usage)")}
        for c, t in (("turn_kind", "TEXT"), ("turn", "INTEGER")):
            if c not in cols:
                con.execute(f"ALTER TABLE usage ADD COLUMN {c} {t}")
        if con.execute("SELECT 1 FROM meta WHERE key='source_id'").fetchone() is None:
            # First open with change tracking: everything already stored counts as changed.
            with con:
                con.execute("INSERT INTO meta VALUES ('source_id', ?)", (secrets.token_hex(8),))
                con.execute("INSERT OR IGNORE INTO changes(sid) SELECT sid FROM sessions")
    con.row_factory = sqlite3.Row
    return con


def touch(con: sqlite3.Connection, sid: str) -> None:
    """Mark a session changed when only its messages were edited."""
    con.execute("DELETE FROM changes WHERE sid=?", (sid,))
    con.execute("INSERT INTO changes(sid) VALUES (?)", (sid,))


def drop_session(con: sqlite3.Connection, sid: str) -> None:
    con.execute("DELETE FROM messages WHERE sid=?", (sid,))
    con.execute("DELETE FROM usage WHERE sid=?", (sid,))
    con.execute("DELETE FROM spans WHERE sid=?", (sid,))
    con.execute("DELETE FROM states WHERE sid=?", (sid,))
    con.execute("DELETE FROM sessions WHERE sid=?", (sid,))
