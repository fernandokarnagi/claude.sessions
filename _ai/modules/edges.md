---
title: Edges
tags: [module, edge]
---

# Edges

- `app.py`: FastAPI, every HTTP endpoint, static serving with a no-store middleware.
- `slackbot.py`: Socket Mode. Mirrors permission gates into Slack, answers via `tmuxio.answer()`. Config in `.env.slack`. See `docs/SLACK.md`.
- `mcp_server.py`: read-only MCP tools `fleet_status`, `who_owns`, `session_info`. See `docs/MCP.md`.
- `watch_session.py`: terminal transcript viewer.
- Static pages: `index` (board), `session` (detail + Mailbox), `search`, `cost`, `projects`, `workflows`, `archived`, `world`, `triage`.
