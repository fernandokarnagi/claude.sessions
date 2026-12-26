"""
workflows.py — named shortcuts to n8n agents.

A workflow is a name, one n8n agent and optional instructions. The steps of the
work live in the n8n flow, not here. The agent is held as an id
("n8n:<flow id>") and read through server/n8n.py.

This module is a store only: nothing here spawns a session or talks to tmux.
Binding a workflow to a session lives here too, with the log of what was sent,
so a delete can clean up after itself.

Shape of .workflows.json:
    {
      "workflows": {
        "<wid>": {"title": "...", "agent_id": "n8n:<flow id>",
                  "instructions": "...",
                  "created_at": "<iso>", "updated_at": "<iso>"}
      },
      "bindings": {
        "<session_id>": {"workflow_id": "<wid>", "assigned_at": "<iso>",
                         "runs": [{"run_id": "...", "agent_id": "n8n:<flow id>",
                                   "agent_name": "...",
                                   "model": "claude-opus-5",
                                   "edited": false,
                                   "chars": 926, "started_at": "<iso>",
                                   "ended_at": "<iso>|null"}]}
      }
    }
"""

from __future__ import annotations

import json
import os
import threading
import uuid
import yaml
from datetime import datetime, timezone

from . import n8n

_PATH = os.path.join(os.path.dirname(__file__), ".workflows.json")
_lock = threading.RLock()

DEFAULT_INSTRUCTIONS = (
    "Send the relevant text from this session to the agent, then show the "
    "result. Do nothing else."
)


class _AliasNotAllowed(yaml.YAMLError):
    """Raised by _NoAliasSafeLoader when the document uses an anchor/alias."""


