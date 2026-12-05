---
title: Conventions
tags: [conventions]
---

# Conventions

- **Frontend:** plain static files in `server/static/`, no build step. One big `app.js` with objects per page (`Dashboard`, `Detail`, `Mailbox`, ...). `Detail` is a `const`, so `window.Detail` is undefined: use `typeof Detail !== "undefined"`.
- **app.js has NUL bytes.** Edit it through Python binary read/write, check with `node --check server/static/app.js`, search with `/usr/bin/grep -a`.
- **Cache-bust:** every `server/static/*.html` loads assets with `?v=N`. Bump N on every JS/CSS change (see [[ops/run-and-restart]]).
- **State stores:** one gitignored JSON file per concern, reversible, never touching transcripts.
- **Python:** tests run with `.venv/bin/python -m pytest`. FastAPI `TestClient` for endpoints.
- **Confirm before outward writes:** UI actions that change Outlook or the session ask first ([[features/mailbox]]).
- **Known failing test:** `test_ledger` by_day uses a fixed fixture date; not a regression.
