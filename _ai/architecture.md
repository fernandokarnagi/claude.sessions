---
title: Architecture
tags: [architecture]
---

# Architecture

Two facts drive the design:
1. **Agents have no API.** Claude Code writes append-only JSONL to `~/.claude/projects/<encoded-cwd>/<uuid>.jsonl` and runs in a terminal. The app infers state from file mtime and drives the agent through its terminal.
2. **tmux session name == agent session id.** Given an id, the app finds the pane, reads it and sends keys. Every spawn path keeps this invariant.

Transcripts are never modified. All app state lives in gitignored `server/.*.json` files (plus `server/.search.db`).

## Planes
| Plane | Modules | Note |
|---|---|---|
| Read | parser, agyparser, grokparser, opencodeparser, subagents, index, ledger, prices | [[modules/read-plane]] |
| Write | tmuxio, runner | [[modules/write-plane]] |
| Policy / state | autonomy, budgets, registry, overrides, descriptions, tasks, pins, projects, attention, archives, summaries | [[modules/policy-state]] |
| Edges | app, slackbot, mcp_server, static UI | [[modules/edges]] |
| Integrations | m365, emails, bqr | [[features/mailbox]], [[features/bqr]] |

High-risk modules: `tmuxio.py` (2.3k lines, screen parsing), `app.py` (2.6k lines, every endpoint), `parser.py`.
