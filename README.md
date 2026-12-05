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
  or live pane changes; the page refetches. Polling stays as a 5 s fallback, and drops back
  to ~1 s while any session is active only if the stream is down. Paused while the tab is
  hidden (unless notifications are on).
- **Auto-resume** — a live Claude session whose turn died on a transient API error
  ("Connection lost mid-response", stream timeout, computer slept) gets "continue" typed in
  after 15 s / 60 s / 180 s, at most 3 tries. Login, usage-limit and 403 errors are never
  retried. Off with `AGENTOS_AUTO_RESUME=0`; log at `/api/auto-resume`.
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

## Workflows

A **workflow** is a stored blueprint, not a running process: an ordered list of
stages, each naming the agents that work it. Defining or assigning one never
spawns a session, routes a hand-off, or auto-advances anything — a human drives
every step by hand.

- **Agents** come from `~/.claude/agents` — the same markdown files Claude Code
  itself loads, one definition per agent on the machine. The dashboard reads
  that folder and never writes it: add, edit, or remove an agent by editing the
  files. Set `CLAUDE_AGENTS_DIR` to point somewhere else. An agent's frontmatter
  `name` is its id; a file with no frontmatter is still listed, keyed on its
  filename.
- **Stages** — each has a name, a goal, exit criteria, a coordination **mode**,
  and the agent ids assigned to it. An id whose file has since been renamed or
  deleted is kept, flagged in the editor, and named in the composed prompt
  rather than silently dropped.

### Coordination modes

Mode is set per stage, not per workflow — a real procedure researches in
parallel and then writes solo. Sending a stage composes it into one markdown
prompt; the mode decides the line that tells the session how its agents work
together:

| Mode | What it renders |
|------|------------------|
| `solo` (default) | One agent runs the stage alone. |
| `coordinator` | The first agent leads and delegates to the rest; it owns the final answer. |
| `handoff` | Agents run in listed order, each taking the previous agent's output as its input. |
| `parallel` | All agents work the same input independently; merge the results at the end. |

### Assigning and driving a workflow

Assign a workflow to a session from its detail page (`/session.html?id=…`):
the **🧩 Assign workflow** button in the header row opens the list. This creates a
**binding**: which workflow, which stage index, nothing more. One workflow per
session; assigning a new one replaces the binding.

From there, everything is manual, one stage at a time:

- **▶ Send stage** composes the current stage's prompt (goal, exit criteria,
  the mode sentence, and each participating agent's description and prompt) and
  opens it in an editor. Edit it or send it as composed; either way it goes into
  the session's live tmux pane as one bracketed paste, the same as typing it
  yourself. An edit applies to that send only — the blueprint is untouched.
- **✓ Advance** moves the stage pointer forward. It does not send anything.
- **🕘 Runs** is the log of what this session was actually sent: which stage,
  which model answered, which agents took part, when it started, and how long
  the turn took. A run closes when the transcript stops moving, so the duration
  is the session's own, not the dashboard's polling interval. Sending again
  while a turn is in flight marks the earlier run `superseded`.

Sending never advances the pointer; advancing never sends a prompt. A `/clear`
on a bound session carries the binding onto the new session id, so the
workflow and stage survive.

### YAML import / export

Workflows export to a small YAML file you can review, diff, and keep in git.
Importing always creates a **new** workflow — it never overwrites one that
already exists. Ids are optional on import, and the two kinds are filled in
differently when left blank: a stage id is the next free `s<n>` — `s1`, `s2`, …
— which owes nothing to the stage's name. Stage numbers are never recycled,
because a binding remembers by id which stages it has already sent. The file
carries stages only; agents are referenced by id and resolved against
`~/.claude/agents` on whichever machine reads it. An `agents:` block from a file
written before the central roster is ignored, not rejected.

```yaml
title: Feature delivery
description: Design, implement, and review one feature end to end.
stages:
  - id: s1
    name: Design
    goal: Agree on the approach before touching code.
    mode: solo
    agent_ids: [architect]
    exit_criteria: A short written plan exists.
  - id: s2
    name: Build
    goal: Implement the plan.
    mode: solo
    agent_ids: [builder]
    exit_criteria: Tests pass locally.
  - id: s3
    name: Review
    goal: Catch problems before merge.
    mode: handoff
    agent_ids: [builder, reviewer]
    exit_criteria: Reviewer approves or lists required changes.
```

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
- `server/.workflows.json` — workflow blueprints (stages) plus their per-session bindings and stage run logs.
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
