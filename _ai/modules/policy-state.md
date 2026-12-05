---
title: Policy and state
tags: [module, state]
---

# Policy and state

Each module owns one gitignored JSON file beside the server.

| Module | File | Job |
|---|---|---|
| `autonomy.py` | `.autonomy.json` | manual / auto-safe / yolo per session; background watcher is the single authority that auto-answers gates. |
| `budgets.py` | | Dollar caps per session and fleet; over cap forces `manual`, never kills. |
| `registry.py` | `.web_sessions.json` | Web vs CLI origin by last web-turn mtime. |
| `overrides.py` | `.title_overrides.json` | Custom titles. |
| `descriptions.py` | | User notes per session. |
| `tasks.py` | `.tasks.json` | Canned messages to ask a session. Mailbox "Add to task" writes here. |
| `pins.py` | | Pinned message snapshots (each queues a task). |
| `projects.py` | `.projects.json` | Session groupings. |
| `attention.py`, `archives.py` | | Manual attention flags, archived set. |
| `summaries.py` | `.waiting_summaries.json` | "What's expected from you" cache keyed by mtime. |
| `workflows.py`, `agents.py` | `.workflows.json` | See [[features/workflows]]. |
| `emails.py` | per-session mailbox store | See [[features/mailbox]]. |
