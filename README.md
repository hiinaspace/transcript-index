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
uv run tix util --days 7 --min-wall 5            # where each thread's wall time went
uv run tix util --by project --days 30 --json
uv run tix ingest --respan                       # re-parse live logs to backfill spans
uv run tix states --rebuild [--days N]          # materialize the per-thread state partition
uv run tix serve [--host 127.0.0.1] [--port 8765]   # zoomable live Gantt in the browser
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

## Time accounting (`tix util`)

The `spans` table holds timed intervals per thread (a session or a subagent session), written by
the parsers from raw records: `inference` (trigger to the last block of a response), `tool` (tool_use to
its tool_result, paired by tool id; Agent calls carry the child session in `ref`), `background` (async
launch to its notification, flagged `open` when none appears) and `wait` (end of turn to what started
the next one, named as in `wake.py`). Stores ingested before spans existed get them via
`tix ingest --respan`.

`tix util` classifies every instant of a thread into exactly one state at query time, by priority:
inference, tool (or `subagent` for a synchronous Agent call), `wait_background` (a background job is
open and a notification ended the wait), waiting on S (split at `--long-wait`, default 30 min: longer
means parked), other waits, and `gap` (unexplained harness time). Buckets sum to the thread's wall
time. A parent's subagent time is not charged with the child's work; the `tree-inf-min` column adds the
inference of a whole tree in agent-minutes, which can exceed wall time. `util%` is
inference / (inference + tool + subagent + wait_background).

Limits: Claude Code records no permission-prompt waits, so they sit inside the tool span. Codex has
no background-job or child-link records, so only inference, tools (by `call_id`) and waits exist
there; `wait_agent` counts as waiting on a subagent.

### Interval export (`tix util --intervals OUT.json`)

One JSON document with every selected thread's exclusive partition, for Gantt renderers:

```
{"window": {"since": ISO, "until": ISO, "since_epoch": s, "until_epoch": s, "long_wait_s": 1800},
 "threads": [{"sid", "parent", "root", "kind", "service", "project", "title",
              "t0": epoch_s, "t1": epoch_s,
              "intervals": [[t0_epoch_s, t1_epoch_s, state, name], ...]}]}
```

- Threads are sorted by `(root, t0)`; `parent` and `root` are session ids, `parent` is null for a root
  (a subagent whose parent is outside the selection is still tagged with its real parent sid).
- Intervals tile `[t0, t1]` exactly (contiguous, no overlaps), clipped to the window, in epoch seconds
  (ms precision). Consecutive intervals with the same state and name are merged.
- `state` is one of `inference` (name = model), `tool` (tool name), `subagent` (a synchronous Agent
  call), `wait_background` (wait name), `wait_s` (waiting on S; every length, split it with
  `long_wait_s` yourself if wanted), `wait_other`, `harness` (name = what preceded it), `gap`.
- `title` is included; the file stays on this machine.

### Planning Gantt (`tix util --gantt OUT.html`)

One self-contained HTML file (no external requests), same window and filter flags as the other
outputs, built for a 1440-wide desktop. Top, sticky: threads per state over the week (model, tools,
background, waiting on S under `--long-wait`) with a thin "parked on S" band under it. Below: one
block per vault project, sorted by wall hours, `(no project)` last; one row per root session, drawn
on a time axis that collapses stretches of 3 h or more with no active thread (hatched, labelled with
their real length). Times are America/Denver. Click a row with subagents (`▸`) to expand one row per
subagent; hover a bar for title, state, name, start and duration. Roots with under 2 min of own
active time and no subagents merge into "N brief sessions". `#expand=first` in the URL opens the
first expandable row.

Hours, everywhere on the page: active = inference, tool, background wait. **Wall hours** (next to
the project name) is the union of the project's threads in those states; **agent-hours** (hover) is
the sum over threads. Waiting on S, parked time, and waiting on a subagent never count.

## Live viewer (`tix serve`)

