"""
parser.py — turn Claude Code session transcripts into summaries and details.

Claude Code writes each session as JSONL at:
    ~/.claude/projects/<encoded-cwd>/<session-uuid>.jsonl

This module reads those files and exposes two functions:
    list_sessions(limit, offset)  -> dashboard summaries, most-recently-active first
    get_session(session_id)       -> full ordered detail for one session

All logic is pure/file-based so it can be unit-tested without a server.
"""

from __future__ import annotations

import fnmatch
import glob
import json
import os
import re
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Optional

from . import models
from . import subagents

# ---- Tunable constants -------------------------------------------------------

# Location of Claude Code session transcripts. Override with the
# CLAUDE_PROJECTS_DIR environment variable; defaults to ~/.claude/projects.
PROJECTS_DIR = os.path.expanduser(
    os.environ.get("CLAUDE_PROJECTS_DIR", "~/.claude/projects")
)

# Throwaway summarizer runs use this cwd; sessions created there are internal
# to the dashboard and excluded from listings/search.
SUMMARIZER_CWD = os.path.expanduser("~/.claude_dashboard_summarizer")

# `/model` local-command stdout, e.g. "Set model to <b>glm-5.2:cloud</b>" or
# "Kept model as kimi-2.7:cloud" — captures the full routing name (with any
# `:cloud`/provider suffix) that assistant messages don't record.
_MODEL_CMD_RE = re.compile(r"model (?:to|as)\s+(\S+)", re.IGNORECASE)
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(s: str) -> str:
    """Remove ANSI SGR escapes (e.g. the bold codes around the model name)."""
    return _ANSI_RE.sub("", s).replace("</local-command-stdout>", "").strip()


def _resolve_model(model, full_by_base, last_full):
    """Best display name for the session's model.

    `model` is the resolved id from assistant messages (e.g. `glm-5.2`,
    `kimi-k2.7-code`, `gemma4:31b`, `claude-opus-4-8`) or None. Priority:
      1. The exact name the user set via /model this session (full_by_base),
         which keeps a `:cloud` suffix — e.g. set `glm-5.2:cloud`, messages
         report `glm-5.2`.
      2. A known launch name from the runclaude_*.sh registry — recovers the
         real cloud/local form (e.g. `gemma4:31b` -> `gemma4:31b-cloud`, while
         local `gemma4:12b` stays as-is).
      3. The resolved id as-is (no guessed suffix).
    """
    if not model:
        return last_full
    full = full_by_base.get(model.split(":")[0].lower())
    if full:
        return full
    return models.canonical(model) or model

# Status thresholds, in seconds, based on time since the file was last written.
# "Written" means the session's freshest write anywhere — the transcript itself
# OR one of its sub-agent transcripts, which live in a sibling directory and are
# the only thing moving while the session delegates (see subagents.py).
# Tiers (each is the UPPER bound of that status):
THINKING_MAX_AGE = 30            # < 30s        -> THINKING (actively working)
WAITING_MAX_AGE = 30 * 60        # 30s … 30min  -> WAITING
SITTING_MAX_AGE = 2 * 3600       # 30min … 2h   -> SITTING
SLEEPING_MAX_AGE = 24 * 3600     # 2h … 24h     -> SLEEPING
# >= 24h -> ENDED (logs have no real end-marker; this is an idle assumption)

# DELEGATING sits outside the age ladder: it is not an idle tier but a fact about
# what the session is doing — one or more sub-agents are running right now. It
# overrides THINKING and WAITING (see app._apply_delegating) so a board full of
# "waiting" sessions no longer hides the ones that are busy in the background.
# It deliberately does NOT override SITTING and below: an abandoned session whose
# sub-agent call never got a result would otherwise be pinned as busy forever.
DELEGATING = "DELEGATING"
DELEGATABLE = {"THINKING", "WAITING"}

PREVIEW_LEN = 160              # truncation for activity/result previews

# ---- In-memory cache ---------------------------------------------------------
# Keyed by file path -> (mtime, size, summary_dict). Re-parse only on change.
_summary_cache: dict[str, tuple[float, int, dict]] = {}


# ---- Data shapes -------------------------------------------------------------

@dataclass
class Tokens:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_creation: int = 0

    @property
    def total(self) -> int:
        return self.input + self.output + self.cache_read + self.cache_creation

    def as_dict(self) -> dict:
        d = asdict(self)
        d["total"] = self.total
        return d


