"""
events.py — push "session X changed" to browsers over SSE (/api/events).

One sweep thread, active only while a browser is subscribed:
  - every SWEEP_SECS: size+mtime of every Claude transcript;
  - every PANE_SECS: each live pane's state (working / at a gate / error banner),
    since a permission gate or spinner changes the screen, not the transcript.
A difference from the last sweep emits {"sid": id}.

Events carry no data. The browser refetches through the same endpoints it always
polled, so an event can never show stale or extra data; polling stays on as a
slow fallback in case the stream drops.
"""

from __future__ import annotations

import asyncio
import glob
import os
import threading
import time

from . import parser, tmuxio

SWEEP_SECS = 0.5
PANE_SECS = 1.0
PING_SECS = 10.0

_subs: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
_lock = threading.Lock()
_started = False


def subscribe() -> tuple[asyncio.AbstractEventLoop, asyncio.Queue]:
    sub = (asyncio.get_running_loop(), asyncio.Queue(maxsize=1000))
    with _lock:
        _subs.add(sub)
    return sub


def unsubscribe(sub) -> None:
    with _lock:
        _subs.discard(sub)


def publish(ev: dict) -> None:
    with _lock:
        subs = list(_subs)
    for loop, q in subs:
        try:
            loop.call_soon_threadsafe(_put, q, ev)
        except RuntimeError:
            pass                      # loop closed: its stream is going away


def _put(q: asyncio.Queue, ev: dict) -> None:
    if not q.full():                  # a stalled client loses events, not memory
        q.put_nowait(ev)


def _files() -> dict[str, tuple]:
    out: dict[str, tuple] = {}
    forks: list[tuple[str, tuple]] = []
    for p in glob.glob(os.path.join(parser.PROJECTS_DIR, "*", "*.jsonl")):
        try:
            st = os.stat(p)
        except OSError:
            continue
        sid = os.path.basename(p)[:-6]
        out[sid] = (st.st_size, st.st_mtime_ns)
        # A compacted-out file also wakes the page open on its root id.
        parent, seen = parser.fork_parent(p), {sid}
        while parent and parent not in seen:
            seen.add(parent)
            forks.append((parent, out[sid]))
            parent = parser.fork_parent(os.path.join(os.path.dirname(p), parent + ".jsonl"))
    for parent, st in forks:
        out[parent] = (out.get(parent), st)
    return out


def _panes() -> dict[str, tuple]:
    working, errors = tmuxio._scan_live_panes(PANE_SECS / 2)
    gated = tmuxio.pending_ids(PANE_SECS / 2)
    return {sid: (sid in working, sid in gated, errors.get(sid))
            for sid in tmuxio.tmux_sessions()}


def diff(old: dict, new: dict) -> set[str]:
    return {k for k in old.keys() | new.keys() if old.get(k) != new.get(k)}


def _loop() -> None:
    files = panes = None
    pane_at = 0.0
    while True:
        try:
            with _lock:
                listening = bool(_subs)
            if not listening:
                files = panes = None      # rebaseline when someone subscribes again
                time.sleep(1.0)
                continue
            changed: set[str] = set()
            f = _files()
            if files is not None:
                changed |= diff(files, f)
            files = f
            if time.monotonic() - pane_at >= PANE_SECS:
                pane_at = time.monotonic()
                p = _panes()
                if panes is not None:
                    changed |= diff(panes, p)
                panes = p
            for sid in changed:
                publish({"sid": sid})
        except Exception as e:  # noqa: BLE001 — a bad sweep must not kill the thread
            print(f"[events] sweep failed: {e}")
        time.sleep(SWEEP_SECS)


def start() -> None:
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, daemon=True, name="events").start()