`uv run tix serve [--vault DIR]` serves a local page (default http://127.0.0.1:8765/) over the `states`
table. It opens on the last 7 days. The server picks one of three levels of detail from seconds per
pixel (coarse at 1200 s/px or more, fine under 60 s/px, medium between); the page shows the level and
a pin control (`auto`, `coarse`, `medium`, `fine`).

- coarse: rooms (collapsible headers with summed hours), then one bar row per project with its hours.
  Bars are mean active threads in four intensity steps. Projects in no room go under "(other)",
  sessions with no project under "(no project)".
- medium: project headers over one row per root session, binned.
- fine: raw states, and a click on a row with subagents expands them.

Rooms come from `<vault>/desk/rooms/<slug>.md` frontmatter (`title`, `order`, `projects: [a, b]`;
a small built-in parser, flow lists only). The vault is `--vault`, else `$TIX_VAULT`, else `~/org`;
without one there is a single "(all)" room.

Controls: the wheel over the rows scrolls the page. The overview strip in the header shows the whole
indexed range with a window rectangle: wheel zooms about the cursor, drag the window to pan, drag its
edges to resize, click elsewhere to jump. Wheel on the time axis zooms too. Left/right pan, +/- zoom.
Dragging on the rows selects a time range (shaded, with its duration); the bar that appears offers
zoom to selection, sort by activity in the selection (wall hours or agent-hours, computed by the server
for exactly that range) and clear (Esc). 1d/7d/30d/90d/all set the window. The filter box takes a
project name (exact match, from the list) or free text (every word must appear in a message, same FTS
index as `tix search`, or the phrase in a title), plus `svc:codex`. The view lives in the URL hash:
`#t0=EPOCH&t1=EPOCH&f=TEXT&lod=coarse|medium|fine&s0=EPOCH&s1=EPOCH&sort=wall|agent&x=SID,SID&c=ROOM,..`
(`#range=7d|30d|all` also works). Times are America/Denver; there is no idle-collapsing axis.
`tests/perfdb.py` builds a synthetic index and `node tests/js/perf.js` (Playwright) measures draw time
per frame and response sizes against it.
The page loads nothing from the network and vendors no library. There is no authentication and the
page shows session titles. To stop DNS-rebinding pages from reading the index through a browser, every
request (page and API) must carry a `Host` header naming `localhost`, `127.0.0.1`, `[::1]`, the
`--host` address, or a name given with the repeatable `--allow-host NAME` (port ignored, case
ignored); anything else gets 403. Serving other machines on a LAN therefore needs
`--host 0.0.0.0 --allow-host viewer.example` (or its address), and only on a trusted LAN.

### The `states` table

`states(sid, t0, t1, state, name, wlen)`, epoch seconds, indexed on `t0`, `t1` and `(sid, t0)`. It is
the exclusive partition `tix util` computes, per thread, over the session's whole lifetime, `gap`
included. `state` is inference, tool, subagent, wait_background, wait_s, wait_other, harness or gap.
Waiting on S is one state, `wait_s`, with `wlen` the full length of that wait, so short/long is a
query-time split (`wlen > 1800` is parked). It is rewritten per session whenever the session's spans
are (ingest), and `tix states --rebuild [--days N]` backfills it. Rollups are plain SQL:

```
-- hours per state per day, parked split at 30 minutes
SELECT date(t0, 'unixepoch', '-7 hours') AS day,
       CASE WHEN state = 'wait_s' AND wlen > 1800 THEN 'park' ELSE state END AS k,
       round(sum(t1 - t0) / 3600.0, 1) AS hours
FROM states WHERE state != 'gap' GROUP BY day, k;
```

(A state crossing midnight is counted on its start day there; the server clips to bins exactly.)
A differential test checks that SQL bins over `states` sum to `util.partition` + `buckets`.

### Endpoints

All GET, JSON, read-only; parameters are validated and bound, nothing takes SQL. Bad input gives 400
`{"error": ...}`; unexpected failures give 500 `{"error": "internal error"}` with details on the
server's stderr only. Filters on all three: `project=` (root session's project, `(no project)` for
none), `service=` (comma list), `q=`; `long=` minutes (default 30) sets the parked split.

- `/api/meta`: `{min, max, projects, services, tz, rooms, lod}`.
- `/api/bins?t0&t1&n`: `n` equal bins (1..2000) of `[t0, t1]`. `series[state][i]` is the mean number
  of threads in that state in bin i (states: inference, tool, subagent, wait_background, wait_s, park,
  wait_other, harness; all-zero series omitted); `tokens` has uncached `input`, `cache_read`,
  `cache_write` and `output` summed from `usage` per bin. Sum of a series times the bin width is
  thread-seconds, identical for any `n` (values are full precision). Token totals are resolved
  against sessions with usage, so imported sessions without spans still count under a filter.
- `/api/rows?t0&t1&width[&v0&v1&day&max_rows]`: project groups (wall = union of active time, agent = sum;
  active means inference, tool, wait_background, as in `tix util --gantt`) with one row per root session,
  `{sid, title, svc, kind, wall, agent, nsub, iv, sub}`. `iv` rectangles are `[a, b, state index(, name)]`,
  seconds relative to the response's `t0`; `sub` is a strip of how many subagents are active per column.
  Sessions with under 2 min of own active time and no subagents, and roots beyond the row limit
  (30 per project, `max_rows` total, default 120), merge into one `agg` row per project; at most 100
  projects are returned (`more_projects` counts the rest). `[t0, t1]` is the drawn range and `[v0, v1]`
  (default the same) the visible window: which sessions get rows, hours, `threads` and the row budget
  are all for the visible window, the padding only supplies rectangles. `s0&s1` (a selection) adds `sw` and `sa`
  (wall and agent seconds clipped to it, whole session tree) to rows, projects and rooms; `lod=` pins
  a level and the response says which one it used in `level`. `mode` is `raw` (true states, when at most 3000 and under 30 s per
  pixel) or `cols` (one dominant state per column); each row carries its own `cs` (column width in s,
  null for raw) so tooltips can say what was sampled. The ceiling of 6000 rectangles always holds: the
  server coarsens columns, then shows fewer rows, then coarsens again.
- `/api/children?roots=SID,SID&t0&t1&width[&v0&v1&day]`: subagent rows of up to 50 roots, fetched on
  expand (at most 400 children, `truncated` says when more exist); same visible-window and `ld` rules.

Responses are gzip-compressed when the client allows it and cached by (query, db file stamp).
Not done: a "hide idle" axis.

### Perfetto trace (`tix util --trace OUT.json`)

A Chrome Trace Event file (open it at ui.perfetto.dev), meant for one session tree
(`--session PREFIX`); it refuses above `--trace-max-events` (300000). Raw spans, not the partition:
`ts`/`dur` in microseconds from the start of the selection, one `pid` per root session, per thread a main
lane (inference slices named by model, tool slices by tool name, waits in cats `wait_s`,
`wait_background`, `wait_other`) plus `<thread> ∥2`, `∥3`... lanes where slices overlap, and
`<thread> bg` lanes for background jobs. Flow arrows link an Agent/Task call to the child's lane, and a
`C` counter per root plots threads in `inference` and in a tool. Args carry span details, never text.