class _NoAliasSafeLoader(yaml.SafeLoader):
    """A SafeLoader that refuses anchors/aliases instead of resolving them.

    yaml.safe_load resolves aliases by sharing references, so the parse
    itself stays cheap and small even when the document is an amplification
    bomb (`a: &a [x]*9` chained a few levels deep into gigabytes). The
    blow-up happens afterwards, in every str() call this module makes on the
    parsed result. Refusing aliases outright means the parsed result is
    bounded by the input bytes, which the byte-size guard already covers.
    """

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise _AliasNotAllowed("YAML anchors and aliases are not supported")
        return super().compose_node(parent, index)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load() -> dict:
    try:
        with open(_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {"workflows": {}, "bindings": {}}
    data.setdefault("workflows", {})
    data.setdefault("bindings", {})
    return data


def _save(data: dict) -> None:
    tmp = _PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
    os.replace(tmp, _PATH)


def _counts(data: dict) -> dict[str, int]:
    counts = {wid: 0 for wid in data["workflows"]}
    for b in data["bindings"].values():
        wid = b.get("workflow_id")
        if wid in counts:
            counts[wid] += 1
    return counts


def _full(wid: str, rec: dict) -> dict:
    # Named fields only: a record written when workflows had stages still loads.
    return {"id": wid, **{k: rec.get(k, "") for k in (
        "title", "agent_id", "instructions", "created_at", "updated_at")}}


def list_workflows() -> list[dict]:
    """Newest first, each with its agent's name ("" when n8n does not offer it)."""
    with _lock:
        data = _load()
        counts = _counts(data)
        rows = [{**_full(wid, rec), "session_count": counts[wid]}
                for wid, rec in data["workflows"].items()]
    found, _ = n8n.get_many([r["agent_id"] for r in rows if r["agent_id"]])
    names = {a["id"]: a["name"] for a in found}
    for r in rows:
        r["agent_name"] = names.get(r["agent_id"], "")
    rows.sort(key=lambda r: r["created_at"], reverse=True)
    return rows


def get_workflow(wid: str) -> dict | None:
    with _lock:
        rec = _load()["workflows"].get(wid)
        return _full(wid, rec) if rec else None


def create_workflow(title: str) -> dict:
    wid = uuid.uuid4().hex[:12]
    now = _now()
    rec = {
        "title": title.strip() or "Untitled workflow",
        "agent_id": "",
        "instructions": "",
        "created_at": now,
        "updated_at": now,
    }
    with _lock:
        data = _load()
        data["workflows"][wid] = rec
        _save(data)
    return _full(wid, rec)


def update_workflow(wid: str, title: str | None = None,
                    agent_id: str | None = None,
                    instructions: str | None = None) -> dict | None:
    """Replace whatever is passed.

    The agent is not checked against n8n: it can be offline or the flow
    unpublished, and the workflow must still save. Sending is what is blocked.
    """
    with _lock:
        data = _load()
        rec = data["workflows"].get(wid)
        if rec is None:
            return None
        for old in ("agents", "stages", "description"):    # earlier shapes
            rec.pop(old, None)
        if title is not None:
            rec["title"] = title.strip() or rec.get("title", "Untitled workflow")
        if agent_id is not None:
            rec["agent_id"] = agent_id.strip()
        if instructions is not None:
            rec["instructions"] = instructions.strip()
        rec["updated_at"] = _now()
        _save(data)
        return _full(wid, rec)


def delete_workflow(wid: str) -> bool:
    with _lock:
        data = _load()
        if wid not in data["workflows"]:
            return False
        del data["workflows"][wid]
        for sid in [s for s, b in data["bindings"].items()
                    if b.get("workflow_id") == wid]:
            del data["bindings"][sid]
        _save(data)
    return True


def compose(wf: dict, agent: dict) -> str:
    """The prompt a send types, before n8n_calls adds the call commands."""
    about = f" — {agent['description']}" if agent.get("description") else ""
    return (f"# Workflow: {wf['title']}\n\n"
            f"Use the n8n agent {agent['name']}{about}\n\n"
            f"{wf['instructions'] or DEFAULT_INSTRUCTIONS}\n")


# ---------------------------------------------------------------------------
# Bindings — which workflow a session uses. One workflow per session.
# ---------------------------------------------------------------------------

def _binding_pub(data: dict, sid: str, rec: dict) -> dict | None:
    wf = data["workflows"].get(rec.get("workflow_id"))
    if wf is None:
        return None
    return {
        "session_id": sid,
        "workflow_id": rec["workflow_id"],
        "title": wf.get("title", ""),
        "assigned_at": rec.get("assigned_at", ""),
        "run_count": len(rec.get("runs", [])),
    }


def bind(session_id: str, wid: str) -> dict | None:
    """Assign a workflow to a session. Nothing is sent."""
    with _lock:
        data = _load()
        if wid not in data["workflows"]:
            return None
        data["bindings"][session_id] = {
            "workflow_id": wid,
            "assigned_at": _now(),
            "runs": [],
        }
        _save(data)
        return _binding_pub(data, session_id, data["bindings"][session_id])


def unbind(session_id: str) -> bool:
    with _lock:
        data = _load()
        if data["bindings"].pop(session_id, None) is None:
            return False
        _save(data)
    return True


def get_binding(session_id: str) -> dict | None:
    with _lock:
        data = _load()
        rec = data["bindings"].get(session_id)
        return _binding_pub(data, session_id, rec) if rec else None


# ---------------------------------------------------------------------------
# Run log — what was actually sent, when, and to what.
#
# A run is one press of Send: which agent it named, which model the session was
# on at the time, and how long the session stayed busy afterwards. Sending again
# adds a run, so both attempts stay on the record.
# ---------------------------------------------------------------------------

def start_run(session_id: str, *, run_id: str, agent_id: str, agent_name: str,
              model: str, chars: int, edited: bool) -> dict | None:
    """Open a run. Returns it, or None without a binding.

    The prompt already carries `run_id`. `agent_id` is the one agent the run may
    call (see n8n_calls.create).
    """
    with _lock:
        data = _load()
        rec = data["bindings"].get(session_id)
        if rec is None:
            return None
        run = {
            "run_id": run_id,
            "agent_id": agent_id,
            "agent_name": agent_name,
            "model": model or "",
            "chars": int(chars),
            "edited": bool(edited),
            "started_at": _now(),
            "ended_at": None,
        }
        runs = rec.setdefault("runs", [])
        # An earlier run still open means the operator sent again before the
        # session went quiet. Close it at this moment: whatever it was doing,
        # this send is where that turn stopped being the one in flight.
        for prev in runs:
            if prev.get("ended_at") is None:
                prev["ended_at"] = run["started_at"]
                prev["superseded"] = True
        runs.append(run)
        _save(data)
        return dict(run)


def drop_run(session_id: str, run_id: str) -> None:
    """Undo start_run for a send that never reached the session, and reopen the
    run it closed."""
    with _lock:
        data = _load()
        runs = (data["bindings"].get(session_id) or {}).get("runs", [])
        gone = next((r for r in runs if r["run_id"] == run_id), None)
        if gone is None:
            return
        runs.remove(gone)
        for r in runs:
            if r.get("superseded") and r["ended_at"] == gone["started_at"]:
                r["ended_at"] = None
                del r["superseded"]
        _save(data)


def find_run(run_id: str) -> tuple[str, dict] | None:
    """(session id, run) for a run id. Looks through the bindings, so it still
    works after /clear moved the binding to a new session id."""
    with _lock:
        for sid, rec in _load()["bindings"].items():
            for run in rec.get("runs", []):
                if run["run_id"] == run_id:
                    return sid, dict(run)
    return None


def close_open_run(session_id: str, ended_at: str) -> bool:
    """Close the newest open run. `ended_at` is the session's last write, not
    the moment this was noticed, so a duration is what the session took rather
    than how often the dashboard was polled."""
    with _lock:
        data = _load()
        rec = data["bindings"].get(session_id)
        if rec is None:
            return False
        for run in reversed(rec.get("runs", [])):
            if run.get("ended_at") is None:
                if ended_at <= run["started_at"]:
                    return False     # nothing written since the send yet
                run["ended_at"] = ended_at
                _save(data)
                return True
        return False


def list_runs(session_id: str) -> list[dict]:
    """Newest first — the log reads as a history, and the last run is the one
    being asked about."""
    with _lock:
        rec = _load()["bindings"].get(session_id) or {}
        return [dict(r) for r in reversed(rec.get("runs", []))]


def bindings_by_session() -> dict[str, dict]:
    """{session_id: binding} in one file read — for the board and triage
    badges, which decorate many sessions at once."""
    with _lock:
        data = _load()
        out = {}
        for sid, rec in data["bindings"].items():
            pub = _binding_pub(data, sid, rec)
            if pub:
                out[sid] = pub
        return out


def rekey(old_id: str, new_id: str) -> None:
    """Carry a binding onto a new session id (see tmuxio.reset).

    Which procedure you are running is about the work, not the conversation,
    so a /clear shouldn't drop it. A binding already on the new id wins.
    """
    if old_id == new_id:
        return
    with _lock:
        data = _load()
        rec = data["bindings"].pop(old_id, None)
        if rec is None:
            return
        data["bindings"].setdefault(new_id, rec)
        _save(data)


# ---------------------------------------------------------------------------
# YAML — a workflow as a file you can diff, review, and keep in git.
#
# Block scalars keep longer instructions readable, which JSON escaping does not.
# ---------------------------------------------------------------------------

def to_yaml(wid: str) -> str | None:
    wf = get_workflow(wid)
    if wf is None:
        return None
    # id/created_at/updated_at describe *this install's* copy, not the
    # procedure itself, so this whitelist leaves them out — two exports of
    # the same procedure diff clean.
    ordered = {
        "title": wf.get("title", ""),
        "agent_id": wf["agent_id"],
        "instructions": wf["instructions"],
    }
    return yaml.safe_dump(ordered, sort_keys=False, allow_unicode=True,
                          default_flow_style=False, width=100)


def from_yaml(text: str) -> dict:
    """Create a NEW workflow from YAML. Never overwrites an existing one."""
    try:
        doc = yaml.load(text, Loader=_NoAliasSafeLoader)
    except _AliasNotAllowed as e:
        raise ValueError(str(e)) from e
    except RecursionError as e:
        raise ValueError("workflow file is too deeply nested") from e
    except yaml.YAMLError as e:
        raise ValueError(f"could not parse YAML: {e}") from e
    if not isinstance(doc, dict):
        raise ValueError("a workflow file must be a mapping with a title")
    title = str(doc.get("title") or "").strip()
    if not title:
        raise ValueError("a workflow file needs a title")
    if doc.get("stages"):
        raise ValueError("this file uses stages. A workflow is now one n8n agent: "
                         "give it a title, an agent_id and optional instructions")
    wf = create_workflow(title)
    return update_workflow(wf["id"], agent_id=str(doc.get("agent_id") or ""),
                           instructions=str(doc.get("instructions") or ""))
