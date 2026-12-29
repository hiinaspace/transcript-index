# transcript-index

A local index of one person's AI conversations, kept in one SQLite file with FTS5 search:
Claude Code, Codex CLI, claude.ai (including Duet), ChatGPT, and an older agentsview archive.
It was written for its author's own machines, so "S" below means the person whose transcripts
these are, and some features (project mapping, rooms) expect a notes vault laid out like theirs.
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
uv run tix leaks                                 # secrets that reached a transcript and still need rotating
uv run tix slow --days 7                          # slow or slowing tests and builds, long waits
uv run tix states --rebuild [--days N]          # materialize the per-thread state partition
uv run tix serve [--host 127.0.0.1] [--port 8765]   # zoomable live Gantt in the browser
uv run tix stats
uv run tix sql "select ..."
```

`tix` can also go on PATH: `./deploy` nix-builds main of the repo named by
`git config tix.deploy-repo` into `~/.local/state/tix/current` and links `~/.local/bin/tix`
to it (`./deploy --check` shows the pinned rev). Use `uv run tix` in the checkout while changing tix itself.

### One index, several hosts

When the agent logs of several machines meet on one host by Syncthing, index them there and
pull read-only copies elsewhere:

- On the main host, run `tix ingest --quick --workers 1` hourly (a user timer). Only changed
  files are re-parsed. `TIX_HOME_ALIASES` names the other hosts' home directories so their
  paths map to projects like this host's.
- `host` comes from Syncthing, not from where the file sits: `tix/hosts.py` asks the local
  Syncthing REST API for the file's version vector, and the device with the lowest counter
  made it. Devices reached only through a relay peer get names from `~/.config/tix/devices`
  (`SHORTID name` per line). `tix hosts` backfills existing sessions.
- Without a shared folder, `tix collect` brings the logs over ssh instead: list the hosts in
  `~/.config/tix/collect` (`HOST [SSH-DESTINATION]` per line) and set `TIX_LOGS` to a folder. Each
  host gets its own folder there, which is also its `host` label, and nothing in it is ever deleted.
  Coming from Syncthing: `tix collect --seed` links what is already here into place, `--check`
  compares the two, and `--adopt` repoints the index so nothing is parsed twice. Ingest reads the
  folders once `TIX_LOGS` is in its environment too.
- After moving an index to a host whose home differs, `tix rehome OLD NEW` rewrites stored
  paths so unchanged files aren't parsed again (Syncthing keeps mtimes).
- Elsewhere, `./pull` copies the main index page by page with `sqlite3_rsync` from
  `git config tix.pull-from` (`HOST:/path/to/tix.db`); `./deploy` installs `sqlite3_rsync`
  on both ends. Never ingest into a pulled copy.

## Seat: be the model for a terminal agent harness (`tix seat`)

A debugger-from-the-inside for coding-agent harnesses. The harness (first target: pi, the minimal
terminal agent, `@mariozechner/pi-coding-agent`, tested with 0.73.1) is pointed at a fake model
served by `tix`. Each time it calls "the model", the full request shows up on a web page (system
prompt, tool definitions, message history, sampling params, sizes, and what is new since the last
request). You write the reply, text and/or tool calls, and it streams back; the harness runs the
tools and calls again. No LLM, no API key.

```
# once, anywhere outside this repo (third-party code; not vendored here):
npm install @mariozechner/pi-coding-agent@0.73.1     # then use node_modules/.bin/pi

