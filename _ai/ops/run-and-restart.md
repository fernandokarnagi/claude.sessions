---
title: Run and restart
tags: [ops]
---

# Run and restart

- Start: `./serve.sh` (creates `.venv`, installs `requirements.txt`, runs uvicorn on `PORT`, default 8765). Loads `.env.slack` if present.
- Restart safely:
  1. Check no Mailbox pull runs: open Mailboxes show no "Pulling…" status. Pulls run in-process (keyword-only, no subprocess), so a restart drops them; pull again after.
  2. `kill $(lsof -ti tcp:8765 -sTCP:LISTEN)`
  3. `nohup ./serve.sh >> <log> 2>&1 &`
  4. Health: `curl http://127.0.0.1:8765/api/m365/status`
- Static-only changes (JS/CSS/HTML) need no restart, only a `?v=` bump and a page reload. Bump all pages: `for f in server/static/*.html; do sed -i '' 's/?v=OLD/?v=NEW/g' "$f"; done`
- After code changes: `graphify update .` (AST only, no API cost).
- Network: the LAN squid proxy blocks `login.microsoftonline.com`; `m365._send` retries without the proxy. This Python build has no system CAs, so `bqr.py` uses `certifi`.
