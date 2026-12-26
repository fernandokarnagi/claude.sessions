"""macOS alerts: once per finished turn, and never for a flicker or a kill."""

import subprocess

import pytest

from server import notify


@pytest.fixture(autouse=True)
def clean():
    notify._state.clear()
    yield
    notify._state.clear()


def sweep(status, **kw):
    s = {"session_id": "a", "live_tmux": True, "status": status, **kw}
    return len(notify.finished([s]))


@pytest.mark.parametrize("busy", ["THINKING", "DELEGATING"])
def test_alerts_once_when_work_stops(busy):
    assert [sweep(x) for x in (busy, "WAITING", "WAITING", "WAITING")] == [0, 0, 1, 0]
    assert [sweep(x) for x in (busy, "WAITING", "WAITING")] == [0, 0, 1]


def test_already_waiting_at_startup_is_silent():
    assert [sweep("WAITING") for _ in range(3)] == [0, 0, 0]


def test_flicker_is_silent():
    assert [sweep(x) for x in ("THINKING", "WAITING", "THINKING", "WAITING")] == [0] * 4


def test_killed_session_is_silent():
    sweep("THINKING")
    assert [sweep("WAITING", live_tmux=False) for _ in range(3)] == [0, 0, 0]


def test_message_says_why():
    assert notify.message({"pending_approval": True}) == "Needs your answer"
    assert "boom" in notify.message({"error": "boom"})
    assert notify.message({}) == "Finished, waiting for you"


def test_title_is_an_argument_not_script(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append(cmd))
    evil = '" & (do shell script "id") & "'
    notify.show(evil, "text")
    assert calls[0][-1] == evil
    assert not any("do shell script" in a for a in calls[0][:-1])


@pytest.mark.parametrize("visible, front, alerts", [
    (True, "com.google.Chrome", 0),
    (True, "net.whatsapp.WhatsApp", 1),      # page visible behind another app
    (False, "com.google.Chrome", 1),         # Chrome, but on another tab
])
def test_quiet_only_while_looking_at_a_page(monkeypatch, visible, front, alerts):
    shown = []
    monkeypatch.setattr(notify, "show", lambda *a: shown.append(a))
    monkeypatch.setattr(notify.events, "page_visible", lambda: visible)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 0, stdout=f'"CFBundleIdentifier"="{front}"'))
    for status in ("THINKING", "WAITING", "WAITING"):
        notify.sweep([{"session_id": "a", "live_tmux": True, "status": status}])
    monkeypatch.setattr(notify.events, "page_visible", lambda: False)
    notify.sweep([{"session_id": "a", "live_tmux": True, "status": "WAITING"}])
    assert len(shown) == alerts      # and leaving the page later sends nothing late
