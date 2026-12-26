"""
notify.py — a coloured popup on the Mac (alert.js) when a live session stops working and waits for you.

Runs in the server, so it needs no browser tab, and stays quiet while the user
is looking at an Agent OS page. It reads the same list as the Attention page, where a prompt autonomy will answer itself still counts as
THINKING, so yolo sessions only alert when they need a human or are done.

Off with AGENTOS_NOTIFY=0. Does nothing where osascript is missing.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from typing import Callable

from . import events, parser

POLL_SECS = 5.0
SHOW_SECS = 5
ALERT_JS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "alert.js")
TODO_URL = f"http://127.0.0.1:{os.environ.get('PORT', '8765')}/session.html?from=attention"
WORKING = {"THINKING", parser.DELEGATING}
BROWSERS = ("com.google.chrome", "com.apple.safari", "com.microsoft.edgemac",
            "org.mozilla.firefox", "com.brave.browser", "company.thebrowser.")

_state: dict[str, str] = {}   # sid -> "working" | "stopped" (WAITING seen once)
_popups: dict[int, subprocess.Popen] = {}   # position on screen -> open popup
_started = False


def enabled() -> bool:
    return os.environ.get("AGENTOS_NOTIFY", "1") != "0" and bool(shutil.which("osascript"))


def finished(sessions: list[dict]) -> list[dict]:
    """Sessions that went from working to WAITING. WAITING must hold for two
    sweeps: a pane can lose its spinner for a moment between tool calls."""
    out, new = [], {}
    for s in sessions:
        sid, status = s["session_id"], s.get("status")
        if not s.get("live_tmux"):
            continue                       # killed or offline: nobody is waiting
        if status in WORKING:
            new[sid] = "working"
        elif status == "WAITING" and _state.get(sid) == "working":
            new[sid] = "stopped"
        elif status == "WAITING" and _state.get(sid) == "stopped":
            out.append(s)
    _state.clear()
    _state.update(new)
    return out


def message(s: dict) -> str:
    if s.get("pending_approval"):
        return "Needs your answer"
    if s.get("error"):
        return f"Stopped on an error: {s['error']}"[:200]
    return "Finished, waiting for you"


def colour(s: dict) -> str:
    if s.get("pending_approval"):
        return "C2410C"                # orange: needs an answer
    return "B91C1C" if s.get("error") else "15803D"   # red: error, green: finished


def show(title: str, text: str, hex_colour: str) -> None:
    """Open the popup and return at once; it closes itself. A click opens To-do."""
    for slot, p in list(_popups.items()):
        if p.poll() is not None:
            if p.returncode:
                print(f"[notify] popup failed: exit {p.returncode}")
            del _popups[slot]
    slot = next(i for i in range(len(_popups) + 1) if i not in _popups)
    # Text goes in as arguments, never into the script: a session title is
    # untrusted and must not be able to run code.
    _popups[slot] = subprocess.Popen(
        ["osascript", "-l", "JavaScript", ALERT_JS, title, text, hex_colour,
         str(slot), str(SHOW_SECS), TODO_URL],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def browser_in_front() -> bool:
    try:
        front = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True,
                               timeout=5).stdout.strip()
        info = subprocess.run(["lsappinfo", "info", "-only", "bundleid", front],
                              capture_output=True, text=True, timeout=5).stdout.lower()
    except (OSError, subprocess.SubprocessError):
        return False                   # unknown: an extra alert beats a missed one
    return any(f'"{b}' in info for b in BROWSERS)


def watching() -> bool:
    """An open page is not enough: the browser still counts a page as visible
    when another app is in front of it."""
    return events.page_visible() and browser_in_front()


def sweep(sessions: list[dict]) -> None:
    done = finished(sessions)          # always: the state must follow every sweep
    if not done or watching():
        return
    for s in done:
        show(s.get("title") or s["session_id"][:8], message(s), colour(s))
        print(f"[notify] {s['session_id'][:8]} {message(s)}")


def _loop(listing: Callable[[], dict]) -> None:
    while True:
        try:
            sweep(listing()["sessions"])
        except Exception as e:  # noqa: BLE001 — a bad sweep must not kill the thread
            print(f"[notify] sweep failed: {e}")
        time.sleep(POLL_SECS)


def start(listing: Callable[[], dict]) -> None:
    global _started
    if _started or not enabled():
        return
    _started = True
    threading.Thread(target=_loop, args=(listing,), daemon=True, name="notify").start()
