"""
app.py — FastAPI layer over parser.py + runner.py.

Endpoints:
    GET  /api/sessions?limit=10&offset=0   -> {sessions, total}  (origin/live merged in)
    GET  /api/sessions/{id}                -> full detail
    POST /api/sessions/{id}/send           -> SSE stream of a resumed turn
    GET  /                                  -> dashboard
    GET  /session.html                      -> detail page
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import html as html_mod
import json
import os
import subprocess
import time
import uuid

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import (agyparser, archives, attention, autonomy, bqr, budgets,
               descriptions, emails, events, grokparser, index, ledger, models, ollamausage,
               m365, n8n, n8n_calls, notify, opencodeparser, overrides, parser, pins, prices, projects,
               registry, resume, runner, sdkio, subagents, summaries, summarizer,
               tasks, tmuxio, workflows)

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")

app = FastAPI(title="Agent OS")


@app.on_event("startup")
def _start_background():
    # Auto-approver for sessions on auto-safe/yolo (always on; honours its own
    # kill switches).
    autonomy.start_watcher()
    resume.start()     # "continue" after a transient API error (see resume.py)
    events.start()     # SSE change feed; idle until a browser subscribes
    n8n_calls.start(_session_idle, _say_any)   # finish notices for n8n calls
    notify.start(api_triage)   # macOS alert when a session starts waiting


@app.get("/api/events")
async def api_events(request: Request):
    """Change feed: {"sid": id} whenever a session's transcript or live pane
    changes, plus a {"ping": 1} every few seconds so the page knows it's alive.
    The browser refetches on each event; no session data rides on the stream."""
    sub = events.subscribe()

    async def gen():
        try:
            yield "retry: 3000\n\n"
            while not await request.is_disconnected():
                try:
                    ev = await asyncio.wait_for(sub[1].get(), events.PING_SECS)
                except asyncio.TimeoutError:
                    ev = {"ping": 1}
                yield f"data: {json.dumps(ev)}\n\n"
        finally:
            events.unsubscribe(sub)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/auto-resume")
def api_auto_resume():
    return resume.status()


_LOCAL_HOSTS = {"127.0.0.1", "localhost"}   # tests add "testserver" in conftest


def _host_of(value: str) -> str:
    return value.split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0].strip("[]").lower()


@app.middleware("http")
async def local_only(request, call_next):
    """Refuse other websites. Binding to 127.0.0.1 keeps the LAN out, but any
    page open in the browser can still POST here (CSRF) or reach it through a
    rebound DNS name. A foreign Host or Origin header gives both away; local
    tools (curl, MCP) send no Origin."""
    origin = request.headers.get("origin")
    if (_host_of(request.headers.get("host", "")) not in _LOCAL_HOSTS
            or (origin is not None and _host_of(origin) not in _LOCAL_HOSTS)):
        return PlainTextResponse("Forbidden: Agent OS only answers local pages.", status_code=403)
    return await call_next(request)


@app.middleware("http")
async def no_store(request, call_next):
    """Local dev tool — never let the browser cache HTML/JS/CSS, so updates to
    static assets always take effect on reload."""
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store, must-revalidate"
    return response


# mtime slop (seconds) to absorb timestamp resolution between our recorded
# post-turn mtime and a subsequent stat of the same file.
_MTIME_EPS = 1.0


# A live tmux REPL that's merely idle must not age past WAITING — it's still
# alive and waiting on you. Only once its tmux is killed can it decay further.
_BEYOND_WAITING = {"SITTING", "SLEEPING", "ENDED"}


def _apply_delegating(s: dict) -> dict:
    """Raise DELEGATING when sub-agents are running. Applied LAST, everywhere.

    Every status path here ends by deciding between THINKING and WAITING off the
    pane, and a pane whose main agent has handed work to sub-agents looks exactly
    like an idle one. The parsers already counted the runs still open, so the
    last word belongs to them.

    Only THINKING/WAITING are overridden. A session that decayed further has been
    quiet for over half an hour — an unresolved sub-agent call that old is an
    abandoned run, not live work, and pinning it as busy forever would be worse
    than the bug this fixes.
    """
    if s.get("subagents_running") and s.get("status") in parser.DELEGATABLE:
        s["status"] = parser.DELEGATING
    return s


def _decorate(summary: dict, web_mtimes: dict, running: set[str],
              titles: dict | None = None, archived: set | None = None,
              live_ids: set | None = None, marked: set | None = None,
              working_ids: set | None = None, errors: dict | None = None,
              descs: dict | None = None, caps: dict | None = None) -> dict:
    """Attach origin (cli/vscode/web), live flags, title override, archived flag.

    A session is 'web' only if either (a) a web turn is generating right now,
    or (b) the web app wrote last — i.e. the file has NOT been written since
    our recorded post-turn mtime. If the CLI writes afterwards, it flips back.
    """
    sid = summary["session_id"]

    # Apply user title override (dashboard-only; transcript is untouched).
    titles = titles if titles is not None else overrides.all_titles()
    summary["default_title"] = summary["title"]
    if sid in titles:
        summary["title"] = titles[sid]
        summary["renamed"] = True
    else:
        summary["renamed"] = False

    # Your own note about what this session is for. Dashboard-only, like the
    # title override — absent means you haven't written one.
    descs = descs if descs is not None else descriptions.all_descriptions()
    summary["description"] = descs.get(sid)

    archived = archived if archived is not None else archives.archived_ids()
    summary["archived"] = sid in archived

    marked = marked if marked is not None else attention.marked_ids()
    summary["attention"] = sid in marked

    cur_mtime = summary.get("mtime") or 0
    web_mtime = web_mtimes.get(sid)

    if sid in running:
        summary["origin"], summary["live_web"] = "web", True
    elif web_mtime is not None and cur_mtime <= web_mtime + _MTIME_EPS:
        summary["origin"], summary["live_web"] = "web", False
    else:
        summary["origin"], summary["live_web"] = summary.get("entrypoint", "cli"), False

    is_web = summary["origin"] == "web"
    # CLI "live" = actively writing (THINKING) and not driven by us
    summary["live"] = summary["live_web"] or (not is_web and summary.get("status") == "THINKING")

    # Live tmux REPL drives the status. THINKING means the pane is actually
    # generating right now (a spinner is up) — ground truth, unlike the
    # transcript which can end on a queued tool_result / injected "no visible
    # output" nudge while the REPL has already gone idle. An idle-but-live REPL
    # is pinned at WAITING (never decays until its tmux is killed). With NO live
    # tmux the session isn't executing, so it's never THINKING.
    live_ids = live_ids if live_ids is not None else tmuxio.tmux_sessions()
    working = working_ids if working_ids is not None else tmuxio.working_ids()
    summary["live_tmux"] = sid in live_ids
    summary["live_sdk"] = sdkio.has(sid)
    if summary["live_tmux"]:
        # A gate autonomy is about to answer isn't waiting on anyone.
        busy = sid in working or (sid in tmuxio.pending_ids()
                                  and sid not in autonomy.human_gated_ids())
        summary["status"] = "THINKING" if busy else "WAITING"
    elif summary.get("status") == "THINKING":
        summary["status"] = "WAITING"

    # The REPL's current error / retry banner, if it's showing one. Deliberately
    # a field of its own rather than a status value: the session may still be
    # THINKING (retrying) or WAITING, and it clears the moment the pane stops
    # showing the banner — nothing to reset by hand.
    if summary["live_tmux"]:
        errs = errors if errors is not None else tmuxio.error_lines()
        summary["error"] = errs.get(sid)
    else:
        summary["error"] = None

    # What the session has spent, and the cap it runs under. cost.priced is
    # False for subscription and local models: the UI shows their token count
    # and no dollars, because a dollar figure there would be invented.
    cost = ledger.for_session(summary)
    caps = caps if caps is not None else budgets.all_caps()
    cap = caps.get(sid)
    summary["cost"] = cost
    summary["budget"] = budgets.over(summary, cost=ledger.for_family(summary), cap=cap) if cap else None
    return _apply_delegating(summary)


# Sessions that are idle and waiting on the user (the "needs attention" set).
ATTENTION_STATUSES = {"WAITING", "SITTING", "SLEEPING"}

# Max activities shipped in a detail response (newest first). The UI's history
# selector tops out at 100; older history stays in the transcript. Big sessions
# would otherwise ship megabytes of activities the page never renders.
_DETAIL_ACT_CAP = 400


@app.get("/api/sessions")
def api_sessions(limit: str = Query("10"), offset: int = Query(0),
                 status: str | None = Query(None), archived: str | None = Query(None)):
    lim = None if limit == "all" else int(limit)
    statuses = None
    if status:
        if status.lower() == "attention":
            statuses = ATTENTION_STATUSES
        else:
            statuses = {x.strip().upper() for x in status.split(",") if x.strip()}

    arch_ids = archives.archived_ids()
    # default: hide archived from normal listings; board passes archived=all
    mode = {"all": "all", "only": "only"}.get((archived or "").lower(), "exclude")

    data = parser.list_sessions(limit=lim, offset=offset, statuses=statuses,
                                archived_ids=arch_ids, archived_mode=mode)
    web_mtimes, running, titles = registry.web_mtimes(), runner.running_ids(), overrides.all_titles()
    gated = autonomy.human_gated_ids()
    live_tmux = tmuxio.tmux_sessions()
    levels = autonomy.all()
    proj_map = projects.tags_by_session()
    task_counts = tasks.counts_by_session()
    wf_map = workflows.bindings_by_session()
    caps = budgets.all_caps()
    for s in data["sessions"]:
        _decorate(s, web_mtimes, running, titles, arch_ids, live_ids=live_tmux,
                  caps=caps)
        sid = s["session_id"]
        s["pending_approval"] = sid in gated
        s["autonomy"] = levels.get(sid, autonomy.DEFAULT)
        s["projects"] = proj_map.get(sid, [])
        s["task_count"] = task_counts.get(sid, 0)
        s["workflow"] = wf_map.get(sid)

    # Merge in Antigravity (agy) + grok sessions — read-only, already summary-shaped.
    marked = attention.marked_ids()
    for s in _agy_summaries(titles, arch_ids, marked, mode, live_tmux):
        if statuses and s["status"] not in statuses:
            continue
        s["projects"] = proj_map.get(s["session_id"], [])
        s["task_count"] = task_counts.get(s["session_id"], 0)
        s["workflow"] = wf_map.get(s["session_id"])
        data["sessions"].append(s)
    for s in _grok_summaries(titles, arch_ids, marked, mode, live_tmux):
        if statuses and s["status"] not in statuses:
            continue
        s["projects"] = proj_map.get(s["session_id"], [])
        s["task_count"] = task_counts.get(s["session_id"], 0)
        s["workflow"] = wf_map.get(s["session_id"])
        data["sessions"].append(s)
    for s in _opencode_summaries(titles, arch_ids, marked, mode, live_tmux):
        if statuses and s["status"] not in statuses:
            continue
        s["projects"] = proj_map.get(s["session_id"], [])
        s["task_count"] = task_counts.get(s["session_id"], 0)
        s["workflow"] = wf_map.get(s["session_id"])
        data["sessions"].append(s)
    data["sessions"].sort(key=lambda x: x.get("mtime") or 0, reverse=True)
    data["total"] = len(data["sessions"])
    return data


def _agy_live_status(session_id: str, visible: str | None) -> tuple[str, bool]:
    """(status, pending_approval) for a live agy pane: gate → WAITING+gate,
    generating → THINKING, idle input box → WAITING."""
    gate = agyparser.parse_gate(visible) or tmuxio.parse_prompt(visible)
    if gate is not None:
        if autonomy.will_answer(session_id, gate):
            return "THINKING", False
        return "WAITING", True
    if agyparser.is_generating(visible):
        return "THINKING", False
    if agyparser.at_input_box(visible):
        return "WAITING", False
    return ("THINKING" if visible is not None else "WAITING"), False


def _agy_decorate_live(s: dict, session_id: str, full: str | None = "__cap__") -> dict:
    """Overlay a live agy session's summary/detail with pane-derived fields:
    status, pending_approval, model, and token totals. Single source so the
    board, status poll, and detail all agree.

    Pass `full` (a full-scrollback capture) to reuse one capture across
    status/model/tokens/events instead of shelling out to tmux several times —
    the agy detail poll is capture-bound, so this is the main latency win. The
    visible frame is sliced from the tail of `full` (gate/spinner/input live at
    the bottom), avoiding a second capture too.
    """
    if full == "__cap__":
        full = tmuxio.capture_pane(session_id, history=5000)
    visible = "\n".join((full or "").splitlines()[-60:]) or None
    s["live_tmux"] = s["live"] = True
    s["status"], s["pending_approval"] = _agy_live_status(session_id, visible)
    s["error"] = tmuxio.error_line(visible)
    s["model"] = agyparser.model_from_screen(visible) or s.get("model")
    tok = agyparser.tokens_from_screen(full)
    if tok:
        s["tokens"] = {"input": 0, "output": tok, "cache_read": 0,
                       "cache_creation": 0, "total": tok}
    return s


def _agy_summaries(titles, arch_ids, marked, mode="exclude", live_ids=None):
    """agy conversations decorated for the board (title override, archived,
    attention, live-tmux), honoring the archived visibility mode. A conversation
    is Live when a tmux session is named after its id (see runagy_default.sh)."""
    # Auto-link freshly-launched agy sessions whose tmux still has a temp name.
    if agyparser.reconcile_tmux_names():
        live_ids = None                       # refresh after any rename
    live_ids = live_ids if live_ids is not None else tmuxio.tmux_sessions()
    descs = descriptions.all_descriptions()
    out = []
    for s in agyparser.list_conversations():
        sid = s["session_id"]
        s["archived"] = sid in arch_ids
        if mode == "exclude" and s["archived"]:
            continue
        if mode == "only" and not s["archived"]:
            continue
        s["default_title"] = s["title"]
        if sid in titles:
            s["title"], s["renamed"] = titles[sid], True
        s["description"] = descs.get(sid)
        s["attention"] = sid in marked
        s["autonomy"] = autonomy.get(sid)
        if sid in live_ids:
            _agy_decorate_live(s, sid)       # pane is the truth (status/model/tokens)
        elif s["status"] == "THINKING":
            s["live_tmux"] = False
            s["status"] = "WAITING"          # not live → never THINKING
        else:
            s["live_tmux"] = False
        out.append(s)
    return out


def _grok_summaries(titles, arch_ids, marked, mode="exclude", live_ids=None):
    """grok sessions decorated for the board (title override, archived, attention,
    live-tmux), honoring the archived visibility mode. Read-only: no pane parsing,
    so a live tmux (named after the id) just pins the status at WAITING."""
    live_ids = live_ids if live_ids is not None else tmuxio.tmux_sessions()
    errs = tmuxio.error_lines()      # cached sweep — no extra tmux calls here
    descs = descriptions.all_descriptions()
    out = []
    # A session in use is worth showing even before its first turn — see
    # grokparser.list_sessions.
    for s in grokparser.list_sessions(keep_empty=set(live_ids) | set(marked)):
        sid = s["session_id"]
        s["archived"] = sid in arch_ids
        if mode == "exclude" and s["archived"]:
            continue
        if mode == "only" and not s["archived"]:
            continue
        s["default_title"] = s["title"]
        if sid in titles:
            s["title"], s["renamed"] = titles[sid], True
        s["description"] = descs.get(sid)
        s["attention"] = sid in marked
        s["autonomy"] = autonomy.get(sid)
        # A tmux named after its id means a live REPL is running — flag it live
        # so the board shows it.
        if sid in live_ids:
            s["live_tmux"] = s["live"] = True
            _apply_grok_live(s, sid)
            s["error"] = errs.get(sid)
        else:
            s["live_tmux"] = s["live"] = False
            s["error"] = None
            if s["status"] == "THINKING":
                s["status"] = "WAITING"      # not live → never surface THINKING
        out.append(_apply_delegating(s))
    return out


def _opencode_summaries(titles, arch_ids, marked, mode="exclude", live_ids=None):
    """opencode sessions decorated for the board (title override, archived,
    attention, live-tmux), honoring the archived visibility mode.

    Unlike grok, opencode's permission gate is readable from the pane, so a live
    session can report pending_approval — that's what puts it in the To-do inbox
    rather than leaving it silently blocked.
    """
    live_ids = live_ids if live_ids is not None else tmuxio.tmux_sessions()
    errs = tmuxio.error_lines()      # cached sweep — no extra tmux calls here
    descs = descriptions.all_descriptions()
    out = []
    # A session in use is worth showing even before its first turn — see
    # opencodeparser.list_sessions.
    for s in opencodeparser.list_sessions(keep_empty=set(live_ids) | set(marked)):
        sid = s["session_id"]
        s["archived"] = sid in arch_ids
        if mode == "exclude" and s["archived"]:
            continue
        if mode == "only" and not s["archived"]:
            continue
        s["default_title"] = s["title"]
        if sid in titles:
            s["title"], s["renamed"] = titles[sid], True
        s["description"] = descs.get(sid)
        s["attention"] = sid in marked
        s["autonomy"] = autonomy.get(sid)
        if sid in live_ids:
            s["live_tmux"] = s["live"] = True
            _apply_opencode_live(s, sid)
            s["error"] = errs.get(sid)
        else:
            s["live_tmux"] = s["live"] = False
            s["error"] = None
            if s["status"] == "THINKING":
                s["status"] = "WAITING"      # not live → never surface THINKING
        out.append(_apply_delegating(s))
    return out


def _apply_grok_live(s: dict, session_id: str) -> None:
    """Status + gate flag for a live grok pane.

    grok's `ask_user_question` card stops the agent dead until the human picks
    an answer, and nothing in the transcript says so — the card lives on the
    pane. Without this a session parked on a question read as WAITING like any
    other idle one and never reached the To-do inbox.
    """
    if tmuxio.grok_pending(session_id) is not None:
        s["status"] = "WAITING"
        s["pending_approval"] = True
        return
    s["pending_approval"] = False
    # mid-turn (grok pane shows "Esc to stop") → THINKING, else WAITING.
    s["status"] = "THINKING" if tmuxio.grok_working(session_id) else "WAITING"


def _apply_opencode_live(s: dict, session_id: str) -> None:
    """Status + gate flag for a live opencode pane: a permission gate pins
    WAITING and raises pending_approval, mid-turn is THINKING, else WAITING."""
    s["live_sdk"] = sdkio.has(session_id)
    gate = tmuxio.opencode_pending(session_id)
    # The watcher answers opencode gates on the SDK only, not in tmux.
    answering = s["live_sdk"] and autonomy.will_answer(session_id, gate)
    if gate is not None and not answering:
        s["status"] = "WAITING"
        s["pending_approval"] = True
        return
    s["pending_approval"] = False
    s["status"] = "THINKING" if answering or tmuxio.opencode_working(session_id) else "WAITING"


@app.get("/api/search")
def api_search(q: str = Query(""), archived: str | None = Query(None),
               mode: str = Query("both"), limit: int = Query(40),
               per_session: int = Query(5)):
    """Search sessions by header (id/title/project) and by transcript text.

    `mode` is meta (headers only — the old behaviour), text (transcripts only),
    or both (the default). Every session in the answer is the same full board
    summary the dashboard renders, so a result row can show status, model,
    tokens, cost and tasks without a second request. Text matches carry their
    snippets in `hits`, keyed by session id.

    Archived sessions are excluded unless `archived=include`.
    """
    mode = (mode or "both").lower()
    if mode not in ("meta", "text", "both"):
        raise HTTPException(status_code=400, detail="mode must be meta, text or both")
    include_archived = (archived or "").lower() in ("1", "true", "include", "yes")
    web_mtimes, running, titles = registry.web_mtimes(), runner.running_ids(), overrides.all_titles()
    live_tmux = tmuxio.tmux_sessions()
    arch_ids = archives.archived_ids()
    proj_map = projects.tags_by_session()
    task_counts = tasks.counts_by_session()
    caps = budgets.all_caps()
    ql = q.lower().strip()

    def tag(s: dict) -> dict:
        s["projects"] = proj_map.get(s["session_id"], [])
        s["task_count"] = task_counts.get(s["session_id"], 0)
        return s

    data = {"sessions": [], "total": 0}
    if mode in ("meta", "both"):
        data = parser.search_sessions(q, extra_titles=titles)
        kept = []
        for s in data["sessions"]:
            _decorate(s, web_mtimes, running, titles, live_ids=live_tmux, caps=caps)
            if include_archived or not s.get("archived"):
                kept.append(tag(s))
        data["sessions"] = kept
        # Matching agy / grok / opencode conversations (by id / title / project).
        if ql:
            marked = attention.marked_ids()
            for s in (_agy_summaries(titles, arch_ids, marked, mode="all")
                      + _grok_summaries(titles, arch_ids, marked, mode="all")
                      + _opencode_summaries(titles, arch_ids, marked, mode="all")):
                if not include_archived and s.get("archived"):
                    continue
                if (ql in s["session_id"].lower() or ql in (s["title"] or "").lower()
                        or ql in (s["project"] or "").lower()
                        or ql in (s["cwd"] or "").lower()):
                    data["sessions"].append(tag(s))

    hits: dict = {}
    if ql and mode in ("text", "both"):
        # Kicked, never waited on: a first build over a large fleet takes tens
        # of seconds, and a search box that hangs that long is worse than one
        # that is briefly incomplete.
        index.ensure_fresh()
        found = index.search(q, limit=limit, per_session=per_session)
        hits = found["hits"]
        have = {s["session_id"] for s in data["sessions"]}
        extra = [sid for sid in found["order"] if sid not in have]
        if extra:
            for s in _summaries_for_ids(extra, titles, arch_ids, web_mtimes,
                                        running, live_tmux, caps):
                if not include_archived and s.get("archived"):
                    continue
                data["sessions"].append(tag(s))
        # A text hit is the reason its session is here — put those first, in
        # the order the index ranked them.
        rank = {sid: i for i, sid in enumerate(found["order"])}
        data["sessions"].sort(key=lambda s: rank.get(s["session_id"], len(rank) + 1))

    kept_ids = {s["session_id"] for s in data["sessions"]}
    data["hits"] = {sid: v for sid, v in hits.items() if sid in kept_ids}
    data["mode"] = mode
    data["index"] = index.stats() if mode in ("text", "both") else None
    data["total"] = len(data["sessions"])
    return data


def _summaries_for_ids(sids, titles, arch_ids, web_mtimes, running,
                       live_tmux, caps) -> list:
    """Board summaries for a set of session ids, whatever provider they are on.

    Claude sessions are looked up one at a time (a stat plus a cached parse);
    the other three are only enumerated if an id is left over, because those
    stores have no by-id lookup that skips the fleet scan.
    """
    out, remaining = [], []
    for sid in sids:
        s = parser._summary_for_id(sid)
        if s is None:
            remaining.append(sid)
            continue
        _decorate(s, web_mtimes, running, titles, live_ids=live_tmux, caps=caps)
        out.append(s)
    if remaining:
        want = set(remaining)
        marked = attention.marked_ids()
        for s in (_agy_summaries(titles, arch_ids, marked, mode="all")
                  + _grok_summaries(titles, arch_ids, marked, mode="all")
                  + _opencode_summaries(titles, arch_ids, marked, mode="all")):
            if s["session_id"] in want:
                out.append(s)
    return out


@app.get("/api/search/index")
def api_search_index():
    """What the full-text index currently holds."""
    return index.stats()


@app.post("/api/search/reindex")
def api_search_reindex(rebuild: bool = Query(False)):
    """Kick a pass over the transcripts. `rebuild=true` throws the index away
    first — the repair for an index you no longer trust. Returns immediately;
    the pass runs in the background."""
    if rebuild:
        index.drop()
    started = index.ensure_fresh(force=True)
    return {"started": started, "rebuild": rebuild, "index": index.stats()}


@app.get("/api/sessions/{session_id}")
def api_session(session_id: str):
    detail = parser.get_session(session_id)
    if detail is None:
        if grokparser.has_session(session_id):
            detail = grokparser.get_session(session_id)   # read-only, JSON store
            if detail is None:
                raise HTTPException(status_code=404, detail="session not found")
            # read-only, but a tmux named after its id = a live REPL is running.
            if session_id in tmuxio.tmux_sessions():
                detail["live_tmux"] = detail["live"] = True
                detail["status"] = ("THINKING" if tmuxio.grok_working(session_id)
                                    else "WAITING")
                detail["error"] = tmuxio.error_lines().get(session_id)
            else:
                detail["live_tmux"] = detail["live"] = False
                detail["error"] = None
                if detail.get("status") == "THINKING":
                    detail["status"] = "WAITING"
            _apply_delegating(detail)
            titles = overrides.all_titles()
            if session_id in titles:
                detail["title"], detail["renamed"] = titles[session_id], True
            detail["description"] = descriptions.get(session_id)
            detail["bqr"] = bqr.get(session_id)
            detail["archived"] = archives.is_archived(session_id)
            detail["attention"] = attention.is_marked(session_id)
            detail["autonomy"] = autonomy.get(session_id)
            detail["projects"] = projects.projects_for(session_id)
            detail["task_count"] = tasks.pending_count(session_id)
            return detail
        if opencodeparser.has_session(session_id):
            detail = opencodeparser.get_session(session_id)  # read-only, sqlite
            if detail is None:
                raise HTTPException(status_code=404, detail="session not found")
            # read-only, but a tmux named after its id = a live REPL is running.
            if session_id in tmuxio.tmux_sessions():
                detail["live_tmux"] = detail["live"] = True
                _apply_opencode_live(detail, session_id)
                detail["error"] = tmuxio.error_lines().get(session_id)
            else:
                detail["live_tmux"] = detail["live"] = False
                detail["error"] = None
                if detail.get("status") == "THINKING":
                    detail["status"] = "WAITING"
            _apply_delegating(detail)
            titles = overrides.all_titles()
            if session_id in titles:
                detail["title"], detail["renamed"] = titles[session_id], True
            detail["description"] = descriptions.get(session_id)
            detail["bqr"] = bqr.get(session_id)
            detail["archived"] = archives.is_archived(session_id)
            detail["attention"] = attention.is_marked(session_id)
            detail["autonomy"] = autonomy.get(session_id)
            detail["projects"] = projects.projects_for(session_id)
            detail["task_count"] = tasks.pending_count(session_id)
            return detail
        if not agyparser.has_conversation(session_id):
            raise HTTPException(status_code=404, detail="session not found")
        live = session_id in tmuxio.tmux_sessions()
        if live:
            # Live agy: the pane is the in-sync truth and the .db history parse
            # (~1.4s of protobuf extraction over every step) would be thrown
            # away — so use the cheap cached summary for the header and parse
            # the pane for activities. One capture reused for events + status.
            detail = agyparser.get_summary(session_id) or {}
            full = tmuxio.capture_pane(session_id, history=5000)
            detail["activities"] = agyparser.parse_console(full)
            _agy_decorate_live(detail, session_id, full=full)
        else:
            detail = agyparser.get_conversation(session_id)   # full .db history
            if detail is None:
                raise HTTPException(status_code=404, detail="session not found")
            if detail.get("status") == "THINKING":
                detail["status"] = "WAITING"
        titles = overrides.all_titles()
        if session_id in titles:
            detail["title"], detail["renamed"] = titles[session_id], True
        detail["description"] = descriptions.get(session_id)
        detail["bqr"] = bqr.get(session_id)
        detail["archived"] = archives.is_archived(session_id)
        detail["attention"] = attention.is_marked(session_id)
        detail["autonomy"] = autonomy.get(session_id)
        detail["projects"] = projects.projects_for(session_id)
        return detail
    _decorate(detail, registry.web_mtimes(), runner.running_ids())
    detail["autonomy"] = autonomy.get(session_id)
    detail["projects"] = projects.projects_for(session_id)
    detail["bqr"] = bqr.get(session_id)
    # Cap the activity payload to the most recent slice — a long transcript can
    # ship megabytes of history the UI never shows (the history-limit selector
    # tops out at 100; new events stream in via /tail). Keeps page load fast.
    acts = detail.get("activities") or []
    if len(acts) > _DETAIL_ACT_CAP:
        detail["activities"] = acts[:_DETAIL_ACT_CAP]   # newest-first → keep head
        detail["activities_total"] = len(acts)
    return detail


# Statuses for which a "what's expected from you" summary makes sense:
# idle and the assistant spoke last (waiting on the user).
_WAITING_STATUSES = {"WAITING", "SITTING", "SLEEPING"}


@app.get("/api/sessions/{session_id}/status")
def api_status(session_id: str):
    """Cheap, cached summary (no activities) — for live header refresh on the
    detail page without re-parsing the full transcript each poll."""
    s = parser.get_summary(session_id)
    if s is None:
        if grokparser.has_session(session_id):
            s = grokparser.get_summary(session_id)
            if s is None:
                raise HTTPException(status_code=404, detail="session not found")
            if session_id in tmuxio.tmux_sessions():
                s["live_tmux"] = s["live"] = True
                s["status"] = ("THINKING" if tmuxio.grok_working(session_id)
                               else "WAITING")
                s["error"] = tmuxio.error_lines().get(session_id)
            elif s.get("status") == "THINKING":
                s["status"] = "WAITING"
            _apply_delegating(s)
            s["subagents"] = grokparser._subagents(grokparser.session_dir(session_id) or "")
            s["autonomy"] = autonomy.get(session_id)
            s["projects"] = projects.projects_for(session_id)
            t = overrides.get_title(session_id)
            if t:
                s["title"], s["renamed"] = t, True
            s["description"] = descriptions.get(session_id)
            s["bqr"] = bqr.get(session_id)
            return s
        if opencodeparser.has_session(session_id):
            s = opencodeparser.get_summary(session_id)
            if s is None:
                raise HTTPException(status_code=404, detail="session not found")
            if session_id in tmuxio.tmux_sessions():
                s["live_tmux"] = s["live"] = True
                _apply_opencode_live(s, session_id)
                s["error"] = tmuxio.error_lines().get(session_id)
            elif s.get("status") == "THINKING":
                s["status"] = "WAITING"
            _apply_delegating(s)
            s["subagents"] = opencodeparser.subagents(session_id)
            s["autonomy"] = autonomy.get(session_id)
            s["projects"] = projects.projects_for(session_id)
            t = overrides.get_title(session_id)
            if t:
                s["title"], s["renamed"] = t, True
            s["description"] = descriptions.get(session_id)
            s["bqr"] = bqr.get(session_id)
            return s
        s = agyparser._summarize(os.path.join(agyparser.CONV_DIR, f"{session_id}.db")) \
            if agyparser.has_conversation(session_id) else None
        if s is None:
            raise HTTPException(status_code=404, detail="session not found")
        # Live-aware: derive status from the pane so the header + poll cadence
        # (active → fast) track generation, not the stale db mtime.
        if session_id in tmuxio.tmux_sessions():
            _agy_decorate_live(s, session_id)
        elif s.get("status") == "THINKING":
            s["status"] = "WAITING"
        s["autonomy"] = autonomy.get(session_id)
        # The poll merges this over the loaded detail — send the real project
        # tags, otherwise an empty list wipes the header chips every tick.
        s["projects"] = projects.projects_for(session_id)
        t = overrides.get_title(session_id)   # keep the custom title on poll
        if t:
            s["title"], s["renamed"] = t, True
        s["description"] = descriptions.get(session_id)
        s["bqr"] = bqr.get(session_id)
        return s
    _decorate(s, registry.web_mtimes(), runner.running_ids())
    s["bqr"] = bqr.get(session_id)
    # The detail page merges this over the loaded detail on every poll, so the
    # sub-agent panel tracks a run as it happens. Affordable for one session;
    # the board deliberately gets the count only.
    path = parser.session_path(session_id)
    if path:
        s["subagents"] = subagents.current_task(
            subagents.for_session(
                path, set(s.get("open_agent_calls") or {}), deep=True),
            since=s.get("turn_started_at"),
            current_ids=set(s.get("current_agent_calls") or []))
    s["autonomy"] = autonomy.get(session_id)
    s["projects"] = projects.projects_for(session_id)
    return s


@app.get("/api/sessions/{session_id}/subagents/{agent_id}")
def api_subagent_transcript(session_id: str, agent_id: str):
    """One sub-agent run in full: what it was told, what it did, what it found.

    The roster answers "what did it farm out?"; this answers "what did that one
    actually do?" — which the main transcript cannot, because it only ever sees
    the one-line report the run handed back.

    opencode stores a run as a child session rather than as a file beside the
    parent's transcript, so it needs its own lookup. Without one every opencode
    run 404'd here and the detail view reported the transcript as gone, when in
    fact it had never been looked for in the right place.
    """
    if opencodeparser.has_session(session_id):
        run = opencodeparser.subagent_transcript(session_id, agent_id)
        if run is None:
            raise HTTPException(status_code=404, detail="sub-agent run not found")
        return run
    path = parser.session_path(session_id)
    if path is None:
        raise HTTPException(status_code=404, detail="session not found")
    run = subagents.transcript(path, agent_id)
    if run is None:
        raise HTTPException(status_code=404, detail="sub-agent run not found")
    return run


@app.get("/api/sessions/{session_id}/tail")
def api_tail(session_id: str, offset: int = Query(0)):
    """Incremental history: events written after byte `offset`. For live
    streaming on the detail page without re-parsing the whole transcript."""
    path = parser.session_path(session_id)
    if path is None:
        raise HTTPException(status_code=404, detail="session not found")
    activities, new_offset = parser.tail_activities(path, offset)
    return {"activities": activities, "offset": new_offset}


@app.get("/api/sessions/{session_id}/summary")
async def api_summary(session_id: str):
    """One-paragraph summary of what response the session is waiting for.

    Only generated when the session is idle-waiting and the assistant spoke
    last. Cached per waiting episode (keyed by transcript mtime).
    """
    detail = parser.get_session(session_id)
    if detail is None:
        # agy, grok + opencode stores are read-only — no LLM "what's expected" summary.
        if agyparser.has_conversation(session_id):
            return {"status": None, "summary": None, "reason": "agy (read-only)"}
        if grokparser.has_session(session_id):
            return {"status": None, "summary": None, "reason": "grok (read-only)"}
        if opencodeparser.has_session(session_id):
            return {"status": None, "summary": None, "reason": "opencode (read-only)"}
        raise HTTPException(status_code=404, detail="session not found")

    status = detail.get("status")
    if status in ("THINKING", parser.DELEGATING):
        return {"status": status, "summary": None, "reason": "still working"}
    if status not in _WAITING_STATUSES:
        return {"status": status, "summary": None, "reason": "not waiting"}

    # last assistant message = the turn that ended before the pause
    last_assistant = next(
        (a["text"] for a in detail.get("activities", [])
         if a.get("kind") == "assistant" and a.get("text", "").strip()),
        None,
    )
    if not last_assistant:
        return {"status": status, "summary": None, "reason": "no assistant message"}

    mtime = detail.get("mtime") or 0
    cached = summaries.get(session_id, mtime)
    if cached:
        return {"status": status, "summary": cached, "cached": True}

    text = await summarizer.generate(last_assistant)
    if not text:
        return {"status": status, "summary": None, "reason": "generation failed"}
    summaries.set(session_id, mtime, text)
    return {"status": status, "summary": text, "cached": False}


def _session_exists(session_id: str) -> bool:
    """A claude transcript, agy conversation, grok or opencode session exists."""
    return (parser.session_path(session_id) is not None
            or agyparser.has_conversation(session_id)
            or grokparser.has_session(session_id)
            or opencodeparser.has_session(session_id))


@app.post("/api/sessions/{session_id}/archive")
def api_archive(session_id: str):
    if not _session_exists(session_id):
        raise HTTPException(status_code=404, detail="session not found")
    archives.set_archived(session_id, True)
    return {"session_id": session_id, "archived": True}


@app.delete("/api/sessions/{session_id}/archive")
def api_unarchive(session_id: str):
    archives.set_archived(session_id, False)
    return {"session_id": session_id, "archived": False}


@app.post("/api/sessions/{session_id}/attention")
def api_mark_attention(session_id: str):
    """Manually pin this session to the Attention page (persists until unmarked)."""
    if not _session_exists(session_id):
        raise HTTPException(status_code=404, detail="session not found")
    attention.set_marked(session_id, True)
    return {"session_id": session_id, "attention": True}


@app.delete("/api/sessions/{session_id}/attention")
def api_unmark_attention(session_id: str):
    attention.set_marked(session_id, False)
    return {"session_id": session_id, "attention": False}


def _summary_by_id(session_id: str, titles: dict, arch_ids: set, marked: set,
                   live_ids: set) -> dict | None:
    """Board-shaped, decorated summary for one session (claude or agy), or None
    if it no longer exists. Used to render a project's member widgets."""
    summary = parser.get_summary(session_id)
    if summary is not None:
        _decorate(summary, registry.web_mtimes(), runner.running_ids(),
                  titles=titles, archived=arch_ids, live_ids=live_ids, marked=marked)
        summary["pending_approval"] = session_id in autonomy.human_gated_ids()
        summary["autonomy"] = autonomy.get(session_id)
        summary["task_count"] = tasks.pending_count(session_id)
        return summary
    if agyparser.has_conversation(session_id):
        s = agyparser.get_summary(session_id)
        if s is None:
            return None
        sid = s["session_id"]
        s["default_title"] = s["title"]
        if sid in titles:
            s["title"], s["renamed"] = titles[sid], True
        s["description"] = descriptions.get(sid)
        s["archived"] = sid in arch_ids
        s["attention"] = sid in marked
        s["autonomy"] = autonomy.get(sid)
        if sid in live_ids:
            _agy_decorate_live(s, sid)
        else:
            s["live_tmux"] = False
            if s.get("status") == "THINKING":
                s["status"] = "WAITING"
        s["task_count"] = tasks.pending_count(sid)
        return _apply_delegating(s)
    if grokparser.has_session(session_id):
        s = grokparser.get_summary(session_id)
        if s is None:
            return None
        sid = s["session_id"]
        s["default_title"] = s["title"]
        if sid in titles:
            s["title"], s["renamed"] = titles[sid], True
        s["description"] = descriptions.get(sid)
        s["archived"] = sid in arch_ids
        s["attention"] = sid in marked
        s["autonomy"] = autonomy.get(sid)
        if sid in live_ids:
            s["live_tmux"] = True
            _apply_grok_live(s, sid)
            s["error"] = tmuxio.error_lines().get(sid)
        else:
            s["live_tmux"] = False
            s["error"] = None
            if s.get("status") == "THINKING":
                s["status"] = "WAITING"
        s["task_count"] = tasks.pending_count(sid)
        return _apply_delegating(s)
    if opencodeparser.has_session(session_id):
        s = opencodeparser.get_summary(session_id)
        if s is None:
            return None
        sid = s["session_id"]
        s["default_title"] = s["title"]
        if sid in titles:
            s["title"], s["renamed"] = titles[sid], True
        s["description"] = descriptions.get(sid)
        s["archived"] = sid in arch_ids
        s["attention"] = sid in marked
        s["autonomy"] = autonomy.get(sid)
        if sid in live_ids:
            s["live_tmux"] = True
            _apply_opencode_live(s, sid)
            s["error"] = tmuxio.error_lines().get(sid)
        else:
            s["live_tmux"] = False
            s["error"] = None
            if s.get("status") == "THINKING":
                s["status"] = "WAITING"
        s["task_count"] = tasks.pending_count(sid)
        return _apply_delegating(s)
    return None


