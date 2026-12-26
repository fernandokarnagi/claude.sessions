# 🪐 Claude Sessions Dashboard

A local web app to **view, monitor, and drive Claude Code sessions** from your browser.

Claude Code records every session (interactive CLI, VS Code, or SDK) as a JSONL
transcript under `~/.claude/projects/<encoded-cwd>/<session-uuid>.jsonl`. This
project reads those transcripts and gives you:

- a **dashboard** of all sessions with live status, model, token usage, and CLI/WEB origin;
- a **detail page** with the full conversation, **live status + history streaming**, inline
  rename, a **"what's expected from you"** summary, and a **chat box to resume/awaken** a session;
- **search** by title / session ID / path (case-insensitive, wildcards);
- a **"Needs attention"** view and **desktop notifications** when a session starts waiting on you;
- a standalone **CLI transcript viewer** (`watch_session.py`).

Everything runs locally, reads from `~/.claude/projects`, and **never modifies Claude
Code's own transcripts** (renames and other state live in separate JSON files).

---

## Quick start

```bash
# 1. Point the app at your Claude Code transcripts (defaults to ~/.claude/projects).
#    Only needed if your transcripts live somewhere else.
export CLAUDE_PROJECTS_DIR="$HOME/.claude/projects"

# 2. Launch (from the project directory)
./serve.sh                  # → http://127.0.0.1:8765
PORT=9000 ./serve.sh        # custom port
```

`serve.sh` creates a local `.venv`, installs deps on first run (FastAPI, uvicorn,
pytest), and starts uvicorn. Open the URL in your browser. Stop with **Ctrl+C**.

> **Set `CLAUDE_PROJECTS_DIR` before running.** This env var tells the app where Claude
> Code writes its session JSONL files. It defaults to `~/.claude/projects`, so if you use the
> standard location you can skip it. Override it (and export it in the same shell that runs
> `serve.sh` / `watch.sh`) when your transcripts live elsewhere — e.g. a custom `CLAUDE_CONFIG_DIR`,
> a different user's home, or a mounted backup:
>
> ```bash
> export CLAUDE_PROJECTS_DIR="/path/to/your/.claude/projects"
> ```

> **Tip:** the server sends `Cache-Control: no-store` and versions its static assets,
> so a normal reload always picks up changes. If a page ever looks stale, hard-refresh once
> (Cmd+Shift+R).

---

## Features

### Dashboard (`/`)
- Responsive grid of **session cards**: title, project path, status pill, model, total
  tokens, last activity time, and the **last 2 activities**.
- **Origin badge** — **CLI** (or VSCODE) vs **WEB**; a pulsing dot shows a session that's
  currently live. WEB means the dashboard drove it last; it flips back to CLI the moment the
  CLI writes to that session again.
- **Server push** — `/api/events` (SSE) says "session X changed" the moment its transcript
  or live pane changes; the page refetches. Polling stays as a 5 s fallback (30 s for a waiting SDK session), and drops back
  to ~1 s while any session is active only if the stream is down. Paused while the tab is
  hidden (unless notifications are on).
- **Auto-resume** — a live Claude session whose turn died on a transient API error
  ("Connection lost mid-response", stream timeout, computer slept) gets "continue" typed in
  after 15 s / 60 s / 180 s, at most 3 tries. Login, usage-limit and 403 errors are never
  retried. Off with `AGENTOS_AUTO_RESUME=0`; log at `/api/auto-resume`.
- **Mac alerts**: a coloured popup with a sound, top right, when a live session stops working and
  waits (finished, needs an answer, or stopped on an error). The server sends it, so no
  browser tab is needed. It stays quiet only while the browser is the front app and shows an
  Agent OS page. It arrives 5 to 10 s after the session stops, stays 5 s. A click opens the To-do page in the Agent OS tab in Chrome (a new tab if there is none). It closes with the ✕ or a swipe to the right. Green: finished. Orange: needs an answer.
  Red: error. Off with `AGENTOS_NOTIFY=0`.
- **Show 10 / 25 / 50 / All** selector, sorted by most-recent activity.
- **⚠ Needs attention** toggle — filter to only sessions waiting on you (WAITING / SITTING /
  SLEEPING) across all projects.
