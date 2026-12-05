---
title: Write plane
tags: [module, write]
---

# Write plane

| Module | Job |
|---|---|
| `tmuxio.py` | Terminal driver: capture pane, parse permission gate off screen, send keys, spawn, relay, kill. Rests on the tmux-name == session-id invariant ([[architecture]]). Highest-risk module. |
| `runner.py` | Headless `claude --print --resume <id> --output-format stream-json`, streamed to the browser as SSE. Used when no live pane exists. |

UI send path: `Detail.send()` in `app.js` posts to `/say` for live tmux sessions, `/send` (SSE via runner) otherwise. Mailbox Discuss reuses it ([[features/mailbox]]).