class ProjectBody(BaseModel):
    title: str = ""
    description: str = ""


@app.get("/api/projects")
def api_projects():
    """All projects with member counts (for the Projects page + tag picker).

    `running_count` is members with a live tmux REPL or a web run in flight.
    Projects with any running come first; the sort is stable, so ties keep
    newest-first.
    """
    live = tmuxio.tmux_sessions() | runner.running_ids()
    out = projects.list_projects()
    for p in out:
        p["running_count"] = sum(sid in live for sid in projects.sessions_for(p["id"]))
    out.sort(key=lambda p: -p["running_count"])
    return {"projects": out}


@app.post("/api/projects")
def api_create_project(body: ProjectBody):
    if not body.title.strip():
        raise HTTPException(status_code=400, detail="title is required")
    return projects.create_project(body.title, body.description)


@app.get("/api/projects/{pid}")
def api_project(pid: str):
    """Project header + its member sessions decorated as board widgets."""
    proj = projects.get_project(pid)
    if proj is None:
        raise HTTPException(status_code=404, detail="project not found")
    titles = overrides.all_titles()
    arch_ids = archives.archived_ids()
    marked = attention.marked_ids()
    live_ids = tmuxio.tmux_sessions()
    sessions = []
    for sid in projects.sessions_for(pid):
        s = _summary_by_id(sid, titles, arch_ids, marked, live_ids)
        if s is not None:
            sessions.append(s)
    sessions.sort(key=lambda x: x.get("mtime") or 0, reverse=True)
    proj["sessions"] = sessions
    return proj