uv run tix seat serve                  # page at http://127.0.0.1:8791/
uv run tix seat pi-config              # writes an isolated config dir, prints the pi command
# run the printed command in another terminal, in a scratch directory:
#   PI_CODING_AGENT_DIR=/tmp/tix-seat-pi-<uid> PI_OFFLINE=1 ... pi --provider seat --model seat
```

`pi-config` writes only `models.json` and `settings.json` into its own directory (default a private
dir under the system temp dir) and the command sets `PI_CODING_AGENT_DIR` to it, so `~/.pi` is never
read or changed. Pi speaks OpenAI chat-completions to the fake model (`/v1/chat/completions`, SSE).

**What leaves the machine: nothing.** The server binds to 127.0.0.1 and refuses other Host names and
foreign Origins. The only credential is a dummy key, and the page shows it redacted. Pi is run with
update checks and telemetry off (`PI_OFFLINE=1`).

Things to try as the model:
1. Answer with plain text, "done": pi prints it and waits for your next prompt.
2. Call `read` on a file (the "read file" button): the next request carries the call and its result.
3. Call `bash` with `ls`: compare the result block with what the terminal shows.
4. Add two tool calls in one reply: pi runs both, the next request has two paired results.
5. Switch a call to Raw JSON and break it (drop a brace) or call a tool name that does not exist: see what pi repairs, rejects or reports back.
6. Send an empty reply, or pick "fail: HTTP 429" under Finish: watch pi's error handling.

Scripted, no human (used by the tests): `uv run tix seat serve --script replies.json`, a JSON list of
`{"text": ..., "tool_calls": [{"name": ..., "arguments": {...}}]}` answered in order. The loop test
against real pi runs when `TIX_SEAT_PI=/path/to/pi` is set and is skipped otherwise.

### Codex CLI as the harness

Same page, same turn store, a second wire adapter (`tix/seat/wire_responses.py`, OpenAI Responses
API, `POST /v1/responses`). Tested with `codex-cli 0.171.0`.

```
uv run tix seat serve
uv run tix seat codex-config           # writes a CODEX_HOME with only the seat provider; prints:
#   CODEX_HOME=<dir> SEAT_API_KEY=seat-dummy-key codex                       (interactive)
#   CODEX_HOME=<dir> SEAT_API_KEY=seat-dummy-key codex exec --skip-git-repo-check "..." </dev/null
```

The config has no `auth.json`, so the real login is never used and `~/.codex` is never read. It
disables update checks, analytics and feedback and leaves sandbox and approval at Codex's defaults
(read-only in `exec`; pass `-s workspace-write` yourself if you want it to apply patches). The model
slug is `gpt-5.5` only because Codex ships tool metadata for it (freeform `apply_patch`, tool
search); the name is not sent anywhere. Codex needs an unrelated terminal stdin for `exec`, hence
`</dev/null`. The page shows every input item and tool type Codex sends, unknown ones as raw JSON,
and the composer can emit text, reasoning-summary items, function calls (schema form), freeform
calls (a patch in a text area), and several calls at once. When requests come from more than one
thread, the turn list gets a thread filter and "what is new" is computed within a thread.

Threads: Codex keeps one thread id (`thread-id` header, `client_metadata.thread_id`, `prompt_cache_key`)
for a whole conversation, across user turns, resumes (`codex exec resume`) and compaction; what changes
per user turn is the turn id, root turn id, turn-metadata header and `history_initialization`. Title
generation is its own thread (own id, `thread_source: thread_title`), `/new` starts a new one. The seat
keys on the thread id, and as a fallback a request with an id it has not seen joins an existing thread
when it has the same agent and thread source, the same system text and extends that thread's latest
request (its messages are a prefix of this one's). Subagents (different agent name) and side requests
stay separate. Caveat: a forked conversation that continues the parent's exact history merges.

The loop test against real Codex runs when `TIX_SEAT_CODEX=/path/to/codex` is set.

### Pass-through: let a real model answer, with breakpoints

```
uv run tix seat serve --upstream http://MODEL-HOST:8080/v1 [--upstream-model NAME] [--upstream-key-env VAR] \
    [--break all|reply|tool|free] [--break-tool 'bash*'] [--upstream-timeout 600]
