"""
notify.py — a macOS alert when a live session stops working and waits for you.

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
WORKING = {"THINKING", parser.DELEGATING}
BROWSERS = ("com.google.chrome", "com.apple.safari", "com.microsoft.edgemac",
            "org.mozilla.firefox", "com.brave.browser", "company.thebrowser.")

_state: dict[str, str] = {}   # sid -> "working" | "stopped" (WAITING seen once)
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


def show(title: str, text: str) -> None:
    # Text goes in as arguments, never into the script: a session title is
    # untrusted and must not be able to run AppleScript.
    subprocess.run(
        ["osascript", "-e", "on run argv", "-e",
         'display notification (item 1 of argv) with title "Agent OS" '
         'subtitle (item 2 of argv) sound name "Glass"',
         "-e", "end run", text, title],
        check=True, capture_output=True, timeout=10)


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
        show(s.get("title") or s["session_id"][:8], message(s))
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