@app.patch("/api/projects/{pid}")
def api_update_project(pid: str, body: ProjectBody):
    if not projects.update_project(pid, title=body.title, description=body.description):
        raise HTTPException(status_code=404, detail="project not found")
    return projects.get_project(pid)


@app.delete("/api/projects/{pid}")
def api_delete_project(pid: str):
    if not projects.delete_project(pid):
        raise HTTPException(status_code=404, detail="project not found")
    return {"id": pid, "deleted": True}


@app.post("/api/projects/{pid}/sessions/{session_id}")
def api_tag_session(pid: str, session_id: str):
    if not _session_exists(session_id):
        raise HTTPException(status_code=404, detail="session not found")
    if not projects.tag(session_id, pid):
        raise HTTPException(status_code=404, detail="project not found")
    return {"project_id": pid, "session_id": session_id, "tagged": True}


@app.delete("/api/projects/{pid}/sessions/{session_id}")
def api_untag_session(pid: str, session_id: str):
    projects.untag(session_id, pid)
    return {"project_id": pid, "session_id": session_id, "tagged": False}


class TaskBody(BaseModel):
    text: str = ""
    asked: bool = False


@app.get("/api/sessions/{session_id}/tasks")
def api_tasks(session_id: str, archived: bool = False):
    """Canned messages queued up for this session (nothing is sent yet).

    archived=true returns the archive instead of the active list."""
    return {"tasks": tasks.list_tasks(session_id, archived=archived)}


