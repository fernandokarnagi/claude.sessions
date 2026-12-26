# n8n agents for Workflows: design and tech spec

Date: 2026-12-25
Status: approved and built on 2026-12-25. Simplified the same day: one workflow uses one n8n agent.

**Change after approval**

- A workflow is now a name, one n8n agent and optional instructions. Stages, goals, exit criteria and coordination modes are gone, because the steps live inside the n8n flow

**Changes since draft 1**

- Start and stop scripts for n8n (section 8)
- opencode support (section 11)
- The two existing workflows get deleted (section 7)
- Sessions call agents through a small script, not MCP (section 11)
- Database explained (section 8)
- Agent model set to DeepSeek V4.1 Flash through Ollama (section 9)
- New rule on what a flow can send to the cloud model (section 9)
- First agent set to a requirements checker, with approval on every call (section 16)

Part 1 covers what changes and why. Part 2 covers how to build it. Section 16 lists the decisions.

---

# Part 1: Design

## 1. Goal

Each workflow uses one n8n flow as its agent. A flow is a special-purpose AI agent that takes text in and returns text out. The Workflows module stops reading `~/.claude/agents`.

n8n runs on the same Mac as Agent OS.

## 2. Scope

**In scope**

- Install n8n on this Mac, with start and stop scripts.
- List n8n flows in the workflow editor.
- Let Claude Code and opencode sessions call the workflow's n8n agent, with the operator's approval.
- Log every call.

**Out of scope for version 1**

- Creating or editing flows from Agent OS. That stays in n8n.
- n8n starting sessions or calling Agent OS.
- Chaining several agents in one workflow. That belongs in the n8n flow.
- Grok and Antigravity sessions. Agent OS blocks Send there.

## 3. Who does what

| Part | Job |
|---|---|
| Agent OS | Stores workflows, builds the prompt, holds the n8n keys, asks for approval, calls n8n, logs the result |
| Session | Does the code work. Decides what to ask the n8n agent, guided by the workflow's instructions |
| n8n agent | Answers one request. Sees only the input it receives, not the repo or the terminal |
| Operator | Picks the agent, sends the workflow, approves each call |

A workflow without an agent can be saved, but Agent OS blocks Send until the operator picks one.

## 4. How a workflow runs

```mermaid
sequenceDiagram
    actor O as Operator
    participant A as Agent OS
    participant S as Session
    participant N as n8n
    O->>A: Send workflow
    A->>S: Prompt with the agent and run id
    S->>A: n8n-agent run (run id, agent, input)
    A-->>S: call_id, waiting for approval
    A->>O: Approval card with the full input
    O->>A: Approve, edit or reject
    A->>N: POST webhook
    N-->>A: status and output
    A->>S: "n8n calls finished. Fetch the results."
    S->>A: n8n-agent result (call id)
    A-->>S: Output, marked as untrusted data
    S->>S: Show or use the result
```

`n8n-agent run` returns at once. It does not hold the session open while the operator decides.

Agent OS types only a short, fixed notice into the terminal. The n8n output never arrives as if the operator had typed it.

## 5. What a workflow holds

| Field | Use |
|---|---|
| Name | Shown in the list and on the session page |
| n8n agent | The one flow this workflow calls |
| Instructions (optional) | What the session sends to the agent, and what it does with the result |

When the instructions are empty, the session sends the relevant text and shows the result.

## 6. What the operator sees

**Workflow editor.** Three fields: name, agent and optional instructions. The agent list comes from n8n. The chosen agent shows its description and an "Open in n8n" link. A flow that breaks the contract in section 9 appears greyed out with the reason.

**Session page.** The workflow panel shows an approval card for each pending call: agent name, full input, and Approve, Edit and Reject buttons. The run history shows each call's status and duration.

**n8n offline.** The editor shows "n8n offline" and keeps the saved choice. Agent OS blocks Send until n8n is back.

## 7. Existing workflows

The owner confirmed that the two existing workflows are not in use. Phase 2 deletes both, along with the one session link that points to them. There is no YAML backup.