# ---- Helpers -----------------------------------------------------------------

def _project_label(cwd: Optional[str], path: str) -> str:
    """Prefer the real cwd from events; fall back to decoding the dir name."""
    if cwd:
        return cwd
    raw = os.path.basename(os.path.dirname(path))
    return "/" + raw.lstrip("-").replace("-", "/")


# Event types that carry a `message` but are not part of the conversation.
# api-request-blob is Claude Code's copy of what it sent the API — system
# prompt, past turns and all, with no timestamp. Read as transcript, every
# prompt shows twice and the system prompt shows as a message.
NOT_TRANSCRIPT = {"api-request-blob"}


def _iter_events(path: str):
    """Yield parsed JSON objects from a transcript, skipping bad lines."""
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(evt, dict) and evt.get("type") in NOT_TRANSCRIPT:
                continue
            yield evt


def _short(text: Any) -> str:
    s = str(text).strip().replace("\n", " ")
    return s[:PREVIEW_LEN]


def render_activity(evt: dict) -> Optional[dict]:
    """Render one event into {kind, ts, text}, or None if not displayable.

    kind is one of: user, assistant, thinking, tool, result.
    Assistant content blocks expand into multiple activities (newest logic
    keeps them in original order; callers slice as needed).
    """
    msg = evt.get("message")
    if not isinstance(msg, dict):
        return None
    role = msg.get("role")
    content = msg.get("content")
    ts = evt.get("timestamp")

    if isinstance(content, str):
        return {"kind": role, "ts": ts, "text": content}

    if isinstance(content, list):
        # Collapse a content list into a single representative activity line.
        # (Detail view expands every block; dashboard only needs a summary.)
        parts = []
        kind = role
        for b in content:
            bt = b.get("type")
            if bt == "text":
                kind = "assistant"; parts.append(b.get("text", ""))
            elif bt == "thinking":
                kind = "thinking"; parts.append("(thinking) " + b.get("thinking", ""))
            elif bt == "tool_use":
                kind = "tool"
                parts.append(f"→ {b.get('name')}: {json.dumps(b.get('input', {}))}")
            elif bt == "tool_result":
                kind = "result"
                res = b.get("content")
                if isinstance(res, list):
                    res = " ".join(x.get("text", "") for x in res if isinstance(x, dict))
                parts.append("← " + str(res))
        if parts:
            return {"kind": kind, "ts": ts, "text": _short(" ".join(parts))}
    return None


def render_blocks(evt: dict) -> list[dict]:
    """Expand one event into one-or-more activities for the detail view."""
    msg = evt.get("message")
    if not isinstance(msg, dict):
        return []
    role = msg.get("role")
    content = msg.get("content")
    ts = evt.get("timestamp")
    out: list[dict] = []

    # Claude Code files a finished background run as a user message; show it
    # as what it is, not as raw XML under your name.
    if role == "user" and _is_task_notification(content):
        return [{"kind": "agent", "ts": ts, "text": _task_note_text(_text_of(content))}]

    if isinstance(content, str):
        return [{"kind": role, "ts": ts, "text": content}]

    if isinstance(content, list):
        for b in content:
            bt = b.get("type")
            if bt == "text":
                out.append({"kind": "assistant", "ts": ts, "text": b.get("text", "")})
            elif bt == "thinking":
                out.append({"kind": "thinking", "ts": ts, "text": b.get("thinking", "")})
            elif bt == "tool_use":
                out.append({
                    "kind": "tool", "ts": ts,
                    "name": b.get("name"),
                    "text": json.dumps(b.get("input", {}), indent=2),
                })
            elif bt == "tool_result":
                res = b.get("content")
                if isinstance(res, list):
                    res = "\n".join(x.get("text", "") for x in res if isinstance(x, dict))
                out.append({
                    "kind": "result", "ts": ts,
                    "is_error": bool(b.get("is_error")),
                    "text": str(res),
                })
    return out


def compute_status(mtime: float, now: Optional[float] = None) -> str:
    """THINKING / WAITING / SITTING / SLEEPING / ENDED from idle time."""
    now = now if now is not None else time.time()
    age = now - mtime
    if age < THINKING_MAX_AGE:
        return "THINKING"
    if age < WAITING_MAX_AGE:
        return "WAITING"
    if age < SITTING_MAX_AGE:
        return "SITTING"
    if age < SLEEPING_MAX_AGE:
        return "SLEEPING"
    return "ENDED"