@app.post("/api/sessions/{session_id}/tasks")
def api_add_task(session_id: str, body: TaskBody):
    if not body.text.strip():
        raise HTTPException(status_code=400, detail="text is required")
    return tasks.add_task(session_id, body.text, asked=body.asked)


# --- Mailbox (M365, read-only) ----------------------------------------------
# Graph failures map to: 401 not signed in / not configured, 502 Graph or model.

def _mail_call_errors(e: Exception):
    if isinstance(e, m365.NotSignedIn):
        raise HTTPException(status_code=401, detail=str(e))
    if isinstance(e, m365.ItemGone):
        raise HTTPException(status_code=410, detail="This mail is no longer in Outlook "
                            "(moved or deleted). Mark it read to remove it here.")
    if isinstance(e, (m365.GraphError, RuntimeError, httpx.HTTPError)):
        raise HTTPException(status_code=502, detail=str(e) or "Graph unavailable")
    raise e


@app.get("/api/m365/status")
def api_m365_status():
    return m365.status()


@app.post("/api/m365/login")
async def api_m365_login():
    try:
        return await m365.start_login()
    except Exception as e:  # noqa: BLE001 — mapped to HTTP below
        _mail_call_errors(e)


class DeviceCodeBody(BaseModel):
    device_code: str


@app.post("/api/m365/login/poll")
async def api_m365_login_poll(body: DeviceCodeBody):
    try:
        return {"status": await m365.poll_login(body.device_code)}
    except Exception as e:  # noqa: BLE001
        _mail_call_errors(e)


@app.post("/api/m365/logout")
def api_m365_logout():
    m365.sign_out()
    return m365.status()


@app.get("/api/sessions/{session_id}/mail")
def api_mail_list(session_id: str):
    return emails.mailbox(session_id)


class PullBody(BaseModel):
    title: str = ""
    rescan: bool = False      # ignore last_pull once and look back 14 days


class KeywordsBody(BaseModel):
    keywords: list[str] = []


@app.put("/api/sessions/{session_id}/mail/keywords")
def api_mail_keywords(session_id: str, body: KeywordsBody):
    return {"keywords": emails.set_keywords(session_id, body.keywords)}


@app.post("/api/sessions/{session_id}/mail/pull")
async def api_mail_pull(session_id: str, body: PullBody):
    """Starts a background pull and returns its job at once; poll GET .../mail.
    Only subjects reach the model. See emails.pull."""
    try:
        return emails.start_pull(session_id, body.title, body.rescan)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


class FlagsBody(BaseModel):
    read: bool | None = None
    important: bool | None = None


@app.post("/api/sessions/{session_id}/mail/{key}/flags")
async def api_mail_flags(session_id: str, key: str, body: FlagsBody):
    """Read -> Outlook isRead, Important -> Outlook follow-up flag. Outlook goes
    first; the local flag follows only if Outlook took it, so they never disagree."""
    cur = _mail_or_404(session_id, key)
    try:
        if body.read is not None:
            await m365.set_read(cur["id"], body.read)
        if body.important is not None:
            await m365.set_flagged(cur["id"], body.important)
    except m365.ItemGone:
        if not body.read:
            raise HTTPException(status_code=410, detail="This mail is no longer in Outlook "
                                "(moved or deleted). Mark it read to remove it here.")
        emails.forget(session_id, key)   # gone from Outlook: read means drop it
        return {"email": None, "gone": True, "counts": emails.mailbox(session_id)["counts"]}
    except Exception as ex:  # noqa: BLE001
        _mail_call_errors(ex)
    e = emails.set_flags(session_id, key, body.read, body.important)
    if not e:
        raise HTTPException(status_code=404, detail="email not in this session's mailbox")
    return {"email": e, "counts": emails.mailbox(session_id)["counts"]}


@app.post("/api/sessions/{session_id}/mail/read-all")
async def api_mail_read_all(session_id: str):
    """Mark every unread email in this Mailbox read, Outlook first. Ones Outlook
    refuses stay unread here and are counted in `failed`."""
    unread = [e for e in emails.mailbox(session_id)["emails"] if not e.get("read")]
    gate = asyncio.Semaphore(3)   # Graph allows 4 concurrent per mailbox

    async def one(e):
        async with gate:
            try:
                await m365.set_read(e["id"], True)
                return e["key"], None
            except m365.ItemGone:
                emails.forget(session_id, e["key"])   # gone from Outlook: drop it
                return e["key"], "gone"
            except Exception as ex:  # noqa: BLE001
                return e["key"], str(ex) or type(ex).__name__

    results = await asyncio.gather(*map(one, unread))
    for key, err in results:
        if err is None:
            emails.set_flags(session_id, key, read=True)
    errors = [err for _, err in results if err and err != "gone"]
    return {"marked": len(results) - len(errors), "failed": len(errors),
            "error": errors[0] if errors else None,
            "counts": emails.mailbox(session_id)["counts"]}


@app.post("/api/sessions/{session_id}/mail/{key}/discuss")
async def api_mail_discuss(session_id: str, key: str):
    """Export .eml + attachments into the workspace's _email/ folder; returns the
    prompt the UI drops into the composer. Nothing goes to the model until sent.
    Then marks it Discussed (local only). Read/unread is left alone: the user
    marks it read when done, and that hides it."""
    e = _mail_or_404(session_id, key)
    cwd = parser.session_cwd(session_id)
    if not cwd or not os.path.isdir(cwd):
        raise HTTPException(status_code=400, detail="session has no workspace folder")
    try:
        out = await emails.discuss(e, cwd)
    except Exception as ex:  # noqa: BLE001
        _mail_call_errors(ex)
    out["email"] = emails.set_flags(session_id, key, discussed=True)   # read/unread left as is
    out["counts"] = emails.mailbox(session_id)["counts"]
    return out


def _mail_or_404(session_id: str, key: str) -> dict:
    e = emails.get(session_id, key)
    if e is None:
        raise HTTPException(status_code=404, detail="email not in this session's mailbox")
    return e


@app.get("/api/sessions/{session_id}/mail/{key}")
async def api_mail_open(session_id: str, key: str):
    """The body as Graph returns it (HTML). No model involved."""
    e = _mail_or_404(session_id, key)
    try:
        m = await m365.get_message(e["id"])
        atts = await m365.list_attachments(e["id"]) if e["has_attachments"] else []
    except Exception as ex:  # noqa: BLE001
        _mail_call_errors(ex)
    rcpt = lambda xs: [(x.get("emailAddress") or {}).get("address", "") for x in xs or []]  # noqa: E731
    return {**e, "to": rcpt(m.get("toRecipients")), "cc": rcpt(m.get("ccRecipients")),
            "body": (m.get("body") or {}).get("content", ""),
            "body_type": (m.get("body") or {}).get("contentType", "text"),
            "attachments": [{"name": a.get("name"), "size": a.get("size")}
                            for a in atts if not a.get("isInline")]}


@app.post("/api/sessions/{session_id}/mail/{key}/summarize")
async def api_mail_summarize(session_id: str, key: str):
    """Sends the body as plain text to the model. Attachments are never fetched here."""
    e = _mail_or_404(session_id, key)
    try:
        m = await m365.get_message(e["id"], as_text=True)
    except Exception as ex:  # noqa: BLE001
        _mail_call_errors(ex)
    text = f"Subject: {e['subject']}\nFrom: {e['from_name']} <{e['from_addr']}>\n\n" \
           + (m.get("body") or {}).get("content", "")
    out = await summarizer.summarize_email(text)
    if not out:
        raise HTTPException(status_code=502, detail="summary failed — try again")
    return emails.set_summary(session_id, key, out)


# Personal, so it lives in a gitignored file (HTML, appended to every draft).
_SIGNATURE_PATH = os.path.join(os.path.dirname(__file__), ".signature.html")
try:
    with open(_SIGNATURE_PATH, encoding="utf-8") as _f:
        DRAFT_SIGNATURE = _f.read().strip()
except FileNotFoundError:
    DRAFT_SIGNATURE = ""


class DraftBody(BaseModel):
    instruction: str
    reply_all: bool = True


@app.post("/api/sessions/{session_id}/mail/{key}/draft")
async def api_mail_draft(session_id: str, key: str, body: DraftBody):
    """Build the chat prompt that asks the SESSION to write the reply. The body
    text (no attachments) is saved to a file the session reads; the session then
    saves its reply through /draft-save. Nothing goes to a model until sent."""
    if not body.instruction.strip():
        raise HTTPException(status_code=400, detail="write an instruction first")
    e = _mail_or_404(session_id, key)
    try:
        m = await m365.get_message(e["id"], as_text=True)
    except Exception as ex:  # noqa: BLE001
        _mail_call_errors(ex)
    save = (f"http://127.0.0.1:{os.environ.get('PORT', '8765')}/api/sessions/{session_id}"
            f"/mail/{key}/draft-save?reply_all={'true' if body.reply_all else 'false'}")
    return {"prompt": emails.draft_prompt(e, (m.get("body") or {}).get("content", ""),
                                          body.instruction.strip(), body.reply_all, save)}


@app.post("/api/sessions/{session_id}/mail/{key}/draft-save")
async def api_mail_draft_save(session_id: str, key: str, request: Request,
                              reply_all: bool = True):
    """Save the session's reply (plain text body) UNSENT in Outlook Drafts, with
    the signature, on top of the quoted thread."""
    e = _mail_or_404(session_id, key)
    reply = (await request.body()).decode("utf-8", "replace").strip()
    if not reply:
        raise HTTPException(status_code=400, detail="empty reply")
    html = ('<div style="font-family:Aptos,Calibri,Arial,sans-serif;font-size:12pt">'
            + html_mod.escape(reply).replace("\n", "<br>") + "</div>" + DRAFT_SIGNATURE)
    try:
        d = await m365.create_reply_draft(e["id"], html, reply_all)
    except Exception as ex:  # noqa: BLE001
        _mail_call_errors(ex)
    emails.set_flags(session_id, key, drafted=True)
    return {"saved": "Outlook Drafts (not sent)", "web_link": d.get("web_link")}


