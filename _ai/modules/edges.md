---
title: Edges
tags: [module, edge]
---

# Edges

- `app.py`: FastAPI, every HTTP endpoint, static serving with a no-store middleware.
- `POST /api/sessions/{id}/open-folder`: shows the session's workspace in Finder. The path comes from the session record, never from the browser.
- Session header: 📂 opens the workspace in Finder, 📋 copies its path (`copyText` in `app.js`, shows ✓ on icon buttons).
- `mcp_server.py`: read-only MCP tools `fleet_status`, `who_owns`, `session_info`. See `docs/MCP.md`.
- `watch_session.py`: terminal transcript viewer.
- Static pages: `index` (board), `session` (detail + Mailbox), `search`, `cost`, `projects`, `workflows`, `archived`, `world`, `triage`.
