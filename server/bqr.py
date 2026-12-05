"""
bqr.py — bind a session to a bid (a Presales.AI opportunity, keyed by BQR no).

A session knows its transcript; the bid tracker knows the bid. Nobody knew both,
so the work on a tender and the record of that tender lived in two windows with
nothing between them. Linking here means the detail page can show the customer,
the stage and the submission date next to the conversation that is producing the
proposal — and the agent in that session can be told which bid it is working on.

The link is two-way, because both halves are already built and neither was wired:
  * this side  — session_id -> BQR ref, in .bqr.json (same shape rules as
    descriptions.py: one entry per session, unlinking removes it);
  * that side  — Opportunity.sessionId in Presales.AI, which its own
    GET /opportunities/{id}/session endpoint reads to decide `linked`.

Writing only one half would leave the tracker still showing "No Agent OS session
linked" for a session that is demonstrably working the bid.

This is a thin client over Presales.AI (URL in server/.presales.json or env, same
pattern as mcp_server.py over the dashboard). No opportunity is cached to disk
and no bid field is duplicated into this repo's state — .bqr.json holds the
reference and nothing else, so the tracker stays the single source of truth for
what a bid actually says.
"""

from __future__ import annotations

import asyncio
import glob
import json
import os
import re
import shutil
import ssl
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

import certifi

_PATH = os.path.join(os.path.dirname(__file__), ".bqr.json")
_lock = threading.RLock()

# Company host, so not in the repo: env wins, else gitignored .presales.json
# {"api_url": ..., "ui_url": ...}.
try:
    with open(os.path.join(os.path.dirname(__file__), ".presales.json"), encoding="utf-8") as _f:
        _LOCAL = json.load(_f)
except (FileNotFoundError, ValueError):
    _LOCAL = {}
BASE_URL = os.environ.get("PRESALES_API_URL", _LOCAL.get("api_url", "")).rstrip("/")

# Presales.AI refuses every unsigned call. A personal API token (Profile → API
# tokens) goes out as a Bearer header; without one each call comes back 401.
# The env var wins; the gitignored file lets the token survive any restart.
_TOKEN_PATH = os.path.join(os.path.dirname(__file__), ".presales_token")