@app.post("/api/sessions/{session_id}/mail/{key}/task")
async def api_mail_task(session_id: str, key: str):
    """Save attachments under ~/App/emails_attachment/ and queue a task citing them."""
    e = _mail_or_404(session_id, key)
    try:
        paths = await emails.save_attachments(e)
    except Exception as ex:  # noqa: BLE001
        _mail_call_errors(ex)
    return {"task": tasks.add_task(session_id, emails.task_text(e, paths)),
            "attachments": paths}


def _last_assistant_text(session_id: str) -> str | None:
    """The newest assistant message of a claude, grok, opencode, or agy session.

    Activities come back newest-first from every parser, so the first assistant
    entry with text is the turn the session stopped on."""
    detail = parser.get_session(session_id)
    if detail is None and grokparser.has_session(session_id):
        detail = grokparser.get_session(session_id)
    if detail is None and opencodeparser.has_session(session_id):
        detail = opencodeparser.get_session(session_id)
    if detail is None and agyparser.has_conversation(session_id):
        detail = agyparser.get_conversation(session_id)
    if detail is None:
        return None
    return next(
        (a["text"] for a in detail.get("activities", [])
         if a.get("kind") == "assistant" and (a.get("text") or "").strip()),
        None,
    )


class TaskGenBody(BaseModel):
    text: str = ""          # the assistant message to work from; "" = the latest


@app.post("/api/sessions/{session_id}/tasks/summarize")
async def api_task_summarize(session_id: str, body: TaskGenBody | None = None):
    """Queue a task written from an assistant message.

    The 📋 Task button on a message in the history posts that message's text;
    with no text the session's latest assistant message is used. Runs the same
    throwaway `claude --print` as the waiting summary, but with a prompt that
    produces the reply to send back, so the new task is ready to Ask (or edit)
    instead of being a recap. Not cached: it is an explicit button press.
    """
    last = (body.text.strip() if body and body.text.strip()
            else _last_assistant_text(session_id))
    if last is None:
        if not _session_exists(session_id):
            raise HTTPException(status_code=404, detail="session not found")
        raise HTTPException(status_code=409, detail="no assistant message yet")
    text = await summarizer.as_task(last)
    if not text:
        raise HTTPException(status_code=502, detail="could not summarize the last message")
    return tasks.add_task(session_id, text)


@app.patch("/api/sessions/{session_id}/tasks/{tid}")
def api_update_task(session_id: str, tid: str, body: TaskBody):
    text = body.text if body.text.strip() else None
    if text is None and not body.asked:
        raise HTTPException(status_code=400, detail="text is required")
    rec = tasks.update_task(session_id, tid, text=text, asked=body.asked)
    if rec is None:
        raise HTTPException(status_code=404, detail="task not found")
    return rec


class TaskMoveBody(BaseModel):
    delta: int = 0          # -1 = one place earlier, +1 = one place later


@app.post("/api/sessions/{session_id}/tasks/{tid}/move")
def api_move_task(session_id: str, tid: str, body: TaskMoveBody):
    """Reorder a task — its position is the sequence you'll ask them in."""
    if not body.delta:
        raise HTTPException(status_code=400, detail="delta must be non-zero")
    items = tasks.move_task(session_id, tid, body.delta)
    if items is None:
        raise HTTPException(status_code=404, detail="task not found")
    return {"tasks": items}


class TaskArchiveBody(BaseModel):
    archived: bool = True


@app.post("/api/sessions/{session_id}/tasks/{tid}/archive")
def api_archive_task(session_id: str, tid: str, body: TaskArchiveBody):
    """Move a task to the archive, or restore it to the active list."""
    rec = tasks.set_archived(session_id, tid, body.archived)
    if rec is None:
        raise HTTPException(status_code=404, detail="task not found")
    return rec


# Declared before /tasks/{tid} — routes match in order, so the other way round
# "archived" would be swallowed as a task id.
@app.delete("/api/sessions/{session_id}/tasks/archived")
def api_delete_archived(session_id: str):
    """Empty this session's task archive; active tasks are left alone."""
    return {"deleted": tasks.delete_archived(session_id)}


@app.delete("/api/sessions/{session_id}/tasks/{tid}")
def api_delete_task(session_id: str, tid: str):
    if not tasks.delete_task(session_id, tid):
        raise HTTPException(status_code=404, detail="task not found")
    return {"id": tid, "deleted": True}


class PinBody(BaseModel):
    text: str = ""
    kind: str = "assistant"     # which side of the conversation it came from
    ts: str | None = None       # timestamp of the original message, if known


@app.get("/api/sessions/{session_id}/pins")
def api_pins(session_id: str):
    """Messages bookmarked out of this session's history, newest first."""
    return {"pins": pins.list_pins(session_id)}


@app.post("/api/sessions/{session_id}/pins")
async def api_add_pin(session_id: str, body: PinBody):
    """Pin a message and queue the task that goes with it.

    A pin on its own is a bookmark you still have to act on, so pinning also
    writes a task: summarizer turns the pinned text into the follow-up message
    to send back, and the two records point at each other (pin.task_id /
    task.pin_id). The pin keeps the message verbatim — only the task is
    rewritten.

    The summarizer is best-effort. If it is unavailable or times out the task
    is queued with the pinned text itself, because a pin that silently produced
    nothing is worse than one that produced a task you have to edit.

    Re-pinning is still a no-op: an existing pin that already has a live task
    comes back untouched rather than stacking a second one.

    A session linked to a BQR also writes the pinned text onto that bid as a
    note (bqr.add_note). The bid record is where work on a tender is supposed
    to end up, and a pin is the moment you said this part matters — so the
    copy happens here rather than being a second thing to remember. Only a
    pin that is new writes a note, or every stray re-click would stack another
    paragraph on the opportunity. The tracker is best-effort for the same
    reason as bqr.link: a note that did not land is reported in
    `bqr_note_error`, never a failed pin.

    That note opens with a one-sentence headline, written by the same model
    that writes the task, because the tracker collapses a note to its first
    sentence — without one, every pinned note on a bid looks identical in the
    list. The headline is best-effort too; the note goes without it rather than
    waiting on a model that is not answering.
    """
    if not body.text.strip():
        raise HTTPException(status_code=400, detail="text is required")
    fresh = not any((p.get("text") or "").strip() == body.text.strip()
                    for p in pins.list_pins(session_id))
    rec = pins.add_pin(session_id, body.text, kind=body.kind, ts=body.ts)

    if fresh and bqr.get(session_id):
        rec = dict(rec)
        headline = await summarizer.as_note_headline(rec["text"], rec["kind"])
        try:
            out = bqr.add_note(session_id, rec["text"], rec["kind"],
                               rec.get("ts"), headline)
            rec["bqr_note"] = {"ref": out["ref"]}
            rec["bqr_note_error"] = None
        except (bqr.PresalesUnavailable, bqr.UnknownBqr, ValueError) as e:
            rec["bqr_note"] = None
            rec["bqr_note_error"] = str(e)

    tid = rec.get("task_id")
    if tid and any(t.get("id") == tid
                   for t in tasks.list_tasks(session_id)
                   + tasks.list_tasks(session_id, archived=True)):
        return rec

    text = await summarizer.as_pin_task(rec["text"], rec["kind"]) or rec["text"]
    task = tasks.add_task(session_id, text, pin_id=rec["id"])
    saved = pins.set_task(session_id, rec["id"], task["id"])
    # set_task re-reads the stored pin, which knows nothing about the note we
    # just wrote — carry that part of the answer across.
    return {**saved, **{k: v for k, v in rec.items()
                        if k.startswith("bqr_note")}} if saved else rec


# Declared before /pins/{pid} — routes match in order, so the other way round
# "all" would be swallowed as a pin id.
@app.delete("/api/sessions/{session_id}/pins/all")
def api_delete_all_pins(session_id: str):
    """Unpin everything for this session."""
    return {"deleted": pins.delete_all(session_id)}


@app.delete("/api/sessions/{session_id}/pins/{pid}")
def api_delete_pin(session_id: str, pid: str):
    if not pins.delete_pin(session_id, pid):
        raise HTTPException(status_code=404, detail="pin not found")
    return {"id": pid, "deleted": True}


class TitleBody(BaseModel):
    title: str = ""


@app.put("/api/sessions/{session_id}/title")
def api_set_title(session_id: str, body: TitleBody):
    """Set a custom title override (empty title reverts to the original)."""
    if not _session_exists(session_id):
        raise HTTPException(status_code=404, detail="session not found")
    overrides.set_title(session_id, body.title)
    return {"session_id": session_id, "title": overrides.get_title(session_id)}


@app.delete("/api/sessions/{session_id}/title")
def api_clear_title(session_id: str):
    """Remove the override, reverting to the transcript-derived title."""
    overrides.clear_title(session_id)
    return {"session_id": session_id, "title": None}


class DescriptionBody(BaseModel):
    description: str = ""


@app.put("/api/sessions/{session_id}/description")
def api_set_description(session_id: str, body: DescriptionBody):
    """Set your note about what this session is for (empty text clears it)."""
    if not _session_exists(session_id):
        raise HTTPException(status_code=404, detail="session not found")
    descriptions.set_description(session_id, body.description)
    return {"session_id": session_id, "description": descriptions.get(session_id)}


@app.delete("/api/sessions/{session_id}/description")
def api_clear_description(session_id: str):
    descriptions.clear(session_id)
    return {"session_id": session_id, "description": None}


# --- BQR link (Presales.AI) ------------------------------------------------
# Which bid this session is working. The stored link rides along in every
# detail/status payload (a local file read); everything that needs the bid
# itself goes through these, because that body lives in the tracker and is
# not worth caching here.

class BqrBody(BaseModel):
    ref: str = ""


class BqrUpdateBody(BaseModel):
    fields: dict = {}


@app.get("/api/bqr/refs")
def api_bqr_refs():
    """Every BQR ref the tracker knows — the modal's autocomplete."""
    try:
        return {"refs": bqr.refs(), "base_url": bqr.BASE_URL}
    except bqr.PresalesUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))


@app.get("/api/sessions/{session_id}/bqr")
def api_get_bqr(session_id: str):
    """The linked bid in full. A tracker that is down reports itself in
    `error` rather than failing the call — the link is still real."""
    return bqr.detail(session_id)


@app.put("/api/sessions/{session_id}/bqr")
def api_set_bqr(session_id: str, body: BqrBody):
    """Bind this session to a BQR ref (both ways — see bqr.link)."""
    if not _session_exists(session_id):
        raise HTTPException(status_code=404, detail="session not found")
    try:
        rec = bqr.link(session_id, body.ref)
    except bqr.UnknownBqr as e:
        raise HTTPException(status_code=404, detail=str(e))
    except bqr.PresalesUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))
    return {**bqr.detail(session_id), "remote_error": rec.get("remote_error")}


@app.delete("/api/sessions/{session_id}/bqr")
def api_clear_bqr(session_id: str):
    rec = bqr.unlink(session_id)
    return {"session_id": session_id, "linked": False,
            "was": rec.get("ref") if rec else None}


@app.post("/api/sessions/{session_id}/bqr/session")
def api_resync_bqr(session_id: str):
    """Re-point the linked bid's sessionId at this session.

    The link is set once, but a session id is not forever — a relaunch outside
    the dashboard, or a tracker that was down when the link was made, leaves
    Presales.AI holding an id that no longer answers. This writes the current
    one back; nothing else on the bid is touched.
    """
    try:
        out = bqr.resync(session_id)
    except bqr.UnknownBqr as e:
        raise HTTPException(status_code=404, detail=str(e))
    except bqr.PresalesUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))
    return {**bqr.detail(session_id),
            "changed": out["changed"], "was": out["was"]}


class BqrPromptBody(BaseModel):
    prompt: str = ""
    fields: dict = {}


@app.post("/api/sessions/{session_id}/bqr/apply")
async def api_apply_bqr(session_id: str, body: BqrPromptBody):
    """Change the linked bid from a written instruction. Additive only — see
    bqr.apply_prompt; anything that would clear a value comes back refused."""
    try:
        return await bqr.apply_prompt(session_id, body.prompt, body.fields)
    except bqr.UnknownBqr as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except bqr.PresalesUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))


@app.patch("/api/sessions/{session_id}/bqr")
def api_update_bqr(session_id: str, body: BqrUpdateBody):
    """Change the linked bid — remarks, dates, revenue, tender. Not status:
    that is Presales.AI's own board, and bqr.EDITABLE leaves it out."""
    try:
        return bqr.update(session_id, body.fields)
    except bqr.UnknownBqr as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except bqr.PresalesUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))


class SendBody(BaseModel):
    text: str
    permission_mode: str = "acceptEdits"


@app.post("/api/sessions/{session_id}/send")
async def api_send(session_id: str, body: SendBody):
    if parser.get_session(session_id) is None:
        raise HTTPException(status_code=404, detail="session not found")
    cwd = parser.session_cwd(session_id)

    async def event_stream():
        async for evt in runner.run_turn(
            session_id, body.text, cwd, body.permission_mode
        ):
            yield f"data: {json.dumps(evt)}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/sessions/{session_id}/tmux")