The Workflows page then starts empty. Agent OS refuses a YAML file that uses stages.

Agent OS does not touch the files in `~/.claude/agents`. Claude Code still uses them.

---

# Part 2: Tech spec

## 8. n8n installation

**Choice: Docker.** The n8n docs state that npm installs end with version 3.0. Docker Desktop is already running on this Mac with about 10 GB of memory, and port 5678 is free. Agent OS calls n8n, never the reverse, so the Agent OS localhost-only guard needs no change.

New file `deploy/n8n/compose.yaml`:

```yaml
services:
  n8n:
    image: docker.n8n.io/n8nio/n8n:2.50.20
    restart: unless-stopped
    ports:
      - "127.0.0.1:5678:5678"
    env_file: .env
    environment:
      GENERIC_TIMEZONE: Asia/Singapore
      N8N_DIAGNOSTICS_ENABLED: "false"
      N8N_VERSION_NOTIFICATIONS_ENABLED: "false"
      EXECUTIONS_DATA_PRUNE: "true"
      EXECUTIONS_DATA_MAX_AGE: "168"
    volumes:
      - n8n_data:/home/node/.n8n
volumes:
  n8n_data:
```

- The port binds to `127.0.0.1`, so other machines on the network cannot reach it.
- The version is pinned. npm lists 2.50.20 as current; phase 0 confirms that the matching Docker tag exists.
- `deploy/n8n/.env` holds the n8n encryption key. The file is gitignored with mode 600. Losing the key makes every saved n8n credential unreadable, so the owner keeps a copy in a password manager.
- The container mounts no host folders. n8n blocks the Execute Command node by default, and this setup keeps that default.
- n8n deletes run history after 7 days.

### Start and stop scripts

| Script | What it does |
|---|---|
| `deploy/n8n/start.sh` | Checks that Docker is running and the `.env` file exists. Starts n8n, waits until it answers, then prints the address |
| `deploy/n8n/stop.sh` | Stops n8n. Flows, credentials and history stay |

Both scripts are safe to run twice. After `stop.sh`, n8n stays off until the next `start.sh`, even if Docker or the Mac restarts. If n8n was running, it comes back when Docker starts.

### Database

n8n needs a database and includes one. It uses SQLite by default: a single file, `database.sqlite`, inside the `n8n_data` Docker volume. There is no database server to install or run.

The file holds flows, encrypted credentials and run history. SQLite suits one user on one Mac. n8n recommends PostgreSQL for production and multi-user setups, which this is not.

To back up, stop n8n and copy the volume. The copy is useful only together with the encryption key.

### Network

**Corporate network.** The proxy on this Mac failed during testing on 23 December, and Cisco Secure Access re-signs HTTPS traffic. Flows that call the internet need the Cisco root certificate mounted as a PEM file, with `NODE_EXTRA_CA_CERTS` pointing to it. TLS checks stay on.

**Owner steps.** The owner creates the n8n account, the API key and the app credentials in the n8n screen. Agent OS never sees the app credentials.

## 9. Agent contract

A flow appears in Agent OS when it meets all of these:

- It is published.
- It has the tag `agent-os`.
- It has exactly one Webhook node, with method POST, Header Auth and a fixed path without parameters.
- Its Webhook node responds through a "Respond to Webhook" node.
- Its workflow description in n8n says what the agent does, when to use it and whether it changes anything.

Request from Agent OS:

```json
{ "call_id": "c_ab12cd34ef56", "input": "Text approved by the operator" }
```

Response from the flow:

```json
{ "status": "done", "output": "Text for the session" }
```

`status` is `done`, `blocked` or `failed`. Agent OS records any other response shape as `failed`.

### Model

Flows use **DeepSeek V4.1 Flash** through the Ollama app on this Mac.

| Setting | Value |
|---|---|
| Model | `deepseek-v4.1-flash:cloud` |
| Ollama address inside n8n | `http://host.docker.internal:11434` |
| List price | $0.30 input and $1.20 output per 1M tokens |