def _read_token() -> str:
    if token := os.environ.get("PRESALES_API_TOKEN", "").strip():
        return token
    try:
        with open(_TOKEN_PATH, encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""


TOKEN = _read_token()

# The tracker's own web app. It has no per-opportunity route (its router is /,
# /customers, /team, /competencies), so a link from here can only open the board
# — which is still the difference between one click and hunting for the tab.
UI_URL = os.environ.get("PRESALES_UI_URL", _LOCAL.get("ui_url", "")).rstrip("/")

# A link is set from a modal the user is staring at, so a slow tracker must fail
# fast and say so rather than hang the dashboard request behind it.
TIMEOUT = float(os.environ.get("PRESALES_TIMEOUT", "6"))

# The tracker has no bqrRef query parameter, so resolving a ref means pulling the
# whole opportunity list and matching here. That list is a few hundred rows and
# changes rarely; a short TTL keeps the modal's autocomplete and the ref lookup
# to one round trip without ever serving a stale bid body (details are always
# fetched by id, uncached).
_LIST_TTL = float(os.environ.get("PRESALES_LIST_TTL", "30"))
_list_cache: dict[str, Any] = {"at": 0.0, "rows": []}

# What a session is allowed to change on a bid from here. Deliberately not the
# whole schema: customerId and presalesOwnerId are ownership, not progress, and
# sessionId is this module's own bookkeeping — letting an update body set it
# would let a PATCH quietly re-point the link it is supposed to be working
# through.
EDITABLE = ("status", "remarks", "revenue", "tenderName", "fy", "folderPath",
            "rfpIssued", "briefing", "bidQualifying", "submission")

# Mirrors OpportunityStatus in the tracker's OpenAPI. Checked here so a typo
# comes back as a clear 400 from the dashboard instead of a 422 whose body the
# UI would have to unpack.
STATUSES = ("New", "Qualifying", "Solutioning", "Proposal", "Submitted",
            "Won", "Lost", "NoBid", "OnHold")

# The four date fields, kept apart because a written instruction gives dates in
# every shape ("17 Sep", "next Friday") and only an ISO date is worth writing.
DATE_FIELDS = ("rfpIssued", "briefing", "bidQualifying", "submission")

CLAUDE_BIN = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
ASK_TIMEOUT = float(os.environ.get("PRESALES_ASK_TIMEOUT", "90"))
MAX_PROMPT_CHARS = 1000


class PresalesUnavailable(RuntimeError):
    """The bid tracker didn't answer."""


class UnknownBqr(LookupError):
    """No opportunity carries that BQR ref."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _opener() -> urllib.request.OpenerDirector:
    """No proxy: this LAN's squid hangs or refuses calls urllib would route
    through it, and the tracker answers direct. certifi's CA bundle because this
    Python build has no system CAs and fails every HTTPS verify without it."""
    ctx = ssl.create_default_context(cafile=certifi.where())
    return urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                       urllib.request.HTTPSHandler(context=ctx))


def _call(method: str, path: str, body: dict | None = None, _open=None) -> Any:
    if not BASE_URL:
        raise PresalesUnavailable("Presales.AI URL not set: PRESALES_API_URL or server/.presales.json")
    url = f"{BASE_URL}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    opener = _open or _opener().open
    try:
        with opener(req, timeout=TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300] if e.fp else ""
        raise PresalesUnavailable(f"{method} {path} → HTTP {e.code} {detail}") from e
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        raise PresalesUnavailable(f"{BASE_URL} unreachable: {e}") from e
    return json.loads(raw) if raw.strip() else None


def available() -> bool:
    try:
        _call("GET", "/health")
        return True
    except PresalesUnavailable:
        return False


# ---------------------------------------------------------------------------
# Opportunities
# ---------------------------------------------------------------------------

def _rows(force: bool = False) -> list[dict]:
    with _lock:
        fresh = (time.time() - _list_cache["at"]) < _LIST_TTL
        if fresh and not force and _list_cache["rows"]:
            return _list_cache["rows"]
    rows = _call("GET", "/opportunities/") or []
    rows = [r for r in rows if isinstance(r, dict)]
    with _lock:
        _list_cache["rows"] = rows
        _list_cache["at"] = time.time()
    return rows


def _norm(ref: str) -> str:
    return (ref or "").strip().upper()


def refs() -> list[dict]:
    """Every BQR ref with just enough beside it to pick the right one — the
    modal's autocomplete list. Newest ref first; they sort lexically because
    the tracker numbers them BID-<fy>-<seq>."""
    out = [{
        "ref": r.get("bqrRef") or "",
        "tenderName": r.get("tenderName") or "",
        "customerName": r.get("customerName") or r.get("customerAbbrev") or "",
        "status": r.get("status") or "",
    } for r in _rows() if r.get("bqrRef")]
    return sorted(out, key=lambda r: r["ref"], reverse=True)


def resolve(ref: str) -> dict | None:
    """The opportunity carrying this BQR ref, or None.

    Retries once against a forced refresh: a bid raised in the tracker seconds
    ago is exactly the one someone would come here to link, and failing that
    with "unknown BQR" because of a 30s cache would be a lie.
    """
    want = _norm(ref)
    if not want:
        return None
    for force in (False, True):        # cached pass, then a forced re-read
        for r in _rows(force=force):
            if _norm(r.get("bqrRef")) == want:
                return r
    return None


def _people(opp: dict) -> list[str]:
    """Owner and extra people as readable lines, so the modal can show who is
    on the bid after a prompt changed it. Best effort: the roster is a second
    call, and a bid is still worth showing when that call fails."""
    try:
        roster = {m["id"]: (m.get("name") or m["id"]) for m in members()}
    except PresalesUnavailable:
        return []
    out = []
    owner = opp.get("presalesOwnerId")
    if owner:
        out.append(f"{roster.get(owner, owner)} — Presales owner")
    for p in opp.get("extraPeople") or []:
        if not isinstance(p, dict) or not p.get("memberId"):
            continue
        who = roster.get(p["memberId"], p["memberId"])
        role = (p.get("role") or "").strip()
        out.append(f"{who} — {role}" if role else who)
    return out


def _trim(opp: dict) -> dict:
    """The bid as the dashboard shows it. knowledgeBase is dropped to a count —
    it can carry whole documents, and none of it belongs in a header payload."""
    kb = opp.get("knowledgeBase") or []
    out = {k: v for k, v in opp.items() if k != "knowledgeBase"}
    out["knowledgeCount"] = len(kb) if isinstance(kb, list) else 0
    out["people"] = _people(opp)
    return out


def fetch(opportunity_id: str) -> dict:
    """One bid, straight from the tracker — never the list cache, because this
    is what an update round-trips through."""
    opp = _call("GET", f"/opportunities/{opportunity_id}")
    if not isinstance(opp, dict):
        raise UnknownBqr(f"opportunity {opportunity_id} not found")
    return opp


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

def _load() -> dict[str, dict]:
    try:
        with open(_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def _save(data: dict[str, dict]) -> None:
    tmp = _PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
    os.replace(tmp, _PATH)


def get(session_id: str) -> dict | None:
    """This session's link, or None. A local file read — cheap enough to sit in
    every detail payload, which is why the header never waits on the tracker."""
    with _lock:
        return _load().get(session_id)


def all_links() -> dict[str, dict]:
    with _lock:
        return _load()


def sessions_for(ref: str) -> list[str]:
    want = _norm(ref)
    with _lock:
        return [sid for sid, rec in _load().items() if _norm(rec.get("ref")) == want]


def link(session_id: str, ref: str) -> dict:
    """Bind this session to a bid, both ways.

    The tracker write is best-effort on purpose: a link that exists on the
    dashboard but not in Presales.AI is a cosmetic gap, while refusing the whole
    operation because the tracker rejected one PUT would leave the user with a
    button that does nothing and no way to work. What failed is reported back in
    `remote_error` and shown in the modal.
    """
    opp = resolve(ref)
    if opp is None:
        raise UnknownBqr(f"no opportunity with BQR ref {ref!r}")
    rec = {
        "ref": opp.get("bqrRef"),
        "opportunity_id": opp.get("id"),
        "linked_at": _now(),
    }
    with _lock:
        data = _load()
        data[session_id] = rec
        _save(data)

    remote_error = None
    try:
        _call("PUT", f"/opportunities/{opp.get('id')}", {"sessionId": session_id})
    except PresalesUnavailable as e:
        remote_error = str(e)
    return {**rec, "remote_error": remote_error}


def unlink(session_id: str) -> dict | None:
    """Drop the link. Clears sessionId on the bid too, but only when it still
    points at this session — a bid that has since been claimed by another
    session must not be cleared by this one walking away."""
    with _lock:
        data = _load()
        rec = data.pop(session_id, None)
        if rec is None:
            return None
        _save(data)
    try:
        opp = fetch(rec.get("opportunity_id") or "")
        if opp.get("sessionId") == session_id:
            _call("PUT", f"/opportunities/{opp.get('id')}", {"sessionId": ""})
    except (PresalesUnavailable, UnknownBqr):
        pass          # local unlink stands; the stale pointer is harmless
    return rec


def rekey(old_id: str, new_id: str) -> None:
    """Carry the link onto a new session id (see tmuxio.reset).

    A /clear gives the same live REPL a new id. The bid it is working on did not
    change, so the link moves rather than being dropped — and the tracker is
    re-pointed at the new id, or its sessionId would name a frozen stub.
    """
    if old_id == new_id:
        return
    with _lock:
        data = _load()
        rec = data.pop(old_id, None)
        if rec is None:
            return
        data[new_id] = rec
        _save(data)
    try:
        _call("PUT", f"/opportunities/{rec.get('opportunity_id')}",
              {"sessionId": new_id})
    except PresalesUnavailable:
        pass


def resync(session_id: str) -> dict:
    """Write this session's id back onto the linked bid.

    link() sets Opportunity.sessionId once, and rekey() follows a /clear, but
    neither covers a bid whose sessionId drifted for some other reason — the
    session was relaunched outside the dashboard, the tracker was down at link
    time and only the local half was written, or another session claimed the
    bid and this one is the live work. The id on the bid is what Presales.AI
    pings and asks through, so a stale one is a dead button over there.

    Only sessionId is touched, and only after a fresh read, so what comes back
    is the tracker's own answer. `changed` says whether it had to move at all.
    """
    rec = get(session_id)
    if rec is None:
        raise UnknownBqr("this session is not linked to a BQR")
    opp = fetch(rec.get("opportunity_id") or "")
    was = opp.get("sessionId") or ""
    if was == session_id:
        return {"session_id": session_id, "changed": False, "was": was,
                "opportunity": _trim(opp)}
    opp = _write(rec.get("opportunity_id") or "", {"sessionId": session_id})
    return {"session_id": session_id, "changed": True, "was": was,
            "opportunity": _trim(opp)}


# ---------------------------------------------------------------------------
# Notes
# ---------------------------------------------------------------------------

# The tracker stamps its own author and time on a note, but it has no idea a
# note arrived from a conversation. Without this line a bid's Notes tab is a
# wall of anonymous paragraphs, and nobody can get back to the session that
# produced one.
NOTE_LABELS = {"user": "YOU", "assistant": "AGENT"}


def _note_when(ts: str | None) -> str:
    """The message's own time, readable. An unparseable or missing ts just
    drops out of the header — a note is still worth writing without it."""
    if not ts:
        return ""
    try:
        when = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return ""
    return when.astimezone().strftime("%d %b %Y, %-I:%M %p")


def note_body(session_id: str, text: str, kind: str = "assistant",
              ts: str | None = None, headline: str | None = None) -> str:
    """A one-sentence headline, the line saying where it came from, then the
    message exactly as it was pinned.

    The headline goes first because the tracker collapses a note to its opening
    sentence: with the provenance line on top, every note on a bid reads
    "Pinned from Agent OS session — AGENT · 20 Sep…" and the list says nothing
    about what any of them contain. The sentence is written by the summarizer
    (see summarizer.as_note_headline) and is the only part of the note that is
    not the transcript's own words.

    The pinned text itself is still never summarized or reflowed: a pin is kept
    verbatim on this side (see pins.py) and a note that quietly said something
    else would make the bid record disagree with the session it came from.
    """
    who = NOTE_LABELS.get(kind, NOTE_LABELS["assistant"])
    when = _note_when(ts)
    head = f"Pinned from Agent OS session — {who}"
    if when:
        head += f" · {when}"
    head += f" · session {str(session_id)[:8]}"
    lead = (headline or "").strip()
    return f"{lead}\n\n{head}\n\n{text.strip()}" if lead \
        else f"{head}\n\n{text.strip()}"


def add_note(session_id: str, text: str, kind: str = "assistant",
             ts: str | None = None, headline: str | None = None) -> dict:
    """Copy a pinned message onto the linked bid as one note.

    Pinning is how you mark the part of a conversation that mattered, and on a
    tender the place that has to survive the session is the bid record. So a
    pin on a linked session writes through: one pin, one note, the words
    unchanged.

    `headline` is the summarizer's one-sentence description of the pin, and is
    optional on purpose: the model is best-effort, and a note with no headline
    is worth far more than a pin that failed because a summary did not come
    back.

    Raises UnknownBqr when the session is not linked — the caller decides
    whether that is an error or simply a session with no bid behind it.
    """
    body = (text or "").strip()
    if not body:
        raise ValueError("note text is required")
    rec = get(session_id)
    if rec is None:
        raise UnknownBqr("this session is not linked to a BQR")
    opp_id = rec.get("opportunity_id") or ""
    note = _call("POST", f"/opportunities/{opp_id}/notes",
                 {"text": note_body(session_id, body, kind, ts, headline)})
    return {"ref": rec.get("ref"), "opportunity_id": opp_id,
            "note": note if isinstance(note, dict) else None}


# ---------------------------------------------------------------------------
# Read / write through the link
# ---------------------------------------------------------------------------

def detail(session_id: str) -> dict:
    """The linked bid in full, for the modal. Never raises for an unreachable
    tracker: the link itself is local truth and should still be shown (with the
    reason the body is missing) rather than turning into an error page."""
    rec = get(session_id)
    if rec is None:
        return {"session_id": session_id, "linked": False, "ref": None,
                "opportunity": None, "error": None, "ui_url": UI_URL}
    out = {"session_id": session_id, "linked": True, "ref": rec.get("ref"),
           "opportunity_id": rec.get("opportunity_id"), "ui_url": UI_URL,
           "linked_at": rec.get("linked_at"), "opportunity": None, "error": None}
    try:
        out["opportunity"] = _trim(fetch(rec.get("opportunity_id") or ""))
    except PresalesUnavailable as e:
        out["error"] = str(e)
    except UnknownBqr:
        # The bid was deleted in the tracker. Say so plainly — the alternative
        # is a modal that renders an empty bid as though it were a blank one.
        out["error"] = f"BQR {rec.get('ref')} no longer exists in Presales.AI"
    return out


def members() -> list[dict]:
    """The team roster, for turning a name in an instruction into a memberId.
    Fetched and matched here, on this machine — see ASK_PROMPT for why."""
    rows = _call("GET", "/team-members/") or []
    return [r for r in rows if isinstance(r, dict) and r.get("id")]


def _match_member(name: str, roster: list[dict]) -> tuple[dict | None, list[str]]:
    """Resolve a written name to one person. Returns (member, candidates).

    Names in an instruction are how people talk — a first name, a surname, the
    wrong order. Exact wins; otherwise every token must appear somewhere in the
    full name, which matches "Alice" and "Tan Alice" without matching
    everyone. Two hits are an ambiguity the user has to settle, not a coin toss.
    """
    want = (name or "").strip().casefold()
    if not want:
        return None, []
    exact = [m for m in roster if (m.get("name") or "").casefold() == want]
    if len(exact) == 1:
        return exact[0], []
    tokens = [t for t in re.split(r"\s+", want) if t]
    hits = [m for m in roster
            if all(t in (m.get("name") or "").casefold() for t in tokens)]
    if len(hits) == 1:
        return hits[0], []
    return None, [m.get("name") or "" for m in hits]


# What the model is given, and deliberately all it is given: the user's own
# sentence and the shape of the record. No customer name, no revenue, no
# remarks, no colleague names — none of that has to leave this machine for a
# sentence to be turned into field names, and a bid tracker's contents are not
# ours to ship to a third party. The cost is that the model cannot reason about
# the bid's current state ("push it a stage" has no meaning without it), so it
# is told to say so rather than guess.
ASK_PROMPT = """You convert one written instruction into a JSON patch for a \
presales bid record. You are NOT told the record's current contents — work only \
from the instruction.

Reply with JSON only. No prose, no code fence. Shape:
{{"fields": {{}}, "owner": null, "people": [], "unsupported": ""}}

"fields" may contain only these keys:
  status      one of: {statuses}
  remarks     free text
  revenue     a number, in dollars
  tenderName  free text
  fy          e.g. FY2026
  folderPath  free text
  rfpIssued, briefing, bidQualifying, submission   dates, as YYYY-MM-DD

"owner" is the presales owner's name, if the instruction names a new one.
"people" is for anyone else on the bid: [{{"name": "...", "role": "Account Manager"}}].
"unsupported" is one short sentence naming anything in the instruction you could \
not express in the fields above, or "" if nothing.

Rules:
  - Include a key ONLY if the instruction asks to change that thing.
  - NEVER emit an empty string, null or empty list to clear a field. Deleting is \
not allowed here; if the instruction asks to remove or clear something, leave the \
field out and say so in "unsupported".
  - Today is {today}. Resolve relative dates against it.
  - If the instruction needs the current value to make sense (e.g. "move it to \
the next stage", "add to the remarks"), leave the field out and say so in \
"unsupported".

Instruction:
\"\"\"
{prompt}
\"\"\""""


def _delete_throwaway(session_id: str) -> None:
    """The interpreting run is a session too, and it would otherwise show up on
    the board as a stray one-line conversation (same reason summarizer does it)."""
    from . import parser
    for p in glob.glob(os.path.join(parser.PROJECTS_DIR, "*", f"{session_id}.jsonl")):
        try:
            os.remove(p)
        except OSError:
            pass


async def interpret(prompt: str) -> dict:
    """Turn a written instruction into a patch plan. Raises ValueError with a
    readable reason when the model is unavailable or answers with non-JSON —
    the modal shows that text, and the bid is not touched."""
    from . import parser
    text = (prompt or "").strip()[:MAX_PROMPT_CHARS]
    if not text:
        raise ValueError("nothing to do — type what should change")
    os.makedirs(parser.SUMMARIZER_CWD, exist_ok=True)
    body = ASK_PROMPT.format(statuses=", ".join(STATUSES),
                             today=datetime.now().strftime("%Y-%m-%d"),
                             prompt=text)
    cmd = [CLAUDE_BIN, "--print", "--output-format", "json", body]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=parser.SUMMARIZER_CWD,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), timeout=ASK_TIMEOUT)
    except FileNotFoundError:
        raise ValueError("the `claude` CLI is not on PATH, so instructions can't be read")
    except asyncio.TimeoutError:
        raise ValueError("timed out reading the instruction")
    raw = out.decode("utf-8", "replace").strip()
    if not raw:
        raise ValueError(err.decode("utf-8", "replace").strip()[:200] or "no answer")
    try:
        data = json.loads(raw)
        answer = (data.get("result") or "").strip()
        if data.get("session_id"):
            _delete_throwaway(data["session_id"])
    except json.JSONDecodeError:
        answer = raw
    # The model was told "JSON only", but a fence or a lead-in sentence is the
    # classic failure and is trivially recoverable — take the outermost object.
    m = re.search(r"\{.*\}", answer, re.S)
    if not m:
        raise ValueError(f"could not read the instruction: {answer[:160]}")
    try:
        plan = json.loads(m.group(0))
    except json.JSONDecodeError:
        raise ValueError(f"could not read the instruction: {answer[:160]}")
    if not isinstance(plan, dict):
        raise ValueError("could not read the instruction")
    return plan