def api_tmux(session_id: str):
    """Live tmux screen + any pending permission prompt for this session.

    `prompt` is non-null only when the live REPL is sitting at a Yes/No/... gate
    that a human has to answer; one autonomy is about to answer is left out.
    """
    sdk = sdkio.state().get(session_id)
    if sdk:
        prompt = sdk["prompt"]
        if autonomy.will_answer(session_id, prompt):
            prompt = None
        return {"session_id": session_id, "has_tmux": True, "prompt": prompt,
                "spinner": sdk["spinner"] or None, "error": sdk["error"], "screen": None}
    is_agy = agyparser.has_conversation(session_id)
    is_opencode = not is_agy and opencodeparser.has_session(session_id)
    is_grok = not is_agy and not is_opencode and grokparser.has_session(session_id)
    # For agy, the console pane IS the conversation view (its .db store is lossy),
    # so capture full scrollback once and slice the visible frame from its tail
    # (gate/spinner/input live at the bottom) — one capture, not two.
    if is_agy:
        full = tmuxio.capture_pane(session_id, history=5000)
        if full is None:
            return {"session_id": session_id, "has_tmux": False, "prompt": None, "screen": None}
        screen = "\n".join(full.splitlines()[-60:])
    else:
        screen = tmuxio.capture_pane(session_id)
        if screen is None:
            return {"session_id": session_id, "has_tmux": False, "prompt": None, "screen": None}
        full = screen
    # Neither agy nor opencode gates are numbered menus — each has its own
    # parser. opencode's marks the selected option by colour alone, so its
    # parser re-captures the pane with ANSI kept (see tmuxio.opencode_pending).
    if is_agy:
        prompt = agyparser.parse_gate(screen)
    elif is_opencode:
        prompt = tmuxio.opencode_pending(session_id)
    elif is_grok:
        prompt = tmuxio.parse_grok_ask(screen)
    else:
        prompt = None
    if prompt is None and not is_opencode and not is_grok:
        prompt = tmuxio.parse_prompt(screen)
    # The watcher doesn't read opencode's tmux gates, so those always show.
    if not is_opencode and autonomy.will_answer(session_id, prompt):
        prompt = None
    # opencode's spinner is bare animated dots — no "what it's thinking" text to
    # lift out of it, so it stays empty rather than showing noise.
    if is_agy:
        spinner = agyparser.spinner_line(screen)
    elif is_opencode:
        spinner = None
    else:
        spinner = tmuxio.spinner_line(screen)
    # Error/retry banner off the *visible* frame only, so it disappears from the
    # response as soon as the REPL recovers (see tmuxio.error_line).
    return {
        "session_id": session_id,
        "has_tmux": True,
        "prompt": prompt,
        "spinner": spinner,
        "error": tmuxio.error_line(screen),
        "screen": full or screen,
    }


PASTE_DIR = os.path.expanduser("~/.claude_dashboard_pastes")
_PASTE_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif",
              "image/webp": "webp"}
_MAX_PASTE_BYTES = 20 * 1024 * 1024


class PasteBody(BaseModel):
    data: str           # base64 (with or without data: URI prefix)
    mime: str = "image/png"


@app.post("/api/sessions/{session_id}/paste")
def api_paste(session_id: str, body: PasteBody):
    """Save a pasted image to disk and return its path.

    The path is meant to be typed into the live REPL — Claude Code reads image
    files referenced by path in the prompt.
    """
    ext = _PASTE_EXT.get(body.mime)
    if ext is None:
        raise HTTPException(status_code=415, detail="unsupported image type")
    raw = body.data.split(",", 1)[-1]   # tolerate a data: URI prefix
    try:
        blob = base64.b64decode(raw, validate=True)
    except (ValueError, Exception):
        raise HTTPException(status_code=400, detail="bad base64")
    if not blob or len(blob) > _MAX_PASTE_BYTES:
        raise HTTPException(status_code=413, detail="image too large or empty")
    os.makedirs(PASTE_DIR, exist_ok=True)
    name = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.{ext}"
    path = os.path.join(PASTE_DIR, name)
    with open(path, "wb") as f:
        f.write(blob)
    return {"path": path, "bytes": len(blob)}


class StartBody(BaseModel):
    launcher: str       # the `key` of one of this session's launchers


@app.post("/api/sessions/{session_id}/start")
def api_start(session_id: str, body: StartBody):
    """Bring an offline session back with one of its launchers. The browser
    names a launcher; the script path always comes from our own list."""
    if summary := parser.get_summary(session_id):
        choices = models.launchers()
    elif agyparser.has_conversation(session_id):
        summary, choices = agyparser.get_summary(session_id), models.agy_launchers()
    elif grokparser.has_session(session_id):
        summary, choices = grokparser.get_summary(session_id), models.grok_launchers()
    elif opencodeparser.has_session(session_id):
        summary, choices = opencodeparser.get_summary(session_id), models.opencode_launchers()
    if not summary:
        raise HTTPException(status_code=404, detail="session not found")
    script = next((c["script"] for c in choices if c["key"] == body.launcher), None)
    if script is None:
        raise HTTPException(status_code=400, detail="unknown launcher for this session")
    if tmuxio.has_session(session_id):
        return {"ok": True, "already": True}
    cwd = summary.get("cwd")
    if not cwd or not os.path.isdir(cwd):
        raise HTTPException(status_code=409, detail=f"project folder not found: {cwd}")
    result = models.launch(script, session_id, cwd)
    if not result["ok"]:
        raise HTTPException(status_code=409, detail=result["error"])
    return result


@app.post("/api/sessions/{session_id}/open-folder")
def api_open_folder(session_id: str):
    """Show the session's project folder in Finder. The path comes from the
    session's own record, never from the browser."""
    summary = parser.get_summary(session_id)
    if summary is None:
        for p, known in ((agyparser, agyparser.has_conversation),
                         (grokparser, grokparser.has_session),
                         (opencodeparser, opencodeparser.has_session)):
            if known(session_id):
                summary = p.get_summary(session_id)
                break
    if not summary:
        raise HTTPException(status_code=404, detail="session not found")
    cwd = summary.get("cwd")
    if not cwd or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        raise HTTPException(status_code=409, detail=f"project folder not found: {cwd}")
    # -a Finder: a folder named *.app must be shown, not launched.
    r = subprocess.run(["/usr/bin/open", "-a", "Finder", cwd],
                       capture_output=True, text=True, timeout=10)
    if r.returncode:
        raise HTTPException(status_code=500, detail=r.stderr.strip() or "could not open Finder")
    return {"ok": True}


@app.get("/api/launchers")
def api_launchers():
    """Launch scripts the start popup offers, by session type."""
    return {"launchers": models.launchers(), "agy": models.agy_launchers(),
            "grok": models.grok_launchers(),
            "opencode": models.opencode_launchers()}


@app.post("/api/sessions/{session_id}/usage")
def api_usage(session_id: str):
    """Run /usage in the live REPL and return its cost/limits panel. Routes to
    agy's Models & Quota screen or Claude Code's usage panel by session type.

    A session running an Ollama-hosted model (`…:cloud`) is the exception: the
    quota that matters is the ollama.com account's, not Claude Code's, so it
    comes from ollama.com and needs no live REPL."""
    summary = parser.get_summary(session_id)
    if summary and ollamausage.is_cloud_model(summary.get("model")):
        result = ollamausage.usage()
    elif grokparser.has_session(session_id):
        # Live → run /usage in the grok REPL and capture it; offline → the
        # on-disk signals.json snapshot.
        if session_id in tmuxio.tmux_sessions():
            result = tmuxio.grok_usage(session_id)
        else:
            result = grokparser.usage_text(session_id)
    elif opencodeparser.has_session(session_id):
        # opencode has no /usage command, but it records cost + tokens per
        # session in its db, so the panel is built from there. An Ollama-hosted
        # model defers to the ollama.com quota for the same reason as above.
        oc = opencodeparser.get_summary(session_id)
        if oc and ollamausage.is_cloud_model(oc.get("model")):
            result = ollamausage.usage()
        else:
            result = opencodeparser.usage_text(session_id)
    elif agyparser.has_conversation(session_id):
        result = tmuxio.agy_usage(session_id)
    else:
        result = tmuxio.usage(session_id)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error", "usage failed"))
    return result


@app.get("/api/agy/models")
def api_agy_models():
    """The models the agy CLI offers (for the switch-model picker)."""
    return {"models": agyparser.model_options()}


class AgyModelBody(BaseModel):
    model: str


@app.post("/api/sessions/{session_id}/agy-model")
def api_agy_set_model(session_id: str, body: AgyModelBody):
    """Switch a live agy session's model via its /model picker (saved by agy)."""
    result = tmuxio.agy_set_model(session_id, body.model)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error", "set model failed"))
    return result


class AgyAnswerBody(BaseModel):
    action: str          # approve | manage | reject


@app.post("/api/sessions/{session_id}/agy-answer")
def api_agy_answer(session_id: str, body: AgyAnswerBody):
    """Answer an agy approval gate via its key chord (approve=C-k, manage=M-j,
    reject=Esc)."""
    result = tmuxio.agy_answer(session_id, body.action)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error", "agy answer failed"))
    return result


@app.post("/api/sessions/{session_id}/interrupt")
def api_interrupt(session_id: str):
    """Stop the current turn on the live REPL (sends Esc)."""
    result = tmuxio.interrupt(session_id)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error", "interrupt failed"))
    return result


@app.post("/api/sessions/{session_id}/kill")
def api_kill(session_id: str):
    """Shut down the live tmux session (ends its Claude REPL). Irreversible."""
    result = tmuxio.kill(session_id)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error", "kill failed"))
    return result


@app.post("/api/tmux/kill-all")
def api_kill_all():
    """Shut down every live tmux session (ends all their REPLs). Irreversible."""
    live = tmuxio.tmux_sessions()
    killed, failed = [], []
    for sid in live:
        (killed if tmuxio.kill(sid).get("ok") else failed).append(sid)
    return {"killed": killed, "failed": failed, "count": len(killed)}


class SayBody(BaseModel):
    text: str


def _say_any(session_id: str, text: str) -> dict:
    """Type into a live REPL with the method its session type needs."""
    # grok's editor debounces keystrokes — a plain type+Enter often lands the
    # Enter as a newline instead of a submit. grok_say settles + verifies.
    if grokparser.has_session(session_id):
        return tmuxio.grok_say(session_id, text)
    if opencodeparser.has_session(session_id):
        return tmuxio.opencode_say(session_id, text)
    return tmuxio.say(session_id, text)


def _session_idle(session_id: str) -> bool:
    """True when a line typed now starts a new turn: the session is live, not
    generating, not showing a prompt, and nobody is halfway through typing."""
    if session_id not in tmuxio.tmux_sessions():
        return False
    if opencodeparser.has_session(session_id):
        return not (tmuxio.opencode_working(session_id)
                    or tmuxio.opencode_pending(session_id)
                    or tmuxio.opencode_composer_has_text(session_id))
    return not (session_id in tmuxio.working_ids() | tmuxio.pending_ids()
                or tmuxio._composer_has_text(session_id))


@app.post("/api/sessions/{session_id}/say")
def api_say(session_id: str, body: SayBody):
    """Type a message into the live tmux REPL (continuous conversation).

    Use this for sessions running in tmux instead of /send (which forks a
    separate headless `claude --resume`).
    """
    result = _say_any(session_id, body.text)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error", "say failed"))
    return result


class AnswerBody(BaseModel):
    choice: int
    text: str = ""
    gate: str = ""                     # prompt id, on SDK sessions


@app.post("/api/sessions/{session_id}/answer")
def api_answer(session_id: str, body: AnswerBody):
    """Answer a live permission prompt by selecting a numbered option.

    For a "No, and tell Claude what to do differently" option, include `text`
    to type the follow-up guidance after selecting it.

    opencode's gate is a horizontal row of options; picking "Reject" there opens
    a box asking what to do instead, and `text` is typed into it.

    grok's `ask_user_question` card is not a permission gate but the same shape:
    each row has its own key (1-9 then a-f, `z` for the free-text row), so the
    choice number is mapped back to that key. `text` fills the free-text row.
    """
    if opencodeparser.has_session(session_id):
        result = tmuxio.opencode_answer(session_id, body.choice, body.text, gate_id=body.gate)
    elif grokparser.has_session(session_id):
        result = tmuxio.grok_answer(session_id, body.choice, body.text)
    else:
        result = tmuxio.answer(session_id, body.choice, body.text, gate_id=body.gate)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error", "answer failed"))
    return result


class AnswerMultiBody(BaseModel):
    nums: list[int] = []
    gate: str = ""


@app.post("/api/sessions/{session_id}/answer-multi")
def api_answer_multi(session_id: str, body: AnswerMultiBody):
    """Answer a live multiSelect (checkbox) question: tick `nums`, then Submit.

    A digit only toggles a checkbox in that widget, so this can't go through
    /answer — it ticks each option, walks the cursor to Submit, and confirms.

    opencode has the same widget with different keys: no Submit row to walk to,
    Tab instead carries the wizard to its Review page, so it gets its own path.
    """
    if opencodeparser.has_session(session_id):
        result = tmuxio.opencode_answer_multi(session_id, body.nums, gate_id=body.gate)
    else:
        result = tmuxio.answer_multi(session_id, body.nums, gate_id=body.gate)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error", "answer failed"))
    return result


class CompactBody(BaseModel):
    instructions: str = ""