- **🔔 Notify** toggle — desktop notification when a session goes THINKING → WAITING; clicking
  it jumps to that session. A test notification fires on enable so you know it works.

### Detail page (`/session.html?id=…`)
- Full header: status, model, created/updated, full token breakdown (input / output /
  cache-read / cache-creation / total), origin.
- **Live status** — the pill/tokens update as the CLI works (no reload).
- **Live history streaming** — new transcript events append to the top of the history as
  they're written, briefly highlighted; reads only new bytes (cheap even on multi-MB files).
- **"📋 What's expected from you"** — a one-paragraph LLM summary of what response the session
  is waiting for, generated lazily for waiting sessions and cached per waiting episode.
- **Inline rename** — ✎ to set a custom title, ↺ to revert to the original. Persisted,
  dashboard-only, never touches the transcript.
- **Chat box** — resume/awaken the session via headless `claude --resume`, streaming the
  reply live, with a permission-mode dropdown and a "now using <model>" badge.

### Search (`/search.html`)
- **Headers** — match by **title, session ID, cwd/project path, or renamed title**.
  Case-insensitive; supports **glob wildcards** (`*docker*`, `build*`, `report?`). Plain text
  is a "contains" match.
- **Transcripts** — full-text over everything ever said in a session, on all four providers
  (Claude, agy, grok, opencode). Quote a phrase (`"retry topic"`) for an exact match.
- A result carries the **whole session header** — status, model, tokens, cost, project, tasks —
  plus every matching message with the hit highlighted, and an `open session →` link.
- The index is SQLite FTS5 at `server/.search.db`, built in the background and refreshed
  incrementally; only a session whose transcript actually moved is re-read. **🔄 Reindex**
  forces a pass. Delete the file and it rebuilds itself — the transcripts are never touched.

### CLI transcript viewer
- `watch_session.py` / `watch.sh` — tail a running session's transcript in the terminal with
  colorized output. Independent of the web app.
  ```bash
  ./watch.sh --list          # list recent sessions
  ./watch.sh                 # follow the most recently active session
  ./watch.sh --all           # replay history, then follow
  ./watch.sh --session 9fb37a4a
  ```

---

## Status model

Status is inferred from **time since the session was last written** (logs have no explicit
"ended" marker). Tunable constants live at the top of `server/parser.py`:

| Status     | Idle time        | Constant            |
|------------|------------------|---------------------|
| THINKING   | < 30 s           | `THINKING_MAX_AGE`  |
| WAITING    | 30 s – 30 min    | `WAITING_MAX_AGE`   |
| SITTING    | 30 min – 2 h     | `SITTING_MAX_AGE`   |
| SLEEPING   | 2 h – 24 h       | `SLEEPING_MAX_AGE`  |
| ENDED      | > 24 h           | —                   |

The THINKING grace window smooths over pauses between tool calls so the badge doesn't flicker.
This is a recency heuristic, **not semantic** — a session that printed "Session saved" still
shows by elapsed time, not by reading the message.

### DELEGATING

**DELEGATING** sits outside that ladder. It means one or more sub-agents are running right
now, and it overrides THINKING and WAITING (never SITTING or below — an unanswered sub-agent
call that old is an abandoned run, not live work).

It exists because every runtime parks sub-agent turns somewhere other than the session's own
transcript, which then goes untouched for the whole run:

| Runtime     | Where sub-agent turns go                             | Still running when…                    |
|-------------|------------------------------------------------------|----------------------------------------|
| Claude Code | `<projects>/<cwd>/<session-id>/subagents/agent-*.jsonl` | an `Agent`/`Task` `tool_use` has no `tool_result` yet |
| grok        | `subagent_spawned` / `subagent_finished` in `updates.jsonl` | spawned with no matching finish        |
| opencode    | a child session (`session.parent_id`) per run          | the parent's `task` part is not `completed`/`error` |

"Idle time" is therefore measured from the session's freshest write **anywhere** — sub-agent
files included. Before this, a session delegating an hour of work aged to WAITING after 30
seconds and sat on the board looking like it needed you.

Sub-agent runs surface as a `⚡ n` badge on the card and a roster on the session page (type,
what was delegated, running/done, turns, elapsed).