- **Phase 0 pulled the model.** The older `deepseek-v4-flash:cloud` on this Mac returns an error, because Ollama retired it on 25 September 2026. The `:cloud` part matters: the full model is a 511 GB download that this Mac cannot run.
- **Ollama only passes requests on.** The model runs in Ollama's cloud, so everything a flow sends to it leaves this Mac.
- **The tag has no fixed build date.** Ollama can move it to a newer build, so answers can change without a change in n8n. If Ollama retires V4.1, the flows fail until the owner selects another model.

### Rule for cloud models

The approval card shows only the input that Agent OS sends to n8n. A flow that fetches a Jira ticket or a file by itself would send that content to the cloud without the operator seeing it.

In version 1, a flow sends the model **only the approved input**. A flow that fetches company data needs a local model, or a second approval step in a later version.

### Limits

| Limit | Value |
|---|---|
| Input | 32 KB |
| Output | 64 KB. Agent OS cuts longer output and says so |
| Timeout | 120 seconds |
| Automatic retries | None, because a flow can have side effects |

## 10. Components

| File | Change |
|---|---|
| `server/n8n.py` | New. Connects to n8n, lists agents, calls webhooks |
| `server/n8n_calls.py` | New. Stores calls and controls their state |
| `server/workflows.py` | Stores one agent and optional instructions per workflow. Resolves the agent through `n8n.py`. Run id created before sending |
| `server/app.py` | New endpoints. Send checks. Sending picks the right method for each session type. Runs stay open while calls are pending |
| `server/tmuxio.py` | `opencode_say` pastes multi-line text safely |
| `deploy/n8n/` | New. Compose file, `start.sh`, `stop.sh` |
| `scripts/n8n-agent` | New. The command that sessions run to call an agent |
| `server/static/app.js` | Simple editor, approval cards, call history |
| `server/agents.py`, `GET /api/agents`, `tests/test_agents.py` | Removed. Only Workflows uses them |
| `.gitignore` | Adds `deploy/n8n/.env`, `server/.n8n.json`, `server/.n8n_calls.json` |
| `README.md`, `docs/ARCHITECTURE.md`, `_ai/` | Updated to match |

No new Python dependency. `httpx` is already in use.

### Configuration

`server/.n8n.json` holds four settings. The file is gitignored with mode 600.

| Setting | Holds |
|---|---|
| `base_url` | `http://127.0.0.1:5678` |
| `api_key` | The n8n API key, used to list agents |
| `webhook_header` | The header name that n8n checks, `X-Agent-OS-Key` |
| `webhook_secret` | The value sent in that header |

Agent OS rejects any `base_url` that is not localhost and bypasses the system proxy for these calls. The API key needs only the scopes to list and read workflows and their tags.

### Listing agents

Agent OS calls `GET /api/v1/workflows?active=true&tags=agent-os`, follows `nextCursor` and caches the list for 10 seconds. It reads the webhook path from each flow. The list leaves out the description, so Agent OS makes one more request per flow to read it.

A workflow stores the id as `n8n:<workflow id>` in `agent_id`. n8n ids belong to one n8n instance. A YAML file imported on another machine needs its agent picked again.

## 11. API and command

| Endpoint | Purpose |
|---|---|
| `GET /api/n8n/status` | Online, offline or not configured |
| `GET /api/n8n/agents` | Valid agents, plus invalid flows with reasons |
| `POST /api/n8n/calls` | Creates a pending call from `run_id`, `agent_id` and `input` |
| `GET /api/n8n/calls/{call_id}` | Returns status, and output once finished |
| `GET /api/sessions/{id}/n8n/calls` | Lists calls for the session page |
| `POST /api/n8n/calls/{call_id}/approve` | Approves, with optional edited input |
| `POST /api/n8n/calls/{call_id}/reject` | Rejects, with an optional reason |

### The `n8n-agent` command