@app.post("/api/sessions/{session_id}/compact")
def api_compact(session_id: str, body: CompactBody = CompactBody()):
    """Run /compact on the live tmux REPL to shrink its context window.

    Optional `instructions` focus what the summary keeps.

    grok has its own /compact and the same command shape, so it only needs the
    grok submit path — its editor debounces keystrokes and swallows an Enter
    sent too soon after the text (see tmuxio.grok_say).

    opencode compacts too, but on its own terms. It takes no focus
    instructions — `/compact keep the auth details` matches no command there and
    is sent to the model as an ordinary prompt, growing the context this was
    called to shrink — so instructions are refused rather than silently dropped.
    And it is driven by its key binding instead of the composer, for the reasons
    in tmuxio.opencode_compact.
    """
    if opencodeparser.has_session(session_id):
        if body.instructions.strip():
            raise HTTPException(
                status_code=400,
                detail="opencode's compaction takes no instructions — "
                       "call compact with none to shrink the context")
        result = tmuxio.opencode_compact(session_id)
        if not result.get("ok"):
            raise HTTPException(status_code=409,
                                detail=result.get("error", "compact failed"))
        return result
    if grokparser.has_session(session_id):
        cmd = "/compact"
        if body.instructions.strip():
            cmd += " " + body.instructions.strip()
        result = tmuxio.grok_say(session_id, cmd)
    else:
        result = tmuxio.compact(session_id, body.instructions)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error", "compact failed"))
    return result


@app.post("/api/sessions/{session_id}/reset")
def api_reset(session_id: str):
    """Start a fresh conversation on the live REPL, following it to its new id.

    /clear (Claude Code) and /new (grok) start that conversation under a *new*
    session id while the tmux session keeps the old name — which is what
    silently strands the dashboard (see tmuxio.reset / tmuxio.grok_reset). Here
    we run it, learn the new id, rename the tmux onto
    it, then carry the things that describe the *work* rather than the
    conversation — your title, your note, your still-pending to-dos, project
    tags, autonomy level, and its place in the To-do inbox — across to it.

    Then we retire the old id: unpinned by the same migration, any tmux still
    answering to that name killed, and archived. It's a frozen stub transcript
    from here on, and leaving it in the inbox and on the board alongside its own
    continuation is how you end up driving the dead half of a session. The
    caller gets the new id and should navigate there.

    opencode takes the same trip by a different road. Its /new writes no
    session row until the new conversation's first turn lands, so there is no
    id to follow at reset time; we mint the session up front through opencode's
    own server and relaunch the pane onto it instead (tmuxio.opencode_reset).
    The one visible difference is that opencode's REPL restarts.

    Not available for agy: its conversations aren't identified by anything it
    creates on reset, so there'd be no new id to follow.
    """
    if agyparser.has_conversation(session_id):
        raise HTTPException(status_code=400, detail="reset is not available for agy")
    if opencodeparser.has_session(session_id):
        spec = opencodeparser.launch_spec(session_id)
        if not spec:
            raise HTTPException(status_code=404, detail="session not found")
        result = tmuxio.opencode_reset(session_id, spec["cwd"], spec["model"])
    elif grokparser.has_session(session_id):
        # grok keys sessions by directory, so the thing to watch is the
        # project's folder — the parent of this session's own.
        sdir = grokparser.session_dir(session_id)
        if not sdir:
            raise HTTPException(status_code=404, detail="session not found")
        result = tmuxio.grok_reset(session_id, os.path.dirname(sdir))
    else:
        path = parser.session_path(session_id)
        if not path:
            raise HTTPException(status_code=404, detail="session not found")
        result = tmuxio.reset(session_id, os.path.dirname(path))
    new_id = result.get("session_id")
    # Migrate on any run that produced a new id, even a failed rename — the
    # conversation moved regardless, and leaving the state on the dead id is
    # the exact loss this endpoint exists to prevent.
    if new_id and new_id != session_id:
        for store in (overrides, descriptions, tasks, pins, projects, autonomy,
                      attention, workflows, budgets, bqr, emails):
            store.rekey(session_id, new_id)
    if not result.get("ok"):
        # Retiring the old id is deliberately *not* done here. A failed rename
        # means the live REPL still answers to the old name, and archiving or
        # killing that would take a working session out from under you.
        raise HTTPException(status_code=409, detail=result.get("error", "reset failed"))
    # The rename landed, so the REPL is under new_id and anything still called
    # old_id is a stale leftover — kill is a no-op in the normal case.
    tmuxio.kill(session_id)
    archives.set_archived(session_id, True)
    return result


# ---------------------------------------------------------------------------
# Triage — the single inbox of sessions that need you (gated or WAITING),
# longest-waiting first. Includes the live prompt so the view can answer inline.
# ---------------------------------------------------------------------------
@app.get("/api/triage")
def api_triage():
    arch_ids = archives.archived_ids()
    data = parser.list_sessions(limit=None, archived_ids=arch_ids,
                                archived_mode="exclude")
    gated = autonomy.human_gated_ids()
    live_tmux = tmuxio.tmux_sessions()
    marked = attention.marked_ids()
    web_mtimes, running, titles = registry.web_mtimes(), runner.running_ids(), overrides.all_titles()
    levels = autonomy.all()
    proj_map = projects.tags_by_session()
    task_counts = tasks.counts_by_session()
    wf_map = workflows.bindings_by_session()
    caps = budgets.all_caps()
    out = []
    for s in data["sessions"]:
        sid = s["session_id"]
        is_gated = sid in gated
        is_live = sid in live_tmux
        is_marked = sid in marked
        # Attention page = only live tmux sessions plus ones the user manually
        # pinned. (A gated session always has a live REPL, so it's covered.)
        if not (is_live or is_marked):
            continue
        _decorate(s, web_mtimes, running, titles, arch_ids,
                  live_ids=live_tmux, marked=marked, caps=caps)
        s["pending_approval"] = is_gated
        s["autonomy"] = levels.get(sid, autonomy.DEFAULT)
        s["prompt"] = tmuxio.pending(sid) if is_gated else None
        s["projects"] = proj_map.get(sid, [])
        s["task_count"] = task_counts.get(sid, 0)
        s["workflow"] = wf_map.get(sid)
        out.append(s)

    # Include agy conversations that are live or manually pinned.
    for s in _agy_summaries(titles, arch_ids, marked, "exclude", live_tmux):
        if not (s["live_tmux"] or s["attention"]):
            continue
        if s.get("pending_approval"):
            s["prompt"] = tmuxio.pending(s["session_id"])
        s["projects"] = proj_map.get(s["session_id"], [])
        s["task_count"] = task_counts.get(s["session_id"], 0)
        s["workflow"] = wf_map.get(s["session_id"])
        out.append(s)

    # Include grok sessions that are live (tmux running) or manually pinned.
    # _grok_summaries already set pending_approval off the live pane, so a
    # session parked on a question card only needs the card read out.
    for s in _grok_summaries(titles, arch_ids, marked, "exclude", live_tmux):
        if not (s["live_tmux"] or s["attention"]):
            continue
        if s.get("pending_approval"):
            s["prompt"] = tmuxio.grok_pending(s["session_id"])
        s["projects"] = proj_map.get(s["session_id"], [])
        s["task_count"] = task_counts.get(s["session_id"], 0)
        s["workflow"] = wf_map.get(s["session_id"])
        out.append(s)

    # Include opencode sessions that are live (tmux running) or manually pinned.
    # _opencode_summaries already set pending_approval off the live pane, so a
    # gated one only needs its prompt read out of opencode's own gate widget.
    for s in _opencode_summaries(titles, arch_ids, marked, "exclude", live_tmux):
        if not (s["live_tmux"] or s["attention"]):
            continue
        if s.get("pending_approval"):
            s["prompt"] = tmuxio.opencode_pending(s["session_id"])
        s["projects"] = proj_map.get(s["session_id"], [])
        s["task_count"] = task_counts.get(s["session_id"], 0)
        s["workflow"] = wf_map.get(s["session_id"])
        out.append(s)

    # Gated (needs-approval) always on top; otherwise A→Z by title.
    out.sort(key=lambda x: (not x.get("pending_approval", False),
                            (x.get("title") or "").lower()))
    return {"sessions": out, "total": len(out),
            "autonomy_paused": autonomy.is_paused()}


# ---------------------------------------------------------------------------
# Autonomy — per-session trust level + a global pause kill switch.
# ---------------------------------------------------------------------------
@app.get("/api/autonomy")
def api_autonomy():
    return {"levels": autonomy.all(), "paused": autonomy.is_paused(),
            "env_disabled": autonomy.env_disabled(), "options": list(autonomy.LEVELS)}


class AutonomyBody(BaseModel):
    level: str


@app.put("/api/sessions/{session_id}/autonomy")
def api_set_autonomy(session_id: str, body: AutonomyBody):
    if body.level not in autonomy.LEVELS:
        raise HTTPException(status_code=400,
                            detail=f"level must be one of {autonomy.LEVELS}")
    autonomy.set(session_id, body.level)
    return {"session_id": session_id, "autonomy": body.level}


class PauseBody(BaseModel):
    paused: bool


@app.post("/api/autonomy/pause")
def api_autonomy_pause(body: PauseBody):
    return {"paused": autonomy.set_paused(body.paused),
            "env_disabled": autonomy.env_disabled()}


# ---------------------------------------------------------------------------
# Cost — what the fleet has spent, and the caps it runs under.
# ---------------------------------------------------------------------------
@app.get("/api/cost")
def api_cost(group: str = Query("project"), days: int = Query(30),
             archived: str | None = Query(None),
             start: str | None = Query(None), end: str | None = Query(None),
             project: str | None = Query(None), model: str | None = Query(None)):
    """Fleet spend, grouped.

    `group` is project, model, day or all. Every group carries `priced`:
    False means some of its sessions run on a subscription or locally, so the
    dollar figure is only the metered part — the token count is the whole of
    it.

    `start` / `end` (YYYY-MM-DD, inclusive, UTC) cut every figure to spend
    inside that range; `project` / `model` keep only matching sessions.
    `filters` lists every project and model, so the page can offer them.
    """
    group = (group or "project").lower()
    if group not in ("project", "model", "day", "all"):
        raise HTTPException(status_code=400,
                            detail="group must be project, model, day or all")
    for d in (start, end):
        try:
            if d:
                datetime.date.fromisoformat(d)
        except ValueError:
            raise HTTPException(status_code=400, detail="dates must be YYYY-MM-DD")
    if start and end and start > end:
        raise HTTPException(status_code=400, detail="start is after end")
    arch_ids = archives.archived_ids()
    mode = "all" if (archived or "").lower() in ("1", "true", "include", "yes") \
        else "exclude"
    sessions = parser.list_sessions(limit=None, archived_ids=arch_ids,
                                    archived_mode=mode)["sessions"]
    filters = {
        "projects": sorted({s.get("project") or s.get("cwd") or "(unknown)" for s in sessions}),
        "models": sorted({s.get("model") or "(unknown)" for s in sessions}),
    }
    if project:
        sessions = [s for s in sessions if (s.get("project") or s.get("cwd") or "(unknown)") == project]
    if model:
        sessions = [s for s in sessions if (s.get("model") or "(unknown)") == model]
    out = ledger.rollup(ledger.window(sessions, start, end) if start or end else sessions)
    if group in ("day", "all"):
        out["by_day"] = ledger.by_day(sessions, days=max(0, days), start=start, end=end)
    if group == "project":
        out.pop("by_model", None)
    elif group == "model":
        out.pop("by_project", None)
    if group == "day":
        out.pop("by_project", None)
        out.pop("by_model", None)
    out["days"] = days
    out["filters"] = filters
    out["budgets"] = budgets.state()
    return out


@app.get("/api/sessions/{session_id}/budget")
def api_get_budget(session_id: str):
    summary = parser._summary_for_id(session_id)
    cap = budgets.get(session_id)
    if not summary:
        return {"session_id": session_id, "cap": cap, "usd": 0.0,
                "over": False, "priced": False}
    out = budgets.over(summary, cost=ledger.for_family(summary), cap=cap)
    out["session_id"] = session_id
    out["enforced"] = budgets.was_enforced(session_id)
    return out


class BudgetBody(BaseModel):
    # None or 0 clears the cap. A cap is dollars, not tokens: tokens don't
    # compare across models, so a token ceiling would mean a different amount
    # of work on every one.
    cap: float | None = None


@app.put("/api/sessions/{session_id}/budget")
def api_set_budget(session_id: str, body: BudgetBody):
    cap = budgets.set_cap(session_id, body.cap)
    return {"session_id": session_id, "cap": cap}


@app.get("/api/budget/fleet")
def api_get_fleet_budget():
    return budgets.state()


@app.put("/api/budget/fleet")
def api_set_fleet_budget(body: BudgetBody):
    cap = budgets.set_fleet_cap(body.cap)
    return {"fleet_cap": cap, "enabled": budgets.enabled()}


@app.get("/api/prices")
def api_prices():
    """The rate table in force, so the cost page can say where a number came
    from rather than just showing it."""
    return {"rates": prices.table(), "builtin": prices.RATES,
            "classes": [prices.METERED, prices.SUBSCRIPTION,
                        prices.LOCAL, prices.UNKNOWN]}


# ---------------------------------------------------------------------------
# Dispatch — spawn a brand-new Claude session for a task, in tmux.
# ---------------------------------------------------------------------------
class DispatchBody(BaseModel):
    cwd: str
    prompt: str
    model: str = "opus"
    autonomy: str = "manual"