---

## Resuming sessions from the web

The chat box runs `claude --print "<msg>" --resume <id> --output-format stream-json` with the
subprocess `cwd` set to the session's project, streaming events back over SSE. Plain `--resume`
(no `--fork-session`) appends to the **same** transcript, so the conversation stays continuous.

- Resume a session that's **idle** in the CLI; resuming one that's **live in another terminal**
  would fork the conversation — the UI warns you when that's the case.
- The active model comes from your environment (`ANTHROPIC_BASE_URL` / model config), shown via
  the session init event. A session can switch backends across a resume.
- Tool permissions use a **mode dropdown** (acceptEdits / plan / bypassPermissions / default),
  since headless mode can't show the interactive TUI prompt.

---

### Claude Agent SDK sessions

The `runclaude_*.sh` launchers in `~/App/ccoe/` start Claude Code sessions through the Claude Agent SDK, without tmux. The earlier tmux versions are in `~/App/ccoe/archive/` as a backup.

```bash
cd <project folder>
~/App/ccoe/runclaude_opus.sh                # asks for the first message
~/App/ccoe/runclaude_opus.sh <session-id>   # resumes a closed session
```

The launcher prints the session's Agent OS address. There is no terminal screen: Agent OS shows approvals and questions and sends the answers. `runclaude_default.sh` is the exception: it opens plain `claude` in the terminal. Agent OS itself still uses tmux for the sessions it creates.

To resume an offline session from the browser, open it, press **▶** at the top right, pick the model and press **Start**. Agent OS runs the matching launcher, so no terminal is needed. grok and agy sessions still resume in tmux this way.

- `server/sdk_runner.py` holds the sessions in its own process, so an Agent OS restart does not end them. `server/sdkio.py` talks to it over a Unix socket in `~/.claude_dashboard_sdk/`.
- The runner removes `ANTHROPIC_*` variables and refuses a login that is not a Claude plan. It never falls back to API billing.
- A model that is not Claude's runs on the server its launcher sets in `ANTHROPIC_BASE_URL`, with that launcher's `ANTHROPIC_AUTH_TOKEN`. Both are required, and the Claude login is not used. Timeout and token-limit settings in the launcher also apply. Ollama sends `:cloud` prompts to its own cloud.
- A launcher refuses a session that is open in tmux or a terminal. The archived tmux launchers do not check for SDK sessions, so close the SDK session with Kill first.
- Relay needs tmux on both ends.
- Each session start loads `~/.zshrc` afresh (proxy and other variables), as a new terminal window does. A running session keeps the values it started with: kill it and start it again to pick up a change. `ANTHROPIC_*` values in it are always dropped.
- The runner keeps the code it started with. To reload it, kill its sessions, then run `pkill -f server.sdk_runner`. The next launch starts a new one.

### opencode SDK sessions

The `runopencode_*.sh` launchers work the same way, through opencode's own server (`opencode serve`). The tmux versions are in `~/App/ccoe/archive/`.

```bash
cd <project folder>
~/App/ccoe/runopencode_deepseek_flash.sh            # asks for the first message
~/App/ccoe/runopencode_deepseek_flash.sh <ses_id>   # resumes a closed session
```

- The runner starts one `opencode serve` process per session, on a random localhost port with a random password. The process ends with its session, or with the runner.
- opencode's own login and `~/.config/opencode` settings apply, permission rules included. With no `permission` setting, opencode runs most tools without asking.
- Launchers can set `GO_PROVIDER`, `OPENCODE_BIN` and `OPENCODE_CONFIG`.
- Reset opens a new opencode session on the same server. Compact takes no instructions.
- macOS can block opencode from a proxy on the local network. The session then shows `EHOSTUNREACH`. Local Network access is under System Settings → Privacy & Security.

## Workflows

A **workflow** is one n8n agent with a name and optional instructions. Any steps
the job needs live inside the n8n flow, not in Agent OS. Creating or assigning a
workflow sends nothing.