```

The upstream is any OpenAI-compatible chat-completions base (llama.cpp server, vLLM, ollama `/v1`). The key is
read from the named environment variable only; it is never written or shown. Every request still parks on the
page. Per turn: **Send to model**, **Edit request** (raw JSON of the chat body that will be sent, plus a
structured "Sent upstream" view next to "Received from harness" with a list of differences) and **Answer
myself**. The reply streams into the page, then is held: **Release** (unchanged or edited: text, tool-call names and
arguments), **Discard, answer myself**, or **Resend request**. Reasoning text (`reasoning_content`) is shown.
Upstream failures are held too (retry, edit, answer, or pass the error on). Break modes (page selector or flag):
`all` stops on every request and reply (default), `reply` on replies only, `tool` only when the reply has a tool
call (optionally matching a glob; bare text matches as a substring), `free` never stops and only records.

Wire mapping (upstream is chat-completions only): a chat-completions harness (pi) is forwarded verbatim except
`model` and the stream flags. For Responses (Codex): instructions and developer items become one system message
(later developer messages become user messages); function calls and outputs map to tool calls and `tool`
messages; a namespaced function is sent as `<namespace>__<name>`; a freeform tool such as `apply_patch` is sent
as a function with one string argument `input` (its grammar is appended to the description) and the call is
mapped back to a freeform call. Dropped and listed on the page: built-in tool types (web_search, tool_search...),
reasoning items (encrypted, no chat equivalent), other item types, image parts (placeholder text only) and
fields with no chat equivalent (store, include, prompt_cache_key, text, client_metadata). `max_output_tokens`
becomes `max_tokens`, `reasoning.effort` becomes `reasoning_effort`.

Keeping harnesses alive during a hold: the seat sends bytes every 5 s. For Codex they must be real SSE events (a
repeated `response.in_progress`); SSE comments do not reset Codex's stream idle timeout, and with comments only a
20 s idle timeout made Codex reconnect. The generated Codex config also sets `stream_idle_timeout_ms = 3600000`.
Pi needed nothing. Non-streaming harness requests cannot be kept alive. The reply is buffered and sent to the
harness when released (or at once in `free` mode), not token by token. `--script` and `--upstream` are exclusive.

### ip: the inverse pi (`dual/`, art)

`dual/ip.mjs` is a terminal program built from pi's own exported components (editor, message and
tool-call boxes) that sits in the harness's chair of the seat server. Run pi on the left, ip on the
right: the prompt you type in pi lands in ip as if a model had said it; you answer in ip with text
(`hello`), calls (`/read notes.txt`, `!wc -l notes.txt`, `/edit {"path":..,"edits":[..]}`), Enter queues,
ctrl+s (or Enter on an empty line) sends; pi runs the tools and the results appear in ip. `/system`,
`/tools`, `/raw` show the system prompt, tool definitions and last request JSON. Nothing is vendored;
loopback only; if the web page answers first, ip shows that reply instead.

```
cd dual && npm ci                      # pins pi 0.73.1; node_modules is gitignored and tagged CACHEDIR.TAG (postinstall)
uv run tix seat serve                  # terminal 0
node dual/ip.mjs                       # terminal 2 (right); --url=http://127.0.0.1:PORT or IP_URL
# terminal 1 (left): the pi command printed by `uv run tix seat pi-config`
```
Tests: `cd dual && npm test` (argument parsing); `tests/test_dual.py` is the pty smoke test, run with
`TIX_SEAT_PI=<pi> TIX_DUAL_NODE=$(which node)` (the escaping and seat-restart tests need only `TIX_DUAL_NODE`).
ip refuses a non-loopback `--url`/`IP_URL`, never follows redirects, and prints seat-provided text with
terminal control characters made visible.

## Live view (`tix live`)

A prototype "what are my agents doing right now" page fed by Claude Code hooks: per session and per
subagent, whether it is in inference, in a tool (which, how long), waiting on S, or idle, with a
30-minute strip per agent and a mascot: thinking, typing at a laptop while a tool runs, spinning on its chair once a tool passes the long threshold (a dizzier spin later, silly at the very-long one). Desk clutter around it (sticky notes, paper stacks, a whiteboard, teetering piles) shows how full the context window is, in five steps from 2%, 20%, 40%, 60% and 80%; a sharp drop (compaction) sweeps the desk clear. The tooltip on the mascot has the number. On the page only, a tool pose is held at least 0.6 s so quick tool/thinking alternation does not strobe; the chip and strip stay exact.
Stdlib only; nothing is written to disk unless `--record`. The daemon binds loopback by default and has no auth.

```
uv run tix live daemon                       # http://127.0.0.1:8766/  (--long-tool 60 --very-long-tool 600)
uv run tix live replay tests/live_sample.jsonl --speed 1   # synthetic demo; pair with a short-threshold daemon:
uv run tix live daemon --long-tool 8 --very-long-tool 25 --idle-after 20
# --context-limit TOKENS forces one window size; default is 200k, 1M for ids with [1m] or -1m, or once a count passes 200k
# page options (URL hash): #win=100 strip window in seconds, #sheet contact sheet of all mascot poses, #sheet&t=1.2 frozen at t
```

Enable for one session only (opt-in; no settings file is edited):

```
uv run tix live settings > /tmp/live-hooks.json     # fragment with this checkout's absolute hook path
claude --settings /tmp/live-hooks.json
```

The fragment runs the hook with the Python that generated it (`sys.executable`, shell-quoted), so regenerate it if you move the checkout or its venv. Remove it by exiting that session (or just not passing `--settings`); delete the fragment if you like.
`tix/live/hooks.example.json` is the same fragment with a placeholder path.
The forwarder (`tix/live/hook.py`, run as plain `python3`) sends a reduced event (event name, session and
agent ids, tool name and id, cwd, notification type, a Bash command label, duration) to the daemon with a
0.3 s timeout and always exits 0 with no output. `TIX_LIVE_URL` may be http or https (TLS is used for https); any other scheme sends nothing. Prompts, tool inputs and outputs, and assistant text are never
sent. On Stop, SubagentStop and PostToolUse only, the forwarder also reads the last 256 KB of the transcript (the subagent's own transcript for subagent events, none if the payload has none) and sends two things from the newest assistant record: the sum of input, cache-read and cache-creation tokens, and the model id if it is a plain id-shaped string. No transcript text leaves it. The Bash label is the program's basename (leading `NAME=value` words and `env` skipped), plus the next word only for git, uv, cargo, npm, pnpm, kubectl, docker, nix, systemctl, gh and tix; an unparsable command is `?`, and nothing else from the command line leaves the forwarder. Hook events used: SessionStart, UserPromptSubmit, PreToolUse,
PostToolUse, PostToolUseFailure, PostToolBatch, PermissionRequest, PermissionDenied, Notification,
SubagentStart, SubagentStop, Stop, StopFailure, SessionEnd.

LAN viewing: `--host 198.51.100.7` (a specific address) or `--host 0.0.0.0` is allowed, and the Host check then also
accepts that literal address (any IP literal for a wildcard bind) plus each `--allow-host NAME`; other Host names are
still refused (DNS-rebinding guard). A non-loopback bind exposes session ids, cwd basenames and tool labels to that
network, unauthenticated, and lets anyone there post events. Use it on a trusted LAN only.

### Isometric scene: rooms, machines and a simulated mode

`/iso` is one scene page beside the flat page (which is unchanged), with a two-state switch.
"rooms" (default) shows project rooms with desks and mascots, plus a machine room; an agent's use of a
box is a cable arcing overhead from its desk to the box. "machines" shows each box as a station; the
mascot sits at its home box and work sent elsewhere shows as a ghost with a crate. The switch, or the
`1`/`2` keys, changes layout in place (same event stream, cross-fade, each layout keeps its own view);
the choice is kept in the URL hash and localStorage. `/iso/a` and `/iso/b` still open rooms and
machines directly. Solid cable = running, dashed amber with an hourglass = waiting past the long-tool
threshold, grey = queued behind another job on the same GPU, red dotted = box not answering.

Zoom and pan: wheel zooms about the cursor (ctrl+wheel too), drag on empty floor pans, double-click or
click a room title or box label zooms to fit it, `+`/`-` zoom, `0` or the fit button shows everything.
Zoomed in shows more detail (full titles, project lists, numbers); far out hides the smallest labels.

With `--vault`, sessions whose project label equals the vault directory's name, or whose cwd is
inside it, go to a built-in "control room" (mission-control look, next to the machine room), unless a
room file lists that project explicitly.

```sh
# simulated, about 3 minutes at 1x, deterministic (seeded); then open http://127.0.0.1:8791/iso
uv run tix live daemon --port 8791 &
uv run tix live sim --port 8791 [--site FILE] [--scenario default] [--speed 4] [--loop] [--seed 7]

