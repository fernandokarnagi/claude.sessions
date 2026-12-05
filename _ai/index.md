---
title: Agent OS brain
tags: [moc, agent-os]
updated: 2026-11-10
---

# Agent OS brain

The local control plane for a fleet of coding-agent sessions (Claude Code, Antigravity, Grok, opencode). Repo: `claude.sessions`. Served by FastAPI on `127.0.0.1:8765`.

## Start here
- [[architecture]]: the four planes and the invariant everything rests on
- [[conventions]]: how to change code here safely
- [[ops/run-and-restart]]: serve, restart, cache-bust, graph update

## Modules
- [[modules/read-plane]]: transcript parsers, search, cost
- [[modules/write-plane]]: tmux driver, headless runner
- [[modules/policy-state]]: autonomy, budgets, small JSON stores
- [[modules/edges]]: HTTP API, Slack, MCP, static UI

## Features
- [[features/mailbox]]: per-session M365 mail (pull, match, flags, Discuss)
- [[features/bqr]]: link a session to a Presales.AI bid
- [[features/workflows]]: multi-agent blueprints
- [[features/cost-and-search]]: spend caps and full-text search
- [[features/push-and-resume]]: SSE change feed and auto "continue" after API drops

## Other sources
- `README.md`, `docs/ARCHITECTURE.md`, `docs/MCP.md`, `docs/SLACK.md`, `docs/AGENT_GATEWAY.md`
- `graphify-out/GRAPH_REPORT.md`: code graph (refresh with `graphify update .`)