@app.post("/api/dispatch")
def api_dispatch(body: DispatchBody):
    if body.autonomy not in autonomy.LEVELS:
        raise HTTPException(status_code=400,
                            detail=f"autonomy must be one of {autonomy.LEVELS}")
    result = tmuxio.dispatch(body.cwd, body.prompt, model=body.model)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error", "dispatch failed"))
    sid = result["session_id"]
    if body.autonomy != autonomy.DEFAULT:
        autonomy.set(sid, body.autonomy)
    result["autonomy"] = body.autonomy
    return result


# ---------------------------------------------------------------------------
# Relay — structured session-to-session messaging over the file bus.
# ---------------------------------------------------------------------------
@app.get("/api/relay/sources")
def api_relay_sources():
    """Live tmux sessions usable as a relay sender, with best-effort titles."""
    live = tmuxio.tmux_sessions()
    titles = overrides.all_titles()
    data = parser.list_sessions(limit=None)
    known = {s["session_id"]: s for s in data["sessions"]}
    out = []
    for sid in sorted(live):
        s = known.get(sid, {})
        out.append({
            "session_id": sid,
            "title": titles.get(sid) or s.get("title") or s.get("cwd") or sid[:8],
        })
    return {"sources": out}


class RelayBody(BaseModel):
    from_id: str
    to_id: str
    message: str


@app.post("/api/relay")
def api_relay(body: RelayBody):
    result = tmuxio.relay(body.from_id, body.to_id, body.message)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("error", "relay failed"))
    return result


# ---------------------------------------------------------------------------
# Workflows — named shortcuts to n8n agents (see server/workflows.py).
# ---------------------------------------------------------------------------
class WorkflowBody(BaseModel):
    title: str = ""


class WorkflowDocBody(BaseModel):
    title: str | None = None
    agent_id: str | None = None
    instructions: str | None = None


_MAX_YAML_BYTES = 1024 * 1024


class ImportBody(BaseModel):
    yaml: str = ""


@app.get("/api/n8n/status")
def api_n8n_status():
    """online, offline or not_configured, with the reason."""
    ls = n8n.listing()
    return {"state": ls["state"], "error": ls["error"]}


@app.get("/api/n8n/agents")
def api_n8n_agents():
    """Flows a workflow can use, plus the tagged ones that break the contract."""
    return n8n.listing()


class N8nCallBody(BaseModel):
    run_id: str
    agent_id: str
    input: str


class N8nApproveBody(BaseModel):
    input: str | None = None


class N8nRejectBody(BaseModel):
    reason: str = ""


@app.exception_handler(n8n_calls.CallError)
async def _n8n_call_error(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=exc.status)


@app.post("/api/n8n/calls")
def api_n8n_create_call(body: N8nCallBody):
    """A session asks for an agent. The call waits for the operator."""
    c = n8n_calls.create(body.run_id, body.agent_id, body.input)
    return {"call_id": c["call_id"], "status": c["status"]}


@app.get("/api/n8n/calls/{call_id}")
def api_n8n_call(call_id: str):
    return n8n_calls.result(call_id)


@app.post("/api/n8n/calls/{call_id}/approve")
def api_n8n_approve(call_id: str, body: N8nApproveBody | None = None):
    c = n8n_calls.approve(call_id, body.input if body else None)
    return {"call_id": call_id, "status": c["status"]}


@app.post("/api/n8n/calls/{call_id}/reject")
def api_n8n_reject(call_id: str, body: N8nRejectBody | None = None):
    c = n8n_calls.reject(call_id, body.reason if body else "")
    return {"call_id": call_id, "status": c["status"]}


@app.get("/api/sessions/{session_id}/n8n/calls")
def api_session_n8n_calls(session_id: str):
    return {"calls": n8n_calls.for_session(session_id)}


@app.get("/api/workflows")
def api_workflows():
    """All workflows, for the list page and the assign picker."""
    return {"workflows": workflows.list_workflows()}


@app.post("/api/workflows")
def api_create_workflow(body: WorkflowBody):
    if not body.title.strip():
        raise HTTPException(status_code=400, detail="title is required")
    return workflows.create_workflow(body.title)


@app.get("/api/workflows/{wid}")
def api_workflow(wid: str):
    wf = workflows.get_workflow(wid)
    if wf is None:
        raise HTTPException(status_code=404, detail="workflow not found")
    return wf


@app.put("/api/workflows/{wid}")
def api_update_workflow(wid: str, body: WorkflowDocBody):
    """One PUT replaces the whole document — the editor saves on a button, so
    there is no partial-update case to serve."""
    wf = workflows.update_workflow(wid, title=body.title, agent_id=body.agent_id,
                                   instructions=body.instructions)
    if wf is None:
        raise HTTPException(status_code=404, detail="workflow not found")
    return wf


@app.delete("/api/workflows/{wid}")
def api_delete_workflow(wid: str):
    if not workflows.delete_workflow(wid):
        raise HTTPException(status_code=404, detail="workflow not found")
    return {"id": wid, "deleted": True}


@app.get("/api/workflows/{wid}/export")
def api_export_workflow(wid: str):
    text = workflows.to_yaml(wid)
    if text is None:
        raise HTTPException(status_code=404, detail="workflow not found")
    return PlainTextResponse(text, media_type="text/yaml")


@app.post("/api/workflows/import")
def api_import_workflow(body: ImportBody):
    if len(body.yaml.encode("utf-8")) > _MAX_YAML_BYTES:
        raise HTTPException(status_code=413, detail="workflow file too large")
    try:
        return workflows.from_yaml(body.yaml)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


# A workflow prompt is a prompt, not a payload. This leaves generous room to edit
# before sending and still refuses a paste never meant for a REPL.
_MAX_WORKFLOW_PROMPT = 100_000


def _session_pulse(session_id: str) -> dict:
    """(model, mtime) for a session, whatever produced it.

    Every parser publishes the same two fields on its summary, so one helper
    covers Claude, grok, agy and opencode without the caller caring which.
    Returns {} when nothing knows the session.
    """
    for fn in (parser.get_summary, grokparser.get_session,
               opencodeparser.get_session, agyparser.get_conversation):
        try:
            rec = fn(session_id)
        except Exception:          # a read-only store that isn't there
            rec = None
        if rec:
            return {"model": rec.get("model") or "",
                    "mtime": rec.get("mtime"),
                    "updated_at": rec.get("updated_at") or ""}
    return {}


def _settle_runs(session_id: str) -> None:
    """Close the open run once the session has gone quiet.

    A run ends when the session stops writing, so the end time is the
    transcript's last write — not the moment the dashboard happened to look.
    THINKING_MAX_AGE is the same threshold the status pill uses, so a run
    closes exactly when the session stops reading as busy.
    """
    pulse = _session_pulse(session_id)
    mtime = pulse.get("mtime")
    if not mtime or time.time() - mtime < parser.THINKING_MAX_AGE:
        return
    runs = workflows.list_runs(session_id)
    if runs and n8n_calls.holds_run(runs[0]["run_id"]):
        return                 # quiet because it waits for an n8n agent
    workflows.close_open_run(session_id, pulse.get("updated_at") or "")


class AssignBody(BaseModel):
    workflow_id: str


class SendWorkflowBody(BaseModel):
    # The composed prompt is a starting point: the operator gets to say what
    # actually goes in. Omitted (or blank) means send what was composed.
    prompt: str | None = None


def _send_blocked(session_id: str, agent_id: str, found: bool) -> str:
    """Why this workflow cannot be assigned or sent now, or ""."""
    if not agent_id:
        return "This workflow has no n8n agent yet. Pick one on the Workflows page"
    if grokparser.has_session(session_id) or agyparser.has_conversation(session_id):
        return "Grok and Antigravity sessions cannot call n8n agents"
    if found:
        return ""
    ls = n8n.listing()
    if ls["state"] != "online":
        return f"n8n {ls['state'].replace('_', ' ')}: {ls['error']}"
    for a in ls["invalid"]:
        if a["id"] == agent_id:
            return f"{a['name']} cannot be used: {a['reason']}"
    return "Not available in n8n: the n8n workflow must be published and tagged agent-os"


def _binding_view(session_id: str) -> dict:
    """Binding plus the prompt a send would type. One call, because the panel
    never wants one without the other."""
    b = workflows.get_binding(session_id)
    wf = workflows.get_workflow(b["workflow_id"]) if b else None
    if wf is None:
        return {"bound": False}
    found, _ = n8n.get_many([wf["agent_id"]] if wf["agent_id"] else [])
    return {**b, "bound": True,
            "agent_id": wf["agent_id"],
            "agent_name": found[0]["name"] if found else "",
            "prompt": workflows.compose(wf, found[0]) if found else "",
            "send_blocked": _send_blocked(session_id, wf["agent_id"], bool(found))}


@app.get("/api/sessions/{session_id}/workflow")
def api_session_workflow(session_id: str):
    _settle_runs(session_id)      # the panel polls this; it is where a finished
    return _binding_view(session_id)   # run gets its end time written down


@app.get("/api/sessions/{session_id}/workflow/runs")
def api_workflow_runs(session_id: str):
    """Every send into this session, newest first."""
    _settle_runs(session_id)
    return {"session_id": session_id, "runs": workflows.list_runs(session_id)}


@app.post("/api/sessions/{session_id}/workflow")
def api_assign_workflow(session_id: str, body: AssignBody):
    if not _session_exists(session_id):
        raise HTTPException(status_code=404, detail="session not found")
    wf = workflows.get_workflow(body.workflow_id)
    if wf is None:
        raise HTTPException(status_code=404, detail="workflow not found")
    found, _ = n8n.get_many([wf["agent_id"]] if wf["agent_id"] else [])
    blocked = _send_blocked(session_id, wf["agent_id"], bool(found))
    if blocked:
        raise HTTPException(status_code=409, detail=blocked)
    if workflows.bind(session_id, body.workflow_id) is None:
        raise HTTPException(status_code=404, detail="workflow not found")
    return _binding_view(session_id)


@app.delete("/api/sessions/{session_id}/workflow")
def api_unassign_workflow(session_id: str):
    workflows.unbind(session_id)
    return {"session_id": session_id, "bound": False}


@app.post("/api/sessions/{session_id}/workflow/send")
def api_send_workflow(session_id: str, body: SendWorkflowBody | None = None):
    """Type the workflow's prompt into the live REPL.

    Sending is always a button press: assigning a workflow costs nothing, and
    the operator decides when it runs — and, with `prompt`, what it says. The
    run log records which of the two went out.
    """
    view = _binding_view(session_id)
    if not view["bound"]:
        raise HTTPException(status_code=409, detail="no workflow assigned")
    if view["send_blocked"]:
        raise HTTPException(status_code=409, detail=view["send_blocked"])
    composed = view["prompt"]
    text = (body.prompt if body and body.prompt is not None else "") or ""
    edited = bool(text.strip()) and text.strip() != composed.strip()
    prompt = text if text.strip() else composed
    if len(prompt.encode("utf-8")) > _MAX_WORKFLOW_PROMPT:
        raise HTTPException(status_code=413, detail="prompt too large")

    # Added after the edits, so an edit cannot remove the run id. The run opens
    # before the send, because a fast session can call an agent straight away.
    run_id = uuid.uuid4().hex[:12]
    prompt = (prompt.rstrip() + "\n"
              + n8n_calls.instructions(run_id, view["agent_id"], view["agent_name"]))
    workflows.start_run(
        session_id,
        run_id=run_id,
        agent_id=view["agent_id"],
        agent_name=view["agent_name"],
        model=_session_pulse(session_id).get("model", ""),
        chars=len(prompt),
        edited=edited,
    )
    result = _say_any(session_id, prompt)
    if not result.get("ok"):
        workflows.drop_run(session_id, run_id)
        raise HTTPException(status_code=409, detail=result.get("error", "send failed"))
    return _binding_view(session_id)


@app.get("/")
def serve_index():
    # Not `index` — that name is the full-text index module in this file.
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/session.html")
def session_page():
    return FileResponse(os.path.join(STATIC_DIR, "session.html"))


@app.get("/search.html")
def search_page():
    return FileResponse(os.path.join(STATIC_DIR, "search.html"))


@app.get("/cost.html")
def cost_page():
    return FileResponse(os.path.join(STATIC_DIR, "cost.html"))


@app.get("/archived.html")
def archived_page():
    return FileResponse(os.path.join(STATIC_DIR, "archived.html"))


@app.get("/world.html")
def world_page():
    return FileResponse(os.path.join(STATIC_DIR, "world.html"))


@app.get("/triage.html")
def triage_page():
    return FileResponse(os.path.join(STATIC_DIR, "triage.html"))


@app.get("/projects.html")
def projects_page():
    return FileResponse(os.path.join(STATIC_DIR, "projects.html"))


@app.get("/workflows.html")
def workflows_page():
    return FileResponse(os.path.join(STATIC_DIR, "workflows.html"))


@app.get("/favicon.ico")
def favicon():
    # Browsers ask for /favicon.ico even when a page links an SVG icon.
    return FileResponse(
        os.path.join(STATIC_DIR, "favicon.svg"), media_type="image/svg+xml"
    )


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
