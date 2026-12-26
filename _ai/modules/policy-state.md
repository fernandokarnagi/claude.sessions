---
title: Policy and state
tags: [module, state]
---

# Policy and state

Each module owns one gitignored JSON file beside the server.

| Module | File | Job |
|---|---|---|
| `autonomy.py` | `.autonomy.json` | manual / auto-safe / yolo per session; background watcher is the single authority that auto-answers gates. The dashboard hides a gate the watcher is about to answer (`will_answer`) and shows it if it is still up after 10 s. auto-safe leaves a prompt with a cut preview to the operator. |
| `budgets.py` | | Dollar caps per session and fleet; over cap forces `manual`, never kills. |
| `registry.py` | `.web_sessions.json` | Web vs CLI origin by last web-turn mtime. |
| `overrides.py` | `.title_overrides.json` | Custom titles. |
| `descriptions.py` | | User notes per session. |
| `tasks.py` | `.tasks.json` | Canned messages to ask a session. Mailbox "Add to task" writes here. |
| `pins.py` | | Pinned message snapshots (each queues a task). |
| `projects.py` | `.projects.json` | Session groupings. |
| `attention.py`, `archives.py` | | Manual attention flags, archived set. |
| `summaries.py` | `.waiting_summaries.json` | "What's expected from you" cache keyed by mtime. |
| `n8n.py`, `n8n_calls.py` | `.n8n.json`, `.n8n_calls.json` | n8n agents and their calls. See [[features/workflows]]. |
| `workflows.py` | `.workflows.json` | See [[features/workflows]]. |
| `emails.py` | per-session mailbox store | See [[features/mailbox]]. |
