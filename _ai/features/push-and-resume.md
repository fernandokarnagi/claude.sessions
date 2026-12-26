---
title: Server push and auto-resume
tags: [feature, agent-os]
updated: 2026-12-05
---

# Server push and auto-resume

## Push (`server/events.py`, `GET /api/events`)
- One daemon thread. It sweeps only while a browser holds the SSE stream.
- Every 0.5 s: size and mtime of every `~/.claude/projects/*/*.jsonl`. Every 1 s: each live pane's working / gated / error state.
- A change emits `{"sid": id}`. A `{"ping": 1}` goes out every 10 s.
- Events carry no session data. The page refetches through its usual endpoints.
- Stdlib only. `watchfiles` is not installed and was not added.
- Frontend: `Live` in `app.js`. Board, World and Detail subscribe. Refetch throttled to 1/s per listener. `Live.delay()`: push up → 5 s while active, 30 s idle (a waiting SDK session counts as idle, see `Live.active()`); push down → old 1 s / 5 s. Attention rail (`/api/triage`) also listens to push.
- Detail guards against overlapping polls (`_inPoll` / `_again`) so history never tails twice.

## Auto-resume (`server/resume.py`, `GET /api/auto-resume`)
- Every 5 s, for each live Claude tmux session, it reads the transcript's last user/assistant entry.
- It types `continue` only when all of these hold:
  - `isApiErrorMessage` is set and `error` is `server_error` or `unknown`
  - the pane is idle: not working, not gated, empty composer
  - the error is older than the wait for this try (15 s, 60 s, 180 s) and younger than 30 min
- Max 3 tries per error streak. The streak resets when the transcript ends on anything else.
- It never retries `authentication_failed`, `rate_limit` or `invalid_request` (403 proxy block).
- Off: `AGENTOS_AUTO_RESUME=0`. The fleet autonomy pause also stops it.

Tests: `tests/test_resume_events.py`. Related: [[modules/write-plane]], [[modules/edges]].

## Mac alerts (`server/notify.py`)
- Every 5 s it reads the `api_triage` list. THINKING or DELEGATING followed by WAITING on two sweeps in a row shows one popup (`server/alert.js`, run by `osascript`): green finished, orange needs an answer, red error. 5 s. A click shows To-do in the open Agent OS tab in Chrome, or in a new tab if there is none. The ✕ or a swipe to the right (trackpad or mouse drag) closes it.
- It is not a macOS notification, because macOS gives no control over their colour. So it ignores Do Not Disturb and leaves nothing in Notification Center.
- Prompts autonomy will answer count as THINKING, so they send no alert.
- No alert while the user looks at an Agent OS page. That needs both: an open `/api/events` stream (a hidden tab closes its stream) and a browser as the front app (`lsappinfo`). The stream alone is not enough: Chrome counts a page as visible when another app is in front.
- Separate from the 🔔 Notify button, which is the browser's own alert. With both on, one event shows twice.
- Off: `AGENTOS_NOTIFY=0`. Tests: `tests/test_notify.py`.
