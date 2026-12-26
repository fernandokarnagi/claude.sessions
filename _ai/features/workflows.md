---
title: Workflows
tags: [feature]
---

# Workflows

A workflow is a name, one n8n agent and optional instructions. It has no stages: any steps live inside the n8n flow. Agents are not stored here; they are n8n flows tagged `agent-os`, listed by `n8n.py`. A session calls one with `scripts/n8n-agent`, the operator approves every call on the session page, and `n8n_calls.py` keeps the state. Design: `docs/superpowers/specs/2026-12-25-n8n-agents-design.md`. YAML import/export supported. Details in `README.md` > Workflows.