# ---- Summaries ---------------------------------------------------------------

def _build_summary(path: str) -> dict:
    """Full single-pass parse of a transcript into a dashboard summary."""
    session_id = os.path.splitext(os.path.basename(path))[0]
    mtime = os.path.getmtime(path)

    title = None
    cwd = None
    model = None          # resolved model id from assistant messages (e.g. glm-5.2)
    full_by_base = {}     # base -> full /model name, e.g. "glm-5.2" -> "glm-5.2:cloud"
    last_full = None      # most recent /model full name (fallback when no messages)
    entrypoint = None
    created_at = None
    last_ts = None
    last_role = None       # role of the last main-thread message (turn state)
    last_has_tool = False  # last assistant message holds a tool_use (tool running)
    last_has_text = False  # last assistant message has real text (a reply)
    tokens = Tokens()
    recent: list[dict] = []  # rolling list of rendered activities
    # Agent/Task tool_use ids that have not been answered by a tool_result yet.
    # Each one is a sub-agent still running: Claude Code writes the call here and
    # nothing else until the run finishes, so this set — not the file's mtime —
    # is what tells us the session is delegating rather than idle.
    open_agents: dict[str, str] = {}   # tool_use_id -> description
    # Background runs: agentId -> the tool_use_id that launched it. Their
    # tool_result comes back at once; the run ends at its task-notification,
    # which names the agentId (its tool-use-id can differ once resumed).
    async_agents: dict[str, str] = {}
    # Agent/Task calls dispatched since the last user prompt, and when that
    # prompt landed. Together they say which runs belong to the task in hand —
    # the roster is scoped to those, so it answers "what is it farming out
    # now?" rather than listing every run the session ever made.
    turn_agents: set[str] = set()
    turn_started = None

    for evt in _iter_events(path):
        etype = evt.get("type")
        if etype == "ai-title" and evt.get("aiTitle"):
            title = evt["aiTitle"]

        if evt.get("cwd") and not cwd:
            cwd = evt["cwd"]

        if evt.get("entrypoint"):
            entrypoint = evt["entrypoint"]

        # `/model` writes a local-command line ("Set model to X" / "Kept model
        # as X") carrying the *full* routing name incl. suffix like `:cloud` —
        # the assistant `message.model` only records the provider-resolved id
        # (e.g. alias `glm-5.2:cloud` resolves to `glm-5.2`). We keep the last
        # one that is a real model id (has a digit and a '-' or ':'), so a
        # no-arg /model check that prints a display name like "Opus 4.8", or a
        # trailing "… and saved as your default", doesn't poison it.
        if evt.get("type") == "system" and evt.get("subtype") == "local_command":
            mm = _MODEL_CMD_RE.search(evt.get("content") or "")
            if mm:
                tok = _strip_ansi(mm.group(1)).strip()
                if re.search(r"\d", tok) and ("-" in tok or ":" in tok):
                    full_by_base[tok.split(":")[0].lower()] = tok
                    last_full = tok

        ts = evt.get("timestamp")
        if ts:
            if created_at is None:
                created_at = ts
            last_ts = ts

        # A background run's end is not a tool_result: Claude Code queues a
        # task-notification naming its agentId (queue-operation, then an
        # attachment, sometimes a user message). Any of them closes the run.
        if not evt.get("isSidechain"):
            for done in _finished_task_ids(evt):
                open_agents.pop(async_agents.pop(done, ""), None)

        msg = evt.get("message")
        if isinstance(msg, dict):
            # Track the real running model. Skip "<synthetic>" (subagent/system
            # synthetic turns) — it isn't a model and would mask the true one.
            mv = msg.get("model")
            if mv and mv != "<synthetic>":
                model = mv

            # Track the last MAIN-thread message (ignore subagent sidechains).
            # A turn is finished only when the last message is a FINAL assistant
            # reply: assistant role, has real text, and no pending tool_use.
            # Still working = a user message (agent owes a reply), an assistant
            # message holding a tool_use (tool/subagent running), or an assistant
            # message with only thinking/no text yet (mid-generation).
            role = msg.get("role")
            if role in ("user", "assistant") and not evt.get("isSidechain"):
                last_role = role
                content = msg.get("content")
                blocks = content if isinstance(content, list) else []
                last_has_tool = role == "assistant" and any(
                    isinstance(b, dict) and b.get("type") == "tool_use" for b in blocks)
                last_has_text = role == "assistant" and (
                    (isinstance(content, str) and bool(content.strip()))
                    or any(isinstance(b, dict) and b.get("type") == "text"
                           and (b.get("text") or "").strip() for b in blocks))
            # Sub-agent bookkeeping, over the WHOLE transcript (the block
            # above only tracks the last message). Sidechains are excluded for
            # the same reason: a nested call belongs to its own run, not to the
            # main thread's ledger of who it is waiting on.
            if not evt.get("isSidechain"):
                content = msg.get("content")
                # A new user prompt starts a new task. Claude files tool
                # results as user messages too — those continue the turn they
                # answer, so only a real instruction resets the ledger.
                # A task-notification is Claude Code reporting a finished
                # background run, not an instruction: it must not reset the task.
                if role == "user" and not _is_task_notification(content) and not evt.get("isMeta") and _is_prompt(content):
                    turn_agents = set()
                    turn_started = ts or turn_started
                # A background launch is answered at once ("async_launched")
                # while the run keeps going — that result must not close it.
                tur = evt.get("toolUseResult")
                launched = (tur.get("agentId") if isinstance(tur, dict)
                            and tur.get("status") == "async_launched" else None)
                if isinstance(content, list):
                    for b in content:
                        if not isinstance(b, dict):
                            continue
                        if b.get("type") == "tool_use" and b.get("name") in subagents.AGENT_TOOLS:
                            inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                            open_agents[b.get("id") or ""] = str(inp.get("description") or "")
                            if b.get("id"):
                                turn_agents.add(b["id"])
                        elif b.get("type") == "tool_result":
                            tid = b.get("tool_use_id") or ""
                            if launched and tid in open_agents:
                                async_agents[launched] = tid
                            else:
                                open_agents.pop(tid, None)

            usage = msg.get("usage")
            if isinstance(usage, dict):
                tokens.input += usage.get("input_tokens", 0) or 0
                tokens.output += usage.get("output_tokens", 0) or 0
                tokens.cache_read += usage.get("cache_read_input_tokens", 0) or 0
                tokens.cache_creation += usage.get("cache_creation_input_tokens", 0) or 0

            act = render_activity(evt)
            if act and act.get("text"):
                recent.append(act)
                if len(recent) > 2:
                    recent.pop(0)

        # Title fallback: first user message text
        if title is None and isinstance(msg, dict) and msg.get("role") == "user":
            c = msg.get("content")
            if isinstance(c, str) and c.strip():
                title = _short(c)

    disp_model = _resolve_model(model, full_by_base, last_full)

    # turn_pending = the agent still owes work (not a final assistant reply).
    # It's only turned into THINKING for *live-tmux* sessions, in _decorate — a
    # session that isn't running in tmux shows plain age-based status.
    final_assistant = last_role == "assistant" and last_has_text and not last_has_tool
    turn_pending = last_role is not None and not final_assistant
    status = compute_status(mtime)

    return {
        "session_id": session_id,
        "title": title or "(untitled session)",
        "project": _project_label(cwd, path),
        "cwd": cwd,
        "model": disp_model,
        "entrypoint": entrypoint or "cli",
        "status": status,
        "turn_pending": turn_pending,
        "created_at": created_at,
        "updated_at": last_ts or _iso(mtime),
        "tokens": tokens.as_dict(),
        "last_activities": recent,
        # {tool_use_id: description} for sub-agents with no result yet. Cached
        # with the rest of the summary — resolving a call requires a write, so
        # the cache invalidates exactly when this could change.
        "open_agent_calls": {k: v for k, v in open_agents.items() if k},
        # The current task: the Agent/Task ids dispatched since the last user
        # prompt, and when that prompt landed (epoch, for runs whose meta file
        # carries no tool id). See subagents.current_task.
        "current_agent_calls": sorted(turn_agents),
        "turn_started_at": _epoch(turn_started),
    }