def _clears(new: Any, current: Any) -> bool:
    """Would writing `new` wipe something that is there? The one thing this
    feature must never do."""
    empty = new is None or (isinstance(new, str) and not new.strip()) \
        or (isinstance(new, (list, dict)) and not new)
    return empty and current not in (None, "", [], {})


async def apply_prompt(session_id: str, prompt: str, fields: dict | None = None) -> dict:
    """Change the linked bid from a written instruction.

    Everything the model proposes is re-checked here: only known fields, only a
    known status, only a real number for revenue, only an ISO date in a date
    field, only a name that resolves to exactly one person — and nothing that
    would clear a value or drop a person. What was refused comes back with the
    reason, because a silent partial write is worse than a visible one.
    """
    rec = get(session_id)
    if rec is None:
        raise UnknownBqr("this session is not linked to a BQR")
    current = fetch(rec.get("opportunity_id") or "")
    plan = await interpret(prompt)

    patch: dict[str, Any] = {}
    refused: list[str] = []

    proposed = dict(plan.get("fields") or {})
    # A caller may still post fields alongside the instruction; they go through
    # exactly the same checks, so nothing gets in by the side door.
    for k, v in (fields or {}).items():
        proposed[k] = v

    for key, value in proposed.items():
        if key not in EDITABLE:
            refused.append(f"{key}: not a field this session may change")
            continue
        if _clears(value, current.get(key)):
            refused.append(f"{key}: refused — that would clear what is there")
            continue
        if key == "status" and value not in STATUSES:
            refused.append(f"status: {value!r} is not one of {', '.join(STATUSES)}")
            continue
        if key == "revenue":
            try:
                value = float(value)
            except (TypeError, ValueError):
                refused.append(f"revenue: {value!r} is not a number")
                continue
        if key in DATE_FIELDS and value and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value)):
            refused.append(f"{key}: {value!r} is not a YYYY-MM-DD date")
            continue
        if value == current.get(key):
            continue                       # already says that; not a change
        patch[key] = value

    roster: list[dict] = []
    if plan.get("owner") or plan.get("people"):
        try:
            roster = members()
        except PresalesUnavailable as e:
            refused.append(f"people: {e}")

    if plan.get("owner") and roster:
        who, maybe = _match_member(plan["owner"], roster)
        if who is None:
            refused.append(f"owner: no one matches {plan['owner']!r}"
                           + (f" — did you mean {', '.join(maybe)}?" if maybe else ""))
        elif who["id"] != current.get("presalesOwnerId"):
            patch["presalesOwnerId"] = who["id"]

    if plan.get("people") and roster:
        # Start from what is on the bid and only add or retitle. A person is
        # never dropped here, so an instruction that names one person cannot
        # quietly replace a team.
        people = [dict(p) for p in (current.get("extraPeople") or []) if isinstance(p, dict)]
        changed = False
        for entry in plan["people"]:
            if not isinstance(entry, dict):
                continue
            who, maybe = _match_member(entry.get("name", ""), roster)
            role = (entry.get("role") or "").strip()
            if who is None:
                refused.append(f"{entry.get('name') or 'person'}: no one matches"
                               + (f" — did you mean {', '.join(maybe)}?" if maybe else ""))
                continue
            if not role:
                refused.append(f"{who['name']}: no role given, so nothing to set")
                continue
            existing = next((p for p in people if p.get("memberId") == who["id"]), None)
            if existing is None:
                people.append({"memberId": who["id"], "role": role})
                changed = True
            elif existing.get("role") != role:
                existing["role"] = role
                changed = True
        if changed:
            patch["extraPeople"] = people

    note = (plan.get("unsupported") or "").strip()
    if not patch:
        return {"session_id": session_id, "applied": {}, "refused": refused,
                "note": note or "nothing in that instruction changed the bid",
                "opportunity": _trim(current)}

    opp = _write(rec.get("opportunity_id") or "", patch)
    return {"session_id": session_id, "applied": patch, "refused": refused,
            "note": note, "opportunity": _trim(opp)}


