"""
resume.py — type "continue" into a live Claude session whose last turn died on
a transient API error (stream cut mid-response, idle watchdog, lost connection,
computer slept).

Claude Code records such a turn as a synthetic assistant entry with
`isApiErrorMessage: true` and does not retry it on its own, so the session sits
idle until someone notices. This sweep notices.

Only transient kinds are retried (`error` server_error / unknown). Login expiry,
usage limits and proxy blocks (403) are not: "continue" cannot fix them and
would only burn tries. Each error streak gets MAX_TRIES resumes with growing
waits; a streak ends as soon as the transcript ends on anything else.

Off with AGENTOS_AUTO_RESUME=0, and paused with the fleet's autonomy pause.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from datetime import datetime
from typing import Optional

from . import autonomy, parser, tmuxio

POLL_SECS = 5.0
RETRYABLE = {"server_error", "unknown"}
WAITS = (15, 60, 180)        # seconds after the error before resume 1, 2, 3
MAX_TRIES = len(WAITS)
MAX_AGE = 30 * 60            # older errors are history, not something to resume
TEXT = "continue"

_tries: dict[str, int] = {}  # sid -> resumes sent in the current error streak
_done: set[str] = set()      # error entry uuids already answered
_log: deque = deque(maxlen=50)
_started = False


def enabled() -> bool:
    return os.environ.get("AGENTOS_AUTO_RESUME", "1") != "0"


def last_entry(path: str, tail: int = 65536) -> Optional[dict]:
    """The transcript's last user/assistant entry (meta lines skipped)."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - tail))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for ln in reversed(lines):
        try:
            d = json.loads(ln)
        except ValueError:
            continue                  # partial first line of the tail, or junk
        if d.get("type") in ("user", "assistant") and not d.get("isMeta"):
            return d
    return None


def retryable(d: Optional[dict]) -> bool:
    return bool(d and d.get("isApiErrorMessage") and d.get("error") in RETRYABLE)


def _age(d: dict) -> float:
    try:
        ts = datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError):
        return float("inf")
    return time.time() - ts


def decide(sid: str, d: Optional[dict], idle: bool) -> bool:
    """True when `sid` should get a "continue" now. Updates the streak state."""
    if not retryable(d):
        _tries.pop(sid, None)         # turn ended normally (or on a fatal error)
        return False
    n = _tries.get(sid, 0)
    age = _age(d)
    return (idle and d.get("uuid") not in _done and n < MAX_TRIES
            and WAITS[n] <= age <= MAX_AGE)


def sweep() -> None:
    live = tmuxio.tmux_sessions()
    if not live:
        return
    busy = tmuxio.working_ids() | tmuxio.pending_ids()
    for sid in live:
        path = parser.session_path(sid)
        if not path:
            continue                  # not a Claude session (grok/agy/opencode pane)
        d = last_entry(path)
        idle = sid not in busy and not tmuxio._composer_has_text(sid)
        if not decide(sid, d, idle):
            continue
        res = tmuxio.say(sid, TEXT)
        _done.add(d.get("uuid"))
        n = _tries[sid] = _tries.get(sid, 0) + 1
        why = (d.get("apiError") or d.get("error") or "api error")
        entry = {"at": time.time(), "sid": sid, "try": n, "why": why,
                 "ok": bool(res.get("ok")), "error": res.get("error")}
        _log.appendleft(entry)
        print(f"[resume] {sid[:8]} {why} → continue ({n}/{MAX_TRIES})"
              f"{'' if entry['ok'] else ' FAILED: ' + str(entry['error'])}")


def _loop() -> None:
    while True:
        try:
            if enabled() and not autonomy.is_paused():
                sweep()
        except Exception as e:  # noqa: BLE001 — a bad sweep must not kill the thread
            print(f"[resume] sweep failed: {e}")
        time.sleep(POLL_SECS)


def start() -> None:
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, daemon=True, name="auto-resume").start()


def status() -> dict:
    return {"enabled": enabled(), "paused": autonomy.is_paused(),
            "max_tries": MAX_TRIES, "waits": WAITS, "log": list(_log)}