On the Workflows page, pick the agent from the list and save. The instructions
tell the session what to send to the agent and what to do with the result. If
they are empty, the session sends the relevant text and shows the result. An
agent that n8n no longer lists is kept and flagged. Until it is published again
or another one is picked, the workflow cannot be assigned, and Send is blocked
in sessions that already have it. See [n8n agents](#n8n-agents) for setup and the
rules a flow must meet.

### Using a workflow in a session

**🧩 Assign workflow** on the session page (`/session.html?id=…`) links one
workflow to the session. Assigning another replaces it. A `/clear` keeps the
link.

- **▶ Send** opens the composed prompt. Edit it or send it as it is. It goes into
  the live session as one paste. An edit applies to that send only. Agent OS adds
  the command for calling the agent after the edit.
- **📄 Prompt** shows the same text without sending it.
- **🕘 Runs** lists each send: agent, model, start time and duration. Sending
  again while a run is open marks the earlier run `superseded`.

### YAML import / export

Import always creates a **new** workflow. An agent id belongs to one n8n
instance, so pick the agent again after importing a file from another machine. A
file that uses `stages` is from an older version and is refused.

```yaml
title: Check requirement
agent_id: "n8n:<workflow id>"
instructions: Check docs/requirement.md, then list the gaps.
```

### n8n agents

n8n runs in Docker on this machine, on `127.0.0.1:5678` only.

```bash
deploy/n8n/start.sh     # start, wait until ready, print the address
deploy/n8n/stop.sh      # stop; flows, credentials and history stay
```

Setup:

1. Create `deploy/n8n/.env` (mode 600) with `N8N_ENCRYPTION_KEY`. Keep a copy in
   a password manager: without it, saved n8n credentials cannot be read.
2. Create the n8n account, then an API key with the scopes to list and read
   workflows and tags.
3. Create `server/.n8n.json` (mode 600) with `base_url`, `api_key`,
   `webhook_header` and `webhook_secret`. The last two match the Header Auth
   credential in n8n. Only a localhost `base_url` is accepted.

Both files are gitignored.

A flow is listed as an agent when it is published, has the tag `agent-os`, and
has exactly one Webhook node: POST, Header Auth, a fixed path, and a response
through "Respond to Webhook". The workflow's own description in n8n says what
the agent does. Agent OS shows it and puts it in the prompt; a flow without one
cannot be used. The agent receives `{"call_id", "input"}` and returns `{"status", "output"}`, where status is
`done`, `blocked` or `failed`. A flow that breaks a rule shows greyed out with
the reason.

A session calls an agent with `scripts/n8n-agent`, and the workflow prompt gives it
the exact commands. The session page then shows the full input with **Approve**,
**Edit** and **Reject**. Nothing reaches n8n before approval, and yolo cannot
approve. When all calls of the run finish, Agent OS types a short notice and
the session fetches the results.

Limits: 32 KB in, 64 KB out, 120 seconds, no retries. A pending call expires
after 24 hours. Claude Code and opencode sessions are supported; Send is blocked
in Grok and Antigravity.

Approval guards against mistakes and yolo, not against a hostile process: Agent
OS has no login, so any process on this machine can call its API.

---

## Architecture

```
claude.sessions/
├── serve.sh                 # venv launcher → uvicorn on 127.0.0.1:8765
├── requirements.txt         # fastapi, uvicorn, pytest
├── watch_session.py         # standalone CLI transcript viewer
├── watch.sh                 # venv launcher for the CLI viewer
├── server/
│   ├── app.py               # FastAPI: API endpoints + static serving + no-store middleware
│   ├── parser.py            # transcript parsing, status, search, tail (pure, cached by mtime)
│   ├── runner.py            # headless `claude --resume` turns, streamed (web chat)
│   ├── registry.py          # records last web-driven mtime per session (WEB/CLI origin)
│   ├── overrides.py         # persisted custom title overrides
│   ├── summaries.py         # persisted "what's expected" summaries (keyed by mtime)
│   ├── summarizer.py        # generates summaries via `claude --print` (isolated + cleaned up)
│   ├── index.py             # SQLite FTS5 full-text index over every provider's transcripts
│   └── static/              # index.html, session.html, search.html, app.js, style.css
└── tests/                   # pytest suite (604 tests)
```

- **`parser.py`** is pure/file-based and independently testable. Summaries are cached per file
  and only re-parsed when mtime/size changes, so polling stays cheap (~8 ms warm over 250
  sessions).
- **`app.py`** is a thin HTTP layer; the frontend is plain static files (no build step).

### HTTP API
| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/sessions?limit=&offset=&status=` | Session summaries (status=`attention` or comma list filters) |
| GET | `/api/sessions/{id}` | Full detail (summary + activities desc + `file_size`) |
| GET | `/api/sessions/{id}/status` | Cheap cached summary (no activities) — live header refresh |
| GET | `/api/sessions/{id}/tail?offset=` | New events after byte `offset` — live history streaming |
| GET | `/api/sessions/{id}/summary` | One-paragraph "what's expected" summary (waiting sessions) |
| PUT | `/api/sessions/{id}/title` | Set custom title (empty body reverts) |
| DELETE | `/api/sessions/{id}/title` | Clear custom title |
| POST | `/api/sessions/{id}/send` | Resume a turn; **SSE** stream of events |
| GET | `/api/search?q=&mode=` | Search headers (`meta`), transcripts (`text`), or both (default) |
| GET | `/api/search/index` | What the full-text index holds |
| POST | `/api/search/reindex` | Kick an index pass (`?rebuild=true` starts over) |

### Local state files (gitignored, never committed)
- `server/.web_sessions.json` — per-session mtime of the last web-driven turn (WEB/CLI origin).
- `server/.title_overrides.json` — your custom session titles.
- `server/.waiting_summaries.json` — cached "what's expected" summaries.
- `server/.workflows.json` — workflows (name, n8n agent, instructions) plus their per-session bindings and run logs.
- `server/.search.db` — the full-text index. Derived from the transcripts; delete it to rebuild.

These hold per-user runtime data. Back them up if you want to preserve renames across machines.

---

## Configuration

| What | Where |
|------|-------|
| Transcripts location | `CLAUDE_PROJECTS_DIR` env var (default `~/.claude/projects`) |
| Port | `PORT` env var (default 8765) |
| Status thresholds | `THINKING/WAITING/SITTING/SLEEPING_MAX_AGE` in `server/parser.py` |
| Dashboard poll rates | `Dashboard.FAST_MS` / `SLOW_MS` in `server/static/app.js` |
| Detail poll rates | `Detail.FAST_MS` / `SLOW_MS` in `server/static/app.js` |
| Summary model | inherited from your environment (`ANTHROPIC_BASE_URL` / Claude config) |
| Summarizer isolation dir | `SUMMARIZER_CWD` in `server/parser.py` |

---

## Development

```bash
.venv/bin/python -m pytest tests/ -q     # run the test suite (604 tests)
```

Static assets are referenced with a `?v=N` query; bump it (and rely on the `no-store` header)
when changing `app.js` / `style.css` so browsers don't serve stale copies.

---

## Caveats

- **Status is heuristic** (idle-time based), not a real session lifecycle.
- **Token totals are cumulative** across all turns (cache-read tokens recur each turn), so a
  headline like "5M tok" reflects total accounting, not a single bill. Local/proxy backends may
  not report usage at all (totals can read 0).
- **Resuming a live CLI session forks it** — only resume idle/ended sessions from the web.
- **Notifications** are page-based (Notification API): keep a browser tab open, use
  `http://127.0.0.1`/`localhost` (a secure context), and allow notifications at the OS level
  (macOS: System Settings → Notifications; disable Focus/Do Not Disturb). Background tabs may be
  throttled to ~once/minute.
- **Summary generation** spends model quota (uses your configured backend); it's lazy
  (only when you open a waiting session's detail page) and cached per waiting episode.

---

## Ideas / backlog (not yet built)

- Full-text search across transcript message content
- Project grouping + model filter on the dashboard
- Changed-files-per-session view (from `file-history-snapshot` events)
- Audible alert + "waiting for Xm" on cards
- "Copy resume command" button; acknowledge/snooze a waiting session
- Per-tool Approve/Deny buttons in web chat (needs an MCP permission server)
- Stats / usage page (token & cost rollups)
- Live history streaming was completed; push now runs over SSE (`/api/events`), with polling as fallback

---

_Repo: `https://github.com/fernandokarnagi/claude.sessions.git`_
