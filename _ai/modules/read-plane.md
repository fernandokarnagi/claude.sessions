---
title: Read plane
tags: [module, read]
---

# Read plane

Pure, file-based, cached by mtime+size. Never writes transcripts. Part of [[architecture]].

| Module | Job |
|---|---|
| `parser.py` | Claude JSONL -> summaries, status (THINKING/WAITING/SITTING/SLEEPING by mtime age), detail, tail. `session_cwd(sid)` gives a session's workspace. |
| `agyparser.py` | Antigravity: one SQLite `.db` per conversation, protobuf steps read heuristically. |
| `grokparser.py` | Grok: JSON directory per session under `~/.grok/sessions/`. |
| `opencodeparser.py` | opencode: one shared SQLite at `~/.local/share/opencode/opencode.db`. |
| `subagents.py` | Sub-agent runs parked beside the transcript in `<uuid>/subagents/agent-*.jsonl`. |
| `index.py` | FTS5 full-text search in `server/.search.db`; derived, delete to rebuild. See [[features/cost-and-search]]. |
| `prices.py` / `ledger.py` | Model price class (metered/subscription/local/unknown) and cost rollups. |
| `ollamausage.py` | Ollama cloud quota via signed `GET /api/usage`. |
| `models.py` | Maps resolved model ids to launch names from `runclaude_*.sh`. Lists the launchers and runs one to resume a session (`POST /api/sessions/{id}/start`). |
| `summarizer.py` | Throwaway `claude --print` runs for summaries, tasks and Mailbox subject matching. See [[features/mailbox]]. |