def _write(opportunity_id: str, patch: dict) -> dict:
    """PUT the patch, then re-read the bid and return that.

    The modal shows whatever comes back, so it must be the tracker's own answer
    rather than the patch we sent: Presales.AI may normalise a value, and the
    bid may have moved in the tracker between the fetch and the write. One
    extra GET is worth never showing a field the tracker does not agree with.
    """
    _call("PUT", f"/opportunities/{opportunity_id}", patch)
    _list_cache["at"] = 0.0          # the list now disagrees with the tracker
    return fetch(opportunity_id)


def update(session_id: str, fields: dict) -> dict:
    """Change the linked bid. Only EDITABLE keys, and only a known status."""
    rec = get(session_id)
    if rec is None:
        raise UnknownBqr("this session is not linked to a BQR")
    clean = {k: v for k, v in (fields or {}).items() if k in EDITABLE}
    if not clean:
        raise ValueError(f"nothing to update — editable fields are {', '.join(EDITABLE)}")
    if "status" in clean and clean["status"] not in STATUSES:
        raise ValueError(f"unknown status {clean['status']!r} — one of {', '.join(STATUSES)}")
    opp = _write(rec.get("opportunity_id") or "", clean)
    with _lock:                      # a renamed ref must not orphan the link
        data = _load()
        if session_id in data and opp.get("bqrRef"):
            data[session_id]["ref"] = opp.get("bqrRef")
            _save(data)
    return {"session_id": session_id, "updated": sorted(clean),
            "opportunity": _trim(opp)}
