"""
m365.py — read-only Microsoft Graph client for the session Mailbox.

Delegated `Mail.ReadWrite` — and never `Mail.Send`, so Microsoft refuses any
send no matter what this code does. ReadWrite is only for set_read() and
set_flagged(): the only writes this module makes are the isRead flag and the
follow-up flag. A test pins that.

Sign-in is the OAuth device-code flow (no redirect server, no password): the
user opens a URL and types a code. The refresh token lives in the macOS
Keychain; the access token lives in memory only.

Config (not secrets): M365_CLIENT_ID / M365_TENANT_ID env vars, or
server/.m365.json {"client_id": ..., "tenant_id": ...}.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from datetime import datetime, timezone

import asyncio
import httpx

_CONF_PATH = os.path.join(os.path.dirname(__file__), ".m365.json")
SCOPE = "Mail.ReadWrite offline_access"
GRAPH = "https://graph.microsoft.com/v1.0"
_KC_SERVICE, _KC_ACCOUNT = "agentos-m365", "refresh_token"
TIMEOUT = httpx.Timeout(30, connect=5)  # a dead proxy should fail fast, then go direct

_lock = threading.Lock()
_access: dict = {"token": None, "exp": 0.0}


class NotSignedIn(Exception):
    pass


class GraphError(Exception):
    pass


class ItemGone(GraphError):
    """The message is no longer at this id in Outlook (moved or deleted)."""


async def _send(method: str, url: str, **kw) -> httpx.Response:
    """Use the env proxy like everything else; if the proxy refuses (this LAN's
    squid 503s login.microsoftonline.com), go direct instead."""
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as c:
            return await c.request(method, url, **kw)
    except (httpx.ProxyError, httpx.ConnectError, httpx.ConnectTimeout):  # nothing was sent yet, so a retry is safe
        async with httpx.AsyncClient(timeout=TIMEOUT, trust_env=False) as c:
            return await c.request(method, url, **kw)


def config() -> dict:
    conf = {}
    try:
        with open(_CONF_PATH, encoding="utf-8") as f:
            conf = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return {
        "client_id": os.environ.get("M365_CLIENT_ID") or conf.get("client_id", ""),
        "tenant_id": os.environ.get("M365_TENANT_ID") or conf.get("tenant_id", ""),
    }


def _authority() -> str:
    c = config()
    if not c["client_id"] or not c["tenant_id"]:
        raise NotSignedIn("M365 is not configured: set client_id and tenant_id in server/.m365.json")
    return f"https://login.microsoftonline.com/{c['tenant_id']}/oauth2/v2.0"


# --- Keychain ---------------------------------------------------------------

def _kc_get() -> str:
    r = subprocess.run(["security", "find-generic-password", "-s", _KC_SERVICE,
                        "-a", _KC_ACCOUNT, "-w"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def _kc_set(token: str) -> None:
    subprocess.run(["security", "add-generic-password", "-U", "-s", _KC_SERVICE,
                    "-a", _KC_ACCOUNT, "-w", token], capture_output=True, check=True)


def _kc_delete() -> None:
    subprocess.run(["security", "delete-generic-password", "-s", _KC_SERVICE,
                    "-a", _KC_ACCOUNT], capture_output=True)


def status() -> dict:
    c = config()
    configured = bool(c["client_id"] and c["tenant_id"])
    return {"configured": configured, "signed_in": configured and bool(_kc_get())}


def sign_out() -> None:
    _kc_delete()
    with _lock:
        _access.update(token=None, exp=0.0)


# --- Device-code sign-in ------------------------------------------------------

async def start_login() -> dict:
    """Begin device-code sign-in. Returns user_code, verification_uri, device_code."""
    r = await _send("POST", f"{_authority()}/devicecode",
                    data={"client_id": config()["client_id"], "scope": SCOPE})
    if r.status_code != 200:
        raise GraphError(r.json().get("error_description", r.text)[:300])
    d = r.json()
    return {k: d.get(k) for k in ("user_code", "verification_uri", "device_code",
                                  "interval", "expires_in", "message")}


async def poll_login(device_code: str) -> str:
    """One poll of the token endpoint: 'ok', 'pending', or raises GraphError."""
    r = await _send("POST", f"{_authority()}/token", data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "client_id": config()["client_id"], "device_code": device_code})
    d = r.json()
    if r.status_code == 200:
        _store_tokens(d)
        return "ok"
    if d.get("error") in ("authorization_pending", "slow_down"):
        return "pending"
    raise GraphError(d.get("error_description", d.get("error", "sign-in failed"))[:300])


def _store_tokens(d: dict) -> None:
    if d.get("refresh_token"):
        _kc_set(d["refresh_token"])
    with _lock:
        _access.update(token=d["access_token"],
                       exp=time.time() + int(d.get("expires_in", 3600)) - 120)


async def _token() -> str:
    with _lock:
        if _access["token"] and time.time() < _access["exp"]:
            return _access["token"]
    rt = _kc_get()
    if not rt:
        raise NotSignedIn("Not signed in to Microsoft 365")
    r = await _send("POST", f"{_authority()}/token", data={
            "grant_type": "refresh_token", "client_id": config()["client_id"],
            "refresh_token": rt, "scope": SCOPE})
    if r.status_code != 200:
        raise NotSignedIn("Microsoft 365 sign-in expired — sign in again")
    d = r.json()
    _store_tokens(d)
    return d["access_token"]


# --- Graph reads --------------------------------------------------------------

async def _get(url: str, params: dict | None = None, headers: dict | None = None,
               raw: bool = False):
    h = {"Authorization": f"Bearer {await _token()}", **(headers or {})}
    r = await _send("GET", url if url.startswith("http") else GRAPH + url,
                    params=params, headers=h)
    if r.status_code == 401:
        raise NotSignedIn("Microsoft 365 sign-in expired — sign in again")
    if r.status_code == 404:
        raise ItemGone(f"Graph HTTP 404: {r.text[:300]}")
    if r.status_code != 200:
        raise GraphError(f"Graph HTTP {r.status_code}: {r.text[:300]}")
    return r.content if raw else r.json()


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# Mail you sent, drafted, binned or that is junk is not "incoming".
SKIP_FOLDERS = ("sentitems", "drafts", "deleteditems", "junkemail", "outbox")


async def _skip_folder_ids() -> set[str]:
    ids = set()
    for name in SKIP_FOLDERS:
        try:
            ids.add((await _get(f"/me/mailFolders/{name}", {"$select": "id"}))["id"])
        except GraphError:
            pass   # a mailbox without that folder
    return ids


async def list_inbox_since(since: datetime, cap: int = 5000) -> list[dict]:
    """Received-mail headers at/after `since`, newest first, from every folder
    except SKIP_FOLDERS — Outlook rules file mail into subfolders, so Inbox
    alone misses it. No bodies."""
    skip = await _skip_folder_ids()
    url = "/me/messages"
    params = {
        "$filter": f"receivedDateTime ge {_iso(since)}",
        "$orderby": "receivedDateTime desc",
        "$select": "id,subject,from,receivedDateTime,hasAttachments,bodyPreview,parentFolderId",
        "$top": "100",
    }
    out: list[dict] = []
    while url and len(out) < cap:
        d = await _get(url, params)
        out.extend(m for m in d.get("value", []) if m.get("parentFolderId") not in skip)
        url, params = d.get("@odata.nextLink"), None   # nextLink carries the query
    return out[:cap]


async def set_read(mid: str, read: bool) -> None:
    await _patch(mid, {"isRead": bool(read)})


async def set_flagged(mid: str, flagged: bool) -> None:
    await _patch(mid, {"flag": {"flagStatus": "flagged" if flagged else "notFlagged"}})


async def create_reply_draft(mid: str, html: str, reply_all: bool) -> dict:
    """Save a reply as a DRAFT in Outlook's Drafts folder. Never sends: there is
    no /send call in this module and the scope has no Mail.Send.
    createReply builds the draft with the quoted thread; our text goes on top."""
    action = "createReplyAll" if reply_all else "createReply"
    d = await _write("POST", f"/me/messages/{mid}/{action}", {})
    quoted = (d.get("body") or {}).get("content", "")
    await _patch(d["id"], {"body": {"contentType": "HTML", "content": html + quoted}})
    return {"id": d["id"], "web_link": d.get("webLink")}


async def _patch(mid: str, body: dict) -> None:
    await _write("PATCH", f"/me/messages/{mid}", body)


async def _write(method: str, path: str, body: dict) -> dict:
    """Every Outlook write: isRead, the follow-up flag, and reply drafts."""
    for attempt in range(4):
        r = await _send(method, f"{GRAPH}{path}", json=body,
                        headers={"Authorization": f"Bearer {await _token()}"})
        if r.status_code != 429 or attempt == 3:
            break
        # Graph throttles at 4 concurrent requests per mailbox; wait as told.
        await asyncio.sleep(min(float(r.headers.get("Retry-After") or 2 ** attempt), 10))
    if r.status_code == 401:
        raise NotSignedIn("Microsoft 365 sign-in expired — sign in again")
    if r.status_code == 403:
        raise GraphError("Outlook refused the change: add Mail.ReadWrite to the Entra app, "
                         "grant consent, then sign out and in here")
    if r.status_code == 404:
        raise ItemGone(f"Graph HTTP 404: {r.text[:300]}")
    if r.status_code not in (200, 201):
        raise GraphError(f"Graph HTTP {r.status_code}: {r.text[:300]}")
    return r.json() if r.content else {}


async def get_message(mid: str, as_text: bool = False) -> dict:
    """One message. as_text=True asks Graph to convert the body to plain text."""
    sel = "id,subject,from,toRecipients,ccRecipients,receivedDateTime,hasAttachments,body"
    pref = 'outlook.body-content-type="text"' if as_text else 'outlook.body-content-type="html"'
    return await _get(f"/me/messages/{mid}", {"$select": sel}, {"Prefer": pref})


async def message_mime(mid: str) -> bytes:
    """The whole message as RFC 822 MIME — what an .eml file is."""
    return await _get(f"/me/messages/{mid}/$value", raw=True)


async def list_attachments(mid: str) -> list[dict]:
    d = await _get(f"/me/messages/{mid}/attachments",
                   {"$select": "id,name,size,contentType,isInline"})
    return d.get("value", [])


async def attachment_bytes(mid: str, aid: str) -> bytes:
    return await _get(f"/me/messages/{mid}/attachments/{aid}/$value", raw=True)