_TASK_NOTE_RE = re.compile(r"<task-notification>\s*<task-id>\s*([^<\s]+)\s*</task-id>")


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b.get("text") or "" for b in content if isinstance(b, dict))
    return ""


def _is_task_notification(content) -> bool:
    return _text_of(content).lstrip().startswith("<task-notification>")


def _task_note_text(t: str) -> str:
    """One readable block from a <task-notification>: who finished, what it cost."""
    def tag(name):
        m = re.search(rf"<{name}>(.*?)</{name}>", t, re.S)
        return m.group(1).strip() if m else ""
    head = tag("summary") or f"Task {tag('task-id')} {tag('status')}".strip()
    if tag("status") and tag("status") != "completed":
        head += f" ({tag('status')})"
    stats = []
    if tag("subagent_tokens").isdigit():
        stats.append(f"{int(tag('subagent_tokens')):,} tokens")
    if tag("tool_uses").isdigit():
        stats.append(f"{tag('tool_uses')} tool calls")
    if tag("duration_ms").isdigit():
        m, s = divmod(round(int(tag("duration_ms")) / 1000), 60)
        stats.append(f"{m}m {s}s" if m else f"{s}s")
    lines = [head]
    if stats:
        lines.append(" · ".join(stats))
    if tag("task-id"):
        lines.append(f"task {tag('task-id')}")
    if tag("output-file"):
        lines.append(f"output: {tag('output-file')}")
    return "\n".join(lines)


