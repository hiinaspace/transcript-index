# transcript-index

A private index of S's AI conversations on one host, kept in one SQLite file with FTS5 search:
Claude Code, Codex CLI, claude.ai with Duet, ChatGPT, and the retired agentsview archive.
It is stdlib-only and needs Python 3.14+ (for `compression.zstd`).

**The data never leaves the host.** It lives in `data/` (gitignored):
`data/tix.db` holds the store, and `data/raw/` holds the unpacked exports and a read-only
copy of the agentsview DB. Export files are untrusted downloaded data. The code only
parses them as JSON and never executes anything from them.

## Use

```
uv run tix ingest                 # idempotent; re-parses only changed live logs
uv run tix usage                  # token spend by project and model, last 14 days
uv run tix usage --weekly --by service,model --since 2026-08-01
uv run tix search "self-matching pgrep"          # any of the words, bm25 order; --all for every word
uv run tix context SID SEQ                       # the exchange around a hit (SID and SEQ are printed per hit)
uv run tix search "self-matching pgrep" --exact  # exact phrase only
uv run tix search --project org-web --recent     # that project's newest sessions
uv run tix search "duckdb fts" --service chatgpt,codex --owner
uv run tix words --days 7 --project org-web      # S's own typed words
uv run tix stats
uv run tix sql "select ..."
```

## Sources

| source | what | sessions as |
|---|---|---|
| `~/.claude/projects/*/*.jsonl` and `*/subagents/*.jsonl` | Claude Code | `claude-code:<uuid>`, `claude-code:agent-<id>` (kind=subagent) |
| `~/.codex/sessions/**.jsonl[.zst]`, `archived_sessions/` | Codex CLI rollouts | `codex:<uuid>` (kind interactive / exec / subagent) |
| `data/raw/claudeai-*/…/conversations.json` | claude.ai chats, current branch only | `claude-ai:<uuid>` |
| `data/raw/claudeai-*/…/claude_code_cloud/` | Duet channel messages and agent session transcripts | `duet:<channel>`, `duet-session:<id>` |
| `data/raw/chatgpt-*/conversations-*.json`, `group_chats.json` | ChatGPT, walking `mapping` from `current_node` | `chatgpt:<id>`, `chatgpt-group:<id>` |
| `data/raw/agentsview/sessions.db` | agentsview archive (cc, May to Oct 2026) | only sessions that no primary source has |

## Idempotence

The two kinds of source refresh differently:
- **Live logs** are keyed by path, size and mtime. A changed file re-parses and replaces its whole session.
- **Exports are append-only.** A conversation is replaced only when the new copy has at least as many messages, so a lossy re-export never shrinks history. Older exports can sit beside newer ones in `data/raw/`.

The agentsview archive is applied last and fills only the gaps.

## Usage accounting

There is one `usage` row per billed model response:
- **Claude Code:** keyed `anthropic:<message.id>`. Claude Code writes one line per content block, all carrying the same usage; the key collapses them.
- **Codex:** keyed `openai:<response_id>` from `token_usage_record`. Older rollouts lack these records, so their usage comes from differencing cumulative `token_count` totals.

All token columns use one convention: `input` is uncached input, then `cache_read`, `cache_write` and `output` (output includes reasoning).

The claude.ai, Duet and ChatGPT exports carry no token counts. Prices are not stored yet; pricing at query time is planned for round 2.

## S's own words

A message counts as S's (`owner=1`) when it is one of these:
- a user-role text in an interactive Claude Code or Codex session that passes the `typed()` filter, which rejects injected context, agent briefs and harness notices;
- a message he queued mid-turn;
- an AskUserQuestion answer;
- a claude.ai human turn, a ChatGPT user turn, or a Duet message he authored.

Some text never counts. ChatGPT group chats label every message `user`, so authorship there is unknown. Subagent, exec and sdk sessions are driven by other agents.

## Project mapping

`tix ingest` re-runs the mapping each time from `~/org/tools/activity.py`'s `Mapper`. It looks at the session's cwd and touched paths first, then the agentsview project label, then project names S mentions in his own messages.
