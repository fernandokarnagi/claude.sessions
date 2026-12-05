---
title: Cost and search
tags: [feature]
---

# Cost and search

- **Cost** (`/cost.html`): `prices.py` classifies models; only metered (Anthropic API) models have dollars. `ledger.py` rolls up by session, project, model, day. `budgets.py` caps spend ([[modules/policy-state]]).
- **Search** (`/search.html`): `index.py` FTS5 over all four providers' transcripts.