def _finished_task_ids(evt: dict) -> list[str]:
    """agentIds of background runs this event reports as finished."""
    texts = [evt.get("content")]
    att = evt.get("attachment")
    if isinstance(att, dict):
        texts.append(att.get("prompt"))
    msg = evt.get("message")
    if isinstance(msg, dict) and msg.get("role") == "user":
        texts.append(msg.get("content"))
    out = []
    for t in texts:
        t = _text_of(t)
        if "<task-notification>" in t:
            out += _TASK_NOTE_RE.findall(t)
    return out


def _is_prompt(content) -> bool:
    """True for a user message that is an instruction, not a tool result.

    Claude writes tool results as user-role messages, so role alone cannot mark
    a task boundary — a run answering its own tool call would retire itself.
    """
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(isinstance(b, dict) and b.get("type") == "text"
                   and (b.get("text") or "").strip() for b in content)
    return False


def _epoch(ts: Optional[str]) -> Optional[float]:
    """One of Claude's ISO timestamps as seconds, None if it isn't one."""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _summary_for(path: str) -> Optional[dict]:
    """Cached summary: re-parse only when mtime/size changes. Status is always
    recomputed (it depends on wall-clock age, not file content)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    cached = _summary_cache.get(path)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        summary = dict(cached[2])
    else:
        summary = _build_summary(path)
        _summary_cache[path] = (st.st_mtime, st.st_size, summary)
    # Age-based status; the live-tmux turn override (THINKING) is applied in
    # _decorate, which knows whether the session is live.
    #
    # The age is measured from the freshest write ANYWHERE in the session, not
    # just the transcript. While sub-agents run, the transcript is untouched and
    # only their own files move — measuring the transcript alone is what made a
    # delegating session decay to WAITING after 30s while it was hard at work.
    summary["mtime"] = st.st_mtime
    open_calls = summary.get("open_agent_calls") or {}
    sub_mtime = subagents.latest_mtime(path) if (open_calls or _has_subagents(path)) else 0.0
    summary["subagent_mtime"] = sub_mtime or None
    summary["status"] = compute_status(max(st.st_mtime, sub_mtime))
    # Authoritative from the transcript, not the directory: a run that was just
    # spawned has an open call before its files exist.
    summary["subagents_running"] = len(open_calls)
    # Descriptions of the runs in flight — the board badge's tooltip, so you can
    # see WHAT is being delegated without opening the session.
    summary["subagents_active"] = [v for v in open_calls.values() if v][:8]
    return summary


def _has_subagents(path: str) -> bool:
    """Cheap existence check so the common (no sub-agents) session costs one stat."""
    return os.path.isdir(subagents.dir_for(path))


def list_sessions(limit: Optional[int] = 10, offset: int = 0,
                  statuses: Optional[set] = None,
                  archived_ids: Optional[set] = None,
                  archived_mode: str = "all") -> dict:
    """Return summaries sorted by last activity, newest first.

    limit=None means 'all'. `statuses` (a set like {"WAITING","SITTING"}) filters
    to only those statuses. `archived_mode` controls archived sessions:
    'all' (no filtering), 'exclude' (drop archived), or 'only' (archived only),
    using `archived_ids`. Returns {sessions, total} after filtering.
    """
    paths = glob.glob(os.path.join(PROJECTS_DIR, "*", "*.jsonl"))
    summaries = [s for s in (_summary_for(p) for p in paths)
                 if s and s.get("cwd") != SUMMARIZER_CWD]

    if archived_ids is not None and archived_mode != "all":
        if archived_mode == "exclude":
            summaries = [s for s in summaries if s["session_id"] not in archived_ids]
        elif archived_mode == "only":
            summaries = [s for s in summaries if s["session_id"] in archived_ids]

    # Sort by last activity (file mtime) so THINKING/WAITING sessions surface first.
    summaries.sort(key=lambda s: s.get("mtime") or 0, reverse=True)
    if statuses:
        summaries = [s for s in summaries if s.get("status") in statuses]
    total = len(summaries)
    window = summaries[offset:] if limit is None else summaries[offset: offset + limit]
    return {"sessions": window, "total": total}


def session_cwd(session_id: str) -> Optional[str]:
    """Return the working directory recorded for a session (for resume cwd)."""
    s = _summary_for_id(session_id)
    return s.get("cwd") if s else None


def get_summary(session_id: str) -> Optional[dict]:
    """Lightweight summary (no activities) for a single session; uses the cache."""
    return _summary_for_id(session_id)


def session_path(session_id: str) -> Optional[str]:
    """Absolute path to a session's transcript, or None."""
    matches = glob.glob(os.path.join(PROJECTS_DIR, "*", f"{session_id}.jsonl"))
    if not matches:
        return None
    path, seen = matches[0], {matches[0]}
    while True:                       # follow compaction forks to the live file
        child = _fork_child(path)
        if child is None or child in seen:
            return path
        path = child
        seen.add(path)