# real sessions
export TIX_LIVE_SITE=site.json            # hooks and tail derive the box id from it (optional TIX_LIVE_HOST names this machine)
uv run tix live daemon --site site.json --vault ~/org --prometheus http://prom.example:9090 [--prom-interval 10]
uv run tix live tail --site site.json     # or install the hooks as before
```

Without `--site` the scene still works: each unknown `host` gets a generic box. Without
`--prometheus` boxes show no load. `--prometheus` needs `--site`. `--vault` (as for `tix serve`) maps
a session's project label to a room via `tix/rooms.py`; unmapped projects go to "lobby" (vault sessions to the control room).

Site file (never commit a real one; `examples/site.example.json` is invented):

```json
{"boxes": [{"id": "gpu-box", "label": "GPU desktop", "kind": "gpu",
            "parent": null, "hosts": ["gpu-box.example"], "ssh": ["gpu-box", "gpu-*"],
            "patterns": ["^cc-job\\b"],
            "prom": {"selector": "instance=\"gpu-box.example:9100\"", "gpu_selector": "instance=\"gpu-box.example:9835\"",
                     "queries": {"cpu": "...{sel}...", "pods": "..."}}}]}
```

`kind` is laptop, server, gpu, cluster or node (a node needs `parent`: a cluster). `ssh` are fnmatch
aliases, `patterns` are regexes matched at the start of a command segment, `hosts` name the machine
events come from. Default queries use node_exporter (`node_cpu_seconds_total`,
`node_memory_MemAvailable_bytes`, `node_network_receive_bytes_total`, `up`) and `nvidia_smi_*`
(`{sel}` and `{gsel}` stand for the selectors in `queries` overrides). A cluster's CPU is the average
of its nodes unless a query is given; `pods` counts running job pods.

How use is derived: the forwarders look at each Bash command, split it into segments, skip wrappers
(`sudo`, `timeout`, `env`, `nohup`...), and match `ssh HOST`, `scp`/`rsync` `HOST:` operands, one level
of `bash -c "..."`, and the site patterns. Only the box id and the `host` name leave the forwarder,
never the command. A box is "in use" for the tool's duration and "waiting on" once past the long-tool
threshold. It cannot see: work started in the background and polled later, a command that hides the
host in a script or variable, use from a non-Bash tool, or what runs on a box outside an agent session.

### Watching sessions that are already running (`tix live tail`)

Hooks are read when a session starts, so a running session cannot be opted in. `tix live tail`
follows transcript files instead and feeds the daemon the same reduced events (no hooks, no
settings change):

```
uv run tix live tail [--url URL] [--root DIR ...] [--since MINUTES]   # default: last 30 min, ~/.claude/projects and ~/.codex/sessions
```

`--url` defaults to `TIX_LIVE_URL`, then loopback, so a tailer on one machine can feed a daemon on another.
It follows Claude Code transcripts (including `<session>/subagents/**/agent-*.jsonl`, shown as that session's
subagent lanes) and Codex rollouts. At start it reads the last 512 KB of each file modified within `--since`
to establish state and context size (a subagent that has already finished is skipped), then follows appended
lines: partial last lines wait for their newline, a truncated or replaced file starts over, a vanished one is dropped.
Files active in the last five minutes are stat-ed every 0.5 s, older ones every 5 s, and the directory tree is
scanned for new files every 15 s. If the daemon restarts, the tailer notices and resends current state.

What maps: a user prompt is a prompt submit; an assistant `tool_use` block is a tool start (Bash gets the same
label policy as the hooks, other tools just their name); a `tool_result` is a tool end (an error result is a
failure); an assistant record that ends its turn is a stop; "[Request interrupted" is a stop too (a case the hooks
miss); usage becomes the context numbers and model id (Codex also reports its window size). Cards from the tailer
carry a small "transcript" marker.

How a run ends: a finished subagent is marked done when (1) its own file ends with the result of its hand-back tool call (`SubagentHandback`, the real ending of nearly all finished subagents here), or (2) its parent's transcript reports it finished (a task-notification or task-status record, or a synchronous Agent call returning, naming the agent id), or (3) as a fallback, it sat in inference with no transcript growth for 3 minutes. The same quiet rule shows a main agent as idle rather than inference. A quiet tool or a quiet wait is believable and is left alone.

What cannot be inferred: permission prompts and elicitation dialogs leave nothing in a transcript, so a session
waiting on a permission shows as a tool running (a long one). A tool's start is when its assistant record was written
and its end when the result record was written, so timings can be off by the model's write delay. Agents of the same
session that were not active in the window are not shown. There is no session end event: a silent session disappears
after the usual 30 minutes.

If hooks and the tailer both report a session, hooks win: the daemon ignores tail events for a session that had a hook
event in the last `--hook-grace` minutes (default 5). Privacy is as for the hooks: ids, the cwd, a tool name or command
label, numbers and a model id leave the tailer; prompts, tool inputs and outputs and assistant text are read to decide
what happened and are not put in any event (a test uses a sentinel string in each).

Known gaps: no hook fires when you interrupt a turn (Stop is skipped), so an interrupted agent keeps showing
inference or tool until its next event; there is no "permission granted" event, so a granted prompt keeps
showing "waiting on S" until the tool finishes; Notification/PermissionRequest from a subagent are attributed
to the main agent if the payload lacks `agent_id`.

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

Paths under your home directory count as touched paths. If other machines keep the same tree under a
different home, list those homes in `TIX_HOME_ALIASES` (colon-separated, e.g. `/home/alice:/home/a`)
and their paths are rewritten to this host's.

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

## Leak sensor: hear about a key that reached a transcript (`tix leaks`)

Masking keeps a key out of the index, but the raw log and the model provider have already seen it.
So when `tix ingest` masks something, it also writes it down in `leaks.db` beside the index: a keyed
hash, the rule, the host, the session, the message number and the time. Never the text.

```
uv run tix leaks                     # open leaks that alerted, or would have
uv run tix leaks --all               # everything recorded, closed and record-only ones too
uv run tix leaks done 1a2b3c4d       # rotated: this value never alerts again
uv run tix leaks ignore 1a2b3c4d     # not a secret: the same, for a false positive
uv run tix leaks scan --days 3       # dry run over recent logs: counts by rule, nothing written
```

- **One secret, one alert**, however many sessions, hosts and re-reads it shows up in. A private key
  counts as the same one with different line breaks, base64-encoded, or cut short.
- **A new ledger starts quiet.** Matches in messages older than the ledger are recorded without an
  alert. If such a secret turns up in a newer message, that does alert.
- **Rules that match by context** (`generic-api-key`, `jwt` and a few more, see `QUIET` in
  `tix/leaks.py`) are recorded and never alert. Add others with `TIX_LEAK_QUIET="rule-a rule-b"`.
- **Ignored redactions.** Claude Code logs a `hook_error_during_execution` record when it drops what a
  PostToolUse hook returned and keeps the original output. With a redaction hook installed that can
  mean a secret got through, so it alerts too (rule `redaction-ignored`), once per session, hook and day.
- **Sending.** `TIX_LEAK_ALERT` is a command to run with the message, for example
  `notify --id {key} {text}`; without `{text}` the message goes to its stdin. All new leaks of one
  ingest go in one message of at most 480 characters. If the command fails, the next ingest tries again.
  With no command nothing is sent and the alerts are listed as `held`; setting one later doesn't
  send those.
- **The key** for the hashes is `~/.config/tix/leak-key`, made on first use. If it is lost or changed,
  ingest stops with an error instead of treating every known leak as new. `./backup` copies neither
  the key nor the ledger.
- **Not seen:** text the index doesn't keep, such as the part of a tool result after 4,000 characters,
  and secrets that no gitleaks rule knows. `TIX_LEAKS=off` turns the sensor off.

## Licence

Released into the public domain under the Unlicense; see `UNLICENSE`.

## A server for other machines

`tix serve` also has a search page at `/search` and a small JSON API. With tokens set it can run
away from the logs, on a copy that the main index keeps up to date:

    TIX_READ_TOKEN=... TIX_PUSH_TOKEN=... tix --db copy.db serve --host 0.0.0.0 --allow-host NAME
    tix push --to https://NAME --token-file push-token     # on the main index, after each ingest
    TIX_SERVER=https://NAME tix search "some words"         # anywhere; token in ~/.config/tix/token

Put the address in `~/.config/tix/server` to make it the default for `tix search` and `tix context`.
If that server cannot be reached and there is a local index, they say so and use the local one.

A push sends only sessions that changed since the server's last one, each push body is applied whole
or not at all, and the server never parses logs. If the main index is restored from a backup, the next
push notices and sends everything again; sessions only the server has are kept unless you add
`--prune`, which is for a server with one source. Text is masked with gitleaks when it is stored and
again, whole message by whole message, when it is served. `nix build .#image` builds a container image of the server.
