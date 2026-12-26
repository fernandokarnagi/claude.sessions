---
title: Write plane
tags: [module, write]
---

# Write plane

| Module | Job |
|---|---|
| `tmuxio.py` | Terminal driver: capture pane, parse permission gate off screen, send keys, spawn, relay, kill. Rests on the tmux-name == session-id invariant ([[architecture]]). Highest-risk module. |
| `sdkio.py` | Client for the SDK runner, and entry point of the `runclaude_*.sh` and `runopencode_*.sh` launchers. `tmuxio` hands a session to it when the runner owns the id |
| `sdk_runner.py` | Separate process that holds the SDK sessions, their approvals and questions: `Session` (Claude Agent SDK) and `OpencodeSession` (one `opencode serve` process each, over HTTP). Claude models use the plan login only; other models use the server their launcher names. Each prompt has an id, and an answer must carry it |
| `runner.py` | Headless `claude --print --resume <id> --output-format stream-json`, streamed to the browser as SSE. Used when no live pane exists. |

UI send path: `Detail.send()` in `app.js` posts to `/say` for live tmux sessions, `/send` (SSE via runner) otherwise. Mailbox Discuss reuses it ([[features/mailbox]]).