# Claude Code (>= 2.1.337) compacts into a NEW transcript whose head carries a
# compact_boundary system entry with forkedFrom.sessionId = the old id. The tmux
# pane keeps the old name, so without this the board reads a dead file.
_FORK_HEAD = 32768
_fork_parents: dict[str, Optional[str]] = {}


def fork_parent(path: str) -> Optional[str]:
    """Session id this transcript was compacted out of, or None."""
    if path in _fork_parents:
        return _fork_parents[path]
    try:
        with open(path, "rb") as fh:
            head = fh.read(_FORK_HEAD)
    except OSError:
        return None
    lines = head.split(b"\n")
    complete = lines[:-1]
    parent = None
    for ln in complete[:10]:
        if b'"forkedFrom"' not in ln:
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if d.get("subtype") == "compact_boundary":   # not a user --fork-session
            parent = (d.get("forkedFrom") or {}).get("sessionId")
            break
    # A brand-new file may not have its head written yet: don't cache a miss.
    if parent or len(complete) >= 10 or len(head) >= _FORK_HEAD:
        _fork_parents[path] = parent
    return parent


def fork_ancestors(path: str) -> list[str]:
    """Session ids this transcript was compacted out of, nearest first."""
    out, seen = [], {os.path.basename(path)[:-6]}
    parent = fork_parent(path)
    while parent and parent not in seen:
        seen.add(parent)
        out.append(parent)
        parent = fork_parent(os.path.join(os.path.dirname(path), parent + ".jsonl"))
    return out


def fork_family(session_id: str) -> list[str]:
    """A session's transcript and every one compacted out of it, parents first."""
    out = glob.glob(os.path.join(PROJECTS_DIR, "*", f"{session_id}.jsonl"))[:1]
    if not out:
        return []
    kids: dict[str, list[str]] = {}
    for p in glob.glob(os.path.join(os.path.dirname(out[0]), "*.jsonl")):
        parent = fork_parent(p)
        if parent:
            kids.setdefault(parent, []).append(p)
    for path in out:                  # grows as descendants are found
        out += [p for p in kids.get(os.path.basename(path)[:-6], []) if p not in out]
    return out


def _fork_child(path: str) -> Optional[str]:
    """Newest transcript in the same project compacted out of `path`."""
    sid = os.path.basename(path)[:-6]
    kids = [p for p in glob.glob(os.path.join(os.path.dirname(path), "*.jsonl"))
            if p != path and fork_parent(p) == sid]
    return max(kids, key=os.path.getmtime, default=None)


