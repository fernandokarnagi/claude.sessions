"""
What autonomy will and won't answer for you.

A permission gate asks about risk ("run this command?"), and the autonomy level
says how much risk the human already signed off on — so yolo can press yes. A
multiple-choice question asks about the work ("which approach?"), and no level
implies an answer to that. Those wait for a human at every level, including
yolo.
"""

import pytest

from server import app, autonomy


def gate(*labels, **extra):
    p = {"question": "Do you want to proceed?", "context": "",
         "options": [{"num": i + 1, "label": l} for i, l in enumerate(labels)]}
    p.update(extra)
    return p


# --- permission gates: yolo answers them ------------------------------------

def test_claude_code_gate_is_not_a_choice():
    p = gate("Yes", "Yes, and don't ask again for Bash commands",
             "No, and tell Claude what to do differently (esc)")
    assert not autonomy.is_choice(p)
    assert autonomy.decide("yolo", p) == 1


def test_opencode_gate_is_not_a_choice():
    p = gate("Allow once", "Allow always", "Reject", stage="permission")
    assert not autonomy.is_choice(p)
    assert autonomy.decide("yolo", p) == 1


def test_agy_gate_is_not_a_choice():
    p = gate("✓ Approve (ctrl+k)", "⚙ Manage (alt+j)", "✕ Reject (esc)", agy=True)
    assert not autonomy.is_choice(p)
    assert autonomy.decide("yolo", p) == 1


def test_trust_prompt_still_answered():
    p = gate("Yes, proceed", "No, cancel")
    assert autonomy.decide("yolo", p) == 1


# --- multiple choice: nobody auto-answers -----------------------------------

def test_numbered_choices_are_left_to_the_human():
    p = gate("Postgres", "MySQL", "SQLite", "DynamoDB")
    assert autonomy.is_choice(p)
    assert autonomy.decide("yolo", p) is None
    assert autonomy.decide("auto-safe", p) is None


def test_choice_survives_a_safe_sounding_blob():
    # auto-safe used to approve anything that read read-only; a question about
    # which file to read is still a question.
    p = gate("Read the parser", "Read the runner", "Read both")
    p["question"] = "Which file should I read first?"
    assert autonomy.decide("auto-safe", p) is None


def test_choice_with_one_yes_looking_row_is_still_a_choice():
    # No way to say no => not a permission gate, whatever the first row says.
    p = gate("Yes, use Redis", "Use Memcached", "Use in-process cache")
    assert autonomy.is_choice(p)
    assert autonomy.decide("yolo", p) is None


def test_opencode_ask_dialog_is_a_choice():
    p = gate("Allow it", "Reject it", stage="ask")
    assert autonomy.is_choice(p)
    assert autonomy.decide("yolo", p) is None


def test_free_text_row_is_a_choice():
    p = gate("Allow", "Reject", "Type your own answer", custom=3)
    assert autonomy.is_choice(p)


def test_checkbox_widget_is_a_choice():
    # A digit toggles a checkbox here — pressing one never submits an answer.
    p = gate("Yes", "No", multi=True)
    assert autonomy.is_choice(p)
    assert autonomy.decide("yolo", p) is None


def test_manual_answers_nothing():
    assert autonomy.decide("manual", gate("Yes", "No")) is None


# --- what the dashboard shows: only gates a human has to answer --------------

@pytest.fixture
def watching(monkeypatch):
    monkeypatch.delenv("AUTONOMY_DISABLED", raising=False)
    monkeypatch.setattr(autonomy, "_started", True)
    monkeypatch.setattr(autonomy, "_paused", False)
    monkeypatch.setattr(autonomy, "_hidden", {})
    monkeypatch.setattr(autonomy, "_fails", {})
    levels = {"y": "yolo", "q": "yolo", "s": "auto-safe"}
    monkeypatch.setattr(autonomy, "all", lambda: levels)
    monkeypatch.setattr(autonomy, "get", lambda sid: levels.get(sid, "manual"))


def test_only_gates_autonomy_will_answer_are_hidden(watching):
    bash = gate("Yes", "No", context="Bash command rm x")
    assert autonomy.will_answer("y", bash)
    assert not autonomy.will_answer("s", bash)
    assert not autonomy.will_answer("m", bash)
    assert not autonomy.will_answer("y", gate("Red", "Blue"))
    assert not autonomy.will_answer("y", None)


def test_a_gate_autonomy_cannot_clear_is_shown(watching, monkeypatch):
    p = gate("Yes", "No")
    assert autonomy.will_answer("y", p)
    monkeypatch.setattr(autonomy, "_paused", True)
    assert not autonomy.will_answer("y", p)
    monkeypatch.setattr(autonomy, "_paused", False)
    now = autonomy.time.time()
    monkeypatch.setattr(autonomy.time, "time", lambda: now + autonomy.HIDE_SECS + 1)
    assert not autonomy.will_answer("y", p)          # still up: show it
    autonomy._mark_answered("y", autonomy._sig(p))
    assert autonomy.will_answer("y", p)              # same command, new gate
    autonomy._fails["y"] = (autonomy._sig(p), autonomy.MAX_ATTEMPTS)
    assert not autonomy.will_answer("y", p)          # watcher gave up


def test_session_endpoint_and_board_leave_out_a_self_answered_gate(watching, monkeypatch):
    prompts = {"y": gate("Yes", "No"), "q": gate("Red", "Blue"), "m": gate("Yes", "No")}
    state = {k: {"prompt": p, "spinner": "", "error": None} for k, p in prompts.items()}
    monkeypatch.setattr(app.sdkio, "state", lambda: state)
    monkeypatch.setattr(app.tmuxio, "pending_ids", lambda: set(prompts))
    monkeypatch.setattr(app.tmuxio, "pending", prompts.get)
    assert app.api_tmux("y")["prompt"] is None
    assert app.api_tmux("m")["prompt"] == prompts["m"]
    assert autonomy.human_gated_ids() == {"q", "m"}
    prompts["y"] = None                              # answered, cache still lists it
    assert autonomy.human_gated_ids() == {"q", "m"}


def test_opencode_status_while_autonomy_answers(watching, monkeypatch):
    monkeypatch.setattr(app.tmuxio, "opencode_pending", lambda sid: gate("Yes", "No"))
    monkeypatch.setattr(app.tmuxio, "opencode_working", lambda sid: False)
    for on_sdk, want in ((True, ("THINKING", False)), (False, ("WAITING", True))):
        monkeypatch.setattr(app.sdkio, "has", lambda sid: on_sdk)
        s = {}
        app._apply_opencode_live(s, "y")
        assert (s["status"], s["pending_approval"]) == want
