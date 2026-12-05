---
title: BQR link
tags: [feature, integration]
---

# BQR link (`server/bqr.py`)

Binds a session to a Presales.AI opportunity (keyed by BQR no.) so the detail page shows customer, stage and submission date next to the conversation.

- Host: from env `PRESALES_API_URL` / `PRESALES_UI_URL`, else gitignored `server/.presales.json` (`api_url`, `ui_url`). Never in the repo.
- urllib with `ProxyHandler({})` (no proxy) and an SSL context from `certifi` (this Python has no system CAs). Fixed `CERTIFICATE_VERIFY_FAILED`.
- Tests: `tests/test_bqr.py`.