| Command | Returns |
|---|---|
| `n8n-agent run <run_id> <agent_id>`, with the input on stdin | The call id and "waiting for approval. End the turn; a notice arrives when it finishes" |
| `n8n-agent result <call_id>` | Status and output, labelled as untrusted data |

The script calls the Agent OS API on localhost and bypasses the system proxy. It holds no keys. The workflow prompt gives its full path and the exact commands, so it works from any repo with nothing to register.

**Why not MCP.** An MCP server needs an entry in the global config of both Claude Code and opencode. The script does the same job without touching either file, and one version serves both tools. The existing `agent-os` MCP server stays as it is, read-only.

**Trade-off.** In manual and auto-safe sessions, the terminal also asks before the script runs. That prompt is separate from the approval in Agent OS.

### opencode

opencode uses the same script. It needs two fixes in Agent OS:

- Workflows sends every prompt with the Claude typing method. opencode has its own, `opencode_say`, which the workflow Send button does not use today.
- `opencode_say` types text as raw keys. A workflow prompt has many lines, so it needs the paste method that Claude sessions already use.

opencode needs a working model of its own before the live test. On 23 December the DeepSeek launcher fell back to the Qwen server, which failed with a certificate error.

### Linking a call to a session

`docs/MCP.md` records that session identity is unreliable: ids change after `/clear`. Agent OS avoids the problem with a run id, which works the same way for Claude Code and opencode:

1. Agent OS creates the `run_id` before it sends the workflow.
2. Agent OS adds the run id and call instructions after the operator's edits, so an edit cannot remove them.
3. `POST /api/n8n/calls` finds the session and workflow from the run id. It refuses a superseded run or an agent that is not the one in that run.

## 12. Call states

```
pending ──approve──> running ──> done | blocked | failed | timeout
   ├──reject──> rejected
   └──24 hours──> expired
```

- Approval changes the state once, under a lock. A double click cannot run a flow twice.
- `timeout` means the outcome is unknown. The flow can still finish in n8n, and the card says so.
- After an Agent OS restart, any `running` call becomes `timeout`.
- When all of a run's calls finish, Agent OS sends the session one notice. If the session is busy or showing a prompt, Agent OS waits until it is idle. Claude Code shows a dim suggestion in an empty input box. Agent OS does not count that as typed text.
- Today Agent OS closes a run when the session goes quiet. A session waiting for approval is quiet, so Agent OS keeps the run open while any call is pending or running.

`server/.n8n_calls.json` stores the approved input, output, status and times. The file has mode 600. Agent OS keeps 30 days or 500 calls, whichever is smaller.

## 13. Security

| Risk | Control |
|---|---|
| Yolo approves a data transfer | Approval lives in Agent OS, not in the terminal prompt. Yolo can only create a pending request |
| Sensitive data reaches the cloud model | The card shows the exact input and a "goes to Ollama cloud" warning. The operator approves each call, and there is no "approve all". Flows must not add fetched data (section 9) |
| Agent OS cannot enforce the rule on fetched data | The owner checks each flow before tagging it `agent-os` |
| n8n output carries hidden instructions | The session gets output only through `n8n-agent result`, labelled as data. The label lowers the risk but does not remove it |
| A flow sends email or changes a system | Version 1 uses read-only flows. The no-send email rule applies to n8n flows too |
| Keys leak | Keys stay in gitignored files and never enter prompts, logs or the browser |

**Ollama is open to the network.** Ollama on this Mac listens on all addresses, not only localhost. Other machines on the same network can reach it unless a firewall blocks them. Phase 0 tests whether n8n still works with Ollama limited to localhost. If it does, the owner decides whether to switch.

**Known gap.** Agent OS has no login. A session with shell access can call the approve endpoint or read the key file. Approval therefore protects against mistakes and yolo, not against a hostile process on this Mac. Closing the gap needs a login for Agent OS, which is a separate project.

## 14. Tests

Automated tests use a fake n8n and cover:

- Listing: paging, missing tag, broken contract, n8n offline
- Calls: approve, edit, reject, expiry, double approval, timeout, bad response, oversized input and output
- Access: wrong run id, superseded run, agent outside the workflow
- Runs: the run stays open during approval, and `/clear` keeps the link
- Autonomy: a yolo session's call stays pending
- opencode: a multi-line prompt arrives as one message, and the finish notice arrives
- Grok and Antigravity: Assign and Send are blocked
- An agent that is missing or not published blocks Assign and Send, and YAML round trips still work

A live test then runs an echo flow and one real agent end to end, once from Claude Code and once from opencode.

## 15. Build phases

| Phase | Work | Done when |
|---|---|---|
| 0. Install | Start and stop scripts. Pull the model. Owner creates the account and key. Confirm the assumptions below | The echo flow answers, a test flow gets a DeepSeek reply, and flows survive a stop and start |
| 1. List | `n8n.py`, status and agent endpoints | Agent OS lists the echo flow |
| 2. Switch | Delete the two old workflows, picker, prompt text, Claude roster removed | A workflow saves with an n8n agent |
| 3. Call | Approval, webhook call, `n8n-agent` script, notices, history | A yolo session waits for approval, then uses the echo result. Tested in Claude Code and opencode |
| 4. First real agent | The requirements checker, using only the approved input | The operator completes a full run with it |

**Phase 0 confirms these assumptions:**

- The free self-hosted edition allows the public API and API key scopes. The n8n docs checked do not say.
- The API returns the Webhook node's path and settings, and the workflow description.
- The `tags` filter works as described.
- The n8n licence permits this internal use.
- The n8n Ollama node works with this model, including tool calls if a flow needs them.
- The Ollama account on this Mac has access to the model, and the corporate network allows it.

**Results on 2026-12-25**

- Confirmed: the licence, the Ollama node with this model (no tool calls tested), account access and the network path.
- Confirmed with a real API key: Agent OS lists both published flows with their path and description.
- Claude Code and opencode both completed the echo flow. Claude Code completed a run with the requirements checker. After the change to one agent per workflow, Claude Code completed the echo flow again. A yolo session's call stayed pending until the operator approved it.

If the API is not available, Agent OS reads the agent list from a local file instead. The rest of the design stays the same.

**Rollback.** Revert the code and run `stop.sh`. The two deleted workflows do not come back. The n8n data volume stays unless the owner deletes it.

## 16. Decisions

The owner has settled every open point:

- **Model:** DeepSeek V4.1 Flash through Ollama
- **First agent:** a requirements checker. The session sends a requirement, and the agent returns gaps, questions and acceptance criteria. It needs no company system
- **Approval:** the operator approves every call
- **Session types:** Claude Code and opencode
- **n8n control:** start and stop scripts
- **Old workflows:** deleted
- **Workflow shape:** one workflow, one n8n agent. No stages

The `n8n-agent` script replaces MCP. The owner approved this draft on 2026-12-25.

## Sources

- [n8n: list workflows API](https://docs.n8n.io/connect/n8n-api/workflow)
- [n8n: Webhook node](https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-base.webhook)
- [n8n: Respond to Webhook](https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-base.respondtowebhook)
- [n8n: Docker Compose install](https://docs.n8n.io/deploy/host-n8n/install-options/install-using-docker-compose)
- [n8n: deployment variables](https://docs.n8n.io/deploy/host-n8n/configure-n8n/basic-configuration/use-environment-variables/deployment)
- [n8n: blocked nodes](https://docs.n8n.io/deploy/host-n8n/configure-n8n/security/block-specific-nodes)
- [n8n: databases](https://docs.n8n.io/deploy/host-n8n/configure-n8n/choose-n8ns-database)
- [n8n: Ollama connection](https://docs.n8n.io/integrations/builtin/cluster-nodes/sub-nodes/n8n-nodes-langchain.lmchatollama/common-issues)
- [Ollama: deepseek-v4.1-flash](https://ollama.com/library/deepseek-v4.1-flash)