def tail_activities(path: str, offset: int) -> tuple[list[dict], int]:
    """Read transcript events written after byte `offset`.

    Returns (activities, new_offset) where activities are in chronological order
    (oldest first) and new_offset is the byte position after the last COMPLETE
    line consumed. A partial trailing line (no newline yet) is left for next time.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return [], offset
    if offset > size:
        return [], size  # file shrank/rotated -> resync pointer, skip content
    with open(path, "rb") as fh:
        fh.seek(offset)
        data = fh.read()
    if not data:
        return [], offset
    last_nl = data.rfind(b"\n")
    if last_nl == -1:
        return [], offset  # no complete line yet
    consumed = data[: last_nl + 1]
    new_offset = offset + len(consumed)

    activities: list[dict] = []
    for raw in consumed.split(b"\n"):
        raw = raw.strip()
        if not raw:
            continue
        try:
            evt = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(evt, dict) and evt.get("type") in NOT_TRANSCRIPT:
            continue
        for block in render_blocks(evt):
            if block.get("text", "").strip() or block.get("name"):
                activities.append(block)
    return activities, new_offset


def session_mtime(session_id: str) -> Optional[float]:
    """Current transcript mtime for a session, or None if not found."""
    path = session_path(session_id)
    try:
        return os.path.getmtime(path) if path else None
    except OSError:
        return None


def _summary_for_id(session_id: str) -> Optional[dict]:
    path = session_path(session_id)
    s = _summary_for(path) if path else None
    return dict(s, session_id=session_id) if s else None   # keep the board's id


def _field_match(q: str, fields: list) -> bool:
    """Match query `q` (already lowercased) against any of `fields`.

    If `q` contains a wildcard (* or ?), each field is matched as a glob
    pattern (e.g. 'build*', '*docker*'). Otherwise it's a case-insensitive
    substring ('contains') match.
    """
    wild = "*" in q or "?" in q
    for f in fields:
        if not f:
            continue
        f = str(f).lower()
        if wild:
            if fnmatch.fnmatch(f, q):
                return True
        elif q in f:
            return True
    return False


def search_sessions(query: str, limit: int = 50, extra_titles: dict | None = None) -> dict:
    """Find sessions by id, cwd/project path, auto title, or renamed title.

    Case-insensitive. Supports glob wildcards (* and ?) — see _field_match.
    `extra_titles` maps session_id -> override title so renamed sessions are
    searchable by their new name. Returns {sessions, total}, newest-active first.
    Empty query returns no results.
    """
    q = (query or "").strip().lower()
    if not q:
        return {"sessions": [], "total": 0}
    extra_titles = extra_titles or {}

    paths = glob.glob(os.path.join(PROJECTS_DIR, "*", "*.jsonl"))
    matches = []
    for p in paths:
        s = _summary_for(p)
        if not s or s.get("cwd") == SUMMARIZER_CWD:
            continue
        sid = s.get("session_id", "")
        fields = [
            sid,
            s.get("cwd"),
            s.get("project"),
            s.get("title"),
            extra_titles.get(sid),  # renamed/override title
        ]
        if _field_match(q, fields):
            matches.append(s)

    matches.sort(key=lambda s: s.get("mtime") or 0, reverse=True)
    return {"sessions": matches[:limit], "total": len(matches)}


def get_session(session_id: str) -> Optional[dict]:
    """Full detail for one session: summary header + events in DESC order."""
    path = session_path(session_id)
    if not path:
        return None
    summary = _summary_for(path)
    if not summary:
        return None
    summary = dict(summary, session_id=session_id)   # keep the board's id

    activities: list[dict] = []
    for evt in _iter_events(path):
        for block in render_blocks(evt):
            if block.get("text", "").strip() or block.get("name"):
                activities.append(block)
    activities.reverse()  # newest first

    detail = dict(summary)
    detail["activities"] = activities
    # Full sub-agent roster (finished runs included) — the detail page lists
    # them. The board only ever gets the running count, because parsing every
    # session's meta files on a 1.5s poll is not worth a badge.
    detail["subagents"] = subagents.current_task(
        subagents.for_session(
            path, set(summary.get("open_agent_calls") or {}), deep=True),
        since=summary.get("turn_started_at"),
        current_ids=set(summary.get("current_agent_calls") or []))
    try:
        detail["file_size"] = os.path.getsize(path)  # tail starting offset
    except OSError:
        detail["file_size"] = 0
    return detail
