"""
n8n.py — the only place Agent OS talks to n8n.

Lists the n8n flows that a workflow can use as its agent, and calls one.
A flow is an agent when it is published, tagged `agent-os` and has exactly one
Webhook node that meets the contract in _check(). Agent OS reads flows and never
edits them.

Settings live in .n8n.json (gitignored, mode 600): base_url, api_key,
webhook_header, webhook_secret. The keys never leave this module.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from urllib.parse import urlsplit

import httpx

_PATH = os.path.join(os.path.dirname(__file__), ".n8n.json")
TAG = "agent-os"
PREFIX = "n8n:"
CACHE_SECS = 10.0
CALL_TIMEOUT = 120.0
MAX_PAGES = 20               # a cursor that never ends must not loop forever
STATUSES = ("done", "blocked", "failed")

_WEBHOOK = "n8n-nodes-base.webhook"
# Fixed path only: a ":" segment is a URL parameter Agent OS has no value for.
_PATH_RE = re.compile(r"^[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$")

_lock = threading.Lock()
_cache: dict = {"until": 0.0, "listing": None}


class NotConfigured(Exception):
    pass


def _config() -> dict:
    try:
        with open(_PATH, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError) as e:
        raise NotConfigured("server/.n8n.json is missing or unreadable") from e
    url = urlsplit(str(cfg.get("base_url") or ""))
    if url.scheme != "http" or url.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise NotConfigured("base_url must be an http address on this Mac")
    if not cfg.get("api_key"):
        raise NotConfigured("the n8n API key is not set")
    if not cfg.get("webhook_header") or not cfg.get("webhook_secret"):
        raise NotConfigured("the webhook header or secret is not set")
    cfg["base_url"] = cfg["base_url"].rstrip("/")
    return cfg


def _client(timeout: float) -> httpx.Client:
    # trust_env=False: the system proxy must never see a localhost call.
    return httpx.Client(timeout=httpx.Timeout(timeout, connect=2.0), trust_env=False)


def _check(flow: dict) -> tuple[dict, str]:
    """(webhook node, "") for a flow that meets the contract, else ({}, reason)."""
    # activeVersion is what runs; `nodes` can be a newer draft.
    nodes = (flow.get("activeVersion") or {}).get("nodes") or flow.get("nodes") or []
    hooks = [n for n in nodes if n.get("type") == _WEBHOOK and not n.get("disabled")]
    if len(hooks) != 1:
        return {}, f"needs exactly one Webhook node, has {len(hooks)}"
    params = hooks[0].get("parameters") or {}
    if params.get("httpMethod") != "POST":
        return {}, "the Webhook node must use POST"
    if params.get("authentication") != "headerAuth":
        return {}, "the Webhook node must use Header Auth"
    if not _PATH_RE.match(str(params.get("path") or "")):
        return {}, "the Webhook node needs a fixed path without parameters"
    if params.get("responseMode") != "responseNode":
        return {}, 'the Webhook node must respond with a "Respond to Webhook" node'
    if not str(flow.get("description") or "").strip():
        return {}, "the workflow needs a description that says what the agent does"
    return hooks[0], ""


def _fetch() -> dict:
    out = {"state": "online", "error": "", "agents": [], "invalid": []}
    try:
        cfg = _config()
    except NotConfigured as e:
        return {**out, "state": "not_configured", "error": str(e)}
    flows: list[dict] = []
    params = {"active": "true", "tags": TAG, "limit": "100"}
    try:
        with _client(5.0) as c:
            for _ in range(MAX_PAGES):
                r = c.get(cfg["base_url"] + "/api/v1/workflows", params=params,
                          headers={"X-N8N-API-KEY": cfg["api_key"]})
                if r.status_code in (401, 403):
                    return {**out, "state": "not_configured",
                            "error": "n8n refused the API key"}
                r.raise_for_status()
                page = r.json()
                flows += page["data"]
                if not page.get("nextCursor"):
                    break
                params["cursor"] = page["nextCursor"]
            # The query already filters; a flow that slipped through must not run.
            flows = [f for f in flows if f.get("active")
                     and TAG in [t.get("name") for t in f.get("tags") or []]]
            for f in flows:            # the list leaves the description out
                r = c.get(f"{cfg['base_url']}/api/v1/workflows/{f['id']}",
                          params={"excludePinnedData": "true"},
                          headers={"X-N8N-API-KEY": cfg["api_key"]})
                r.raise_for_status()
                f["description"] = r.json().get("description")
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        return {**out, "state": "offline",
                "error": f"n8n did not answer ({type(e).__name__})"}
    for f in flows:
        row = {"id": PREFIX + str(f["id"]),
               "name": " ".join(str(f.get("name") or f["id"]).split()),
               "url": f"{cfg['base_url']}/workflow/{f['id']}"}
        hook, reason = _check(f)
        if reason:
            out["invalid"].append({**row, "reason": reason})
        else:
            out["agents"].append({**row, "path": hook["parameters"]["path"],
                                  "description": " ".join(f["description"].split())})
    out["agents"].sort(key=lambda a: a["name"].lower())
    out["invalid"].sort(key=lambda a: a["name"].lower())
    return out


def listing() -> dict:
    """{state, error, agents, invalid}, at most CACHE_SECS old.

    `state` is online, offline or not_configured. Failures are cached too, so a
    page that polls does not wait on a dead n8n every time.
    """
    with _lock:
        if _cache["listing"] is None or time.monotonic() >= _cache["until"]:
            _cache["listing"] = _fetch()
            _cache["until"] = time.monotonic() + CACHE_SECS
        return _cache["listing"]


def get_many(ids: list[str]) -> tuple[list[dict], list[str]]:
    """(found agents in the order given, ids with no usable flow behind them)."""
    known = {a["id"]: a for a in listing()["agents"]} if ids else {}
    return [known[i] for i in ids if i in known], [i for i in ids if i not in known]


def call(agent: dict, call_id: str, text: str) -> tuple[str, str, str]:
    """Run one agent. Returns (status, output, reason).

    Never retried, because a flow can have side effects. `timeout` means the
    outcome is unknown: n8n took the request and no answer came back.
    """
    try:
        cfg = _config()
        # shortcut: 120 s applies to each network read, not the whole call; a
        # flow answers in one piece. Add a total deadline if flows ever stream.
        with _client(CALL_TIMEOUT) as c:
            r = c.post(f"{cfg['base_url']}/webhook/{agent['path']}",
                       json={"call_id": call_id, "input": text},
                       headers={cfg["webhook_header"]: cfg["webhook_secret"]})
    except NotConfigured as e:
        return "failed", "", str(e)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return "failed", "", "n8n is offline. The flow did not run"
    except httpx.HTTPError as e:
        return "timeout", "", (f"No answer from n8n ({type(e).__name__}). The outcome is "
                               "unknown: the flow can still finish in n8n")
    if r.status_code != 200:
        return "failed", "", f"n8n answered HTTP {r.status_code}"
    try:
        body = r.json()
    except ValueError:
        body = None
    if (not isinstance(body, dict) or body.get("status") not in STATUSES
            or not isinstance(body.get("output"), str)):
        return "failed", "", "The flow's answer does not match the agent contract"
    return body["status"], body["output"], ""
