import asyncio
import json
import os
import time
from datetime import datetime, timezone

from server import events, resume


def _err(uuid="u1", age=20, error="server_error", api="connection_failed"):
    ts = datetime.fromtimestamp(time.time() - age, timezone.utc).isoformat()
    return {"type": "assistant", "uuid": uuid, "isApiErrorMessage": True,
            "error": error, "apiError": api, "timestamp": ts}


def setup_function():
    resume._tries.clear()
    resume._done.clear()


def test_last_entry_skips_meta_and_partial_lines(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text('{"broken\n' + json.dumps(_err()) + "\n"
                 + json.dumps({"type": "system", "subtype": "x"}) + "\n")
    assert resume.last_entry(str(p))["uuid"] == "u1"


def test_resumes_transient_error_once_idle_and_waited():
    assert not resume.decide("s", _err(age=5), idle=True)        # too soon
    assert not resume.decide("s", _err(age=20), idle=False)      # pane busy
    assert resume.decide("s", _err(age=20), idle=True)
    assert not resume.decide("s", _err(age=4000), idle=True)     # stale history


def test_never_resumes_fatal_errors():
    for error in ("authentication_failed", "rate_limit", "invalid_request"):
        assert not resume.decide("s", _err(error=error), idle=True)


def test_backoff_and_cap_per_streak():
    resume._tries["s"] = 1
    assert not resume.decide("s", _err("u2", age=30), idle=True)   # 2nd waits 60s
    assert resume.decide("s", _err("u2", age=61), idle=True)
    resume._tries["s"] = resume.MAX_TRIES
    assert not resume.decide("s", _err("u3", age=999), idle=True)
    # a normal reply ends the streak
    assert not resume.decide("s", {"type": "assistant"}, idle=True)
    assert "s" not in resume._tries


def test_sweep_types_continue_and_does_not_repeat(monkeypatch, tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text(json.dumps(_err()) + "\n")
    sent = []
    monkeypatch.setattr(resume.tmuxio, "tmux_sessions", lambda: ["s"])
    monkeypatch.setattr(resume.tmuxio, "working_ids", lambda: set())
    monkeypatch.setattr(resume.tmuxio, "pending_ids", lambda: set())
    monkeypatch.setattr(resume.tmuxio, "_composer_has_text", lambda sid: False)
    monkeypatch.setattr(resume.parser, "session_path", lambda sid: str(p))
    monkeypatch.setattr(resume.tmuxio, "say", lambda sid, t: sent.append((sid, t)) or {"ok": True})
    resume.sweep()
    resume.sweep()
    assert sent == [("s", "continue")]
    assert resume.status()["log"][0]["try"] == 1


def test_diff_reports_changed_added_and_removed():
    assert events.diff({"a": 1, "b": 2}, {"a": 1, "b": 3, "c": 0}) == {"b", "c"}
    assert events.diff({"a": 1}, {}) == {"a"}


def test_publish_reaches_subscriber_from_another_thread():
    async def run():
        sub = events.subscribe()
        import threading
        threading.Thread(target=events.publish, args=({"sid": "x"},)).start()
        ev = await asyncio.wait_for(sub[1].get(), 2)
        events.unsubscribe(sub)
        return ev
    assert asyncio.run(run()) == {"sid": "x"}


def test_foreign_origin_and_host_are_refused():
    from fastapi.testclient import TestClient
    from server.app import app
    c = TestClient(app)
    assert c.get("/api/auto-resume").status_code == 200
    assert c.get("/api/auto-resume", headers={"Origin": "http://127.0.0.1:8765"}).status_code == 200
    assert c.post("/api/auto-resume", headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.get("/api/auto-resume", headers={"Host": "evil.example"}).status_code == 403
    assert c.get("/api/auto-resume", headers={"Origin": "null"}).status_code == 403


def test_session_path_follows_compaction_fork(tmp_path, monkeypatch):
    from server import parser
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setattr(parser, "PROJECTS_DIR", str(tmp_path))
    parser._fork_parents.clear()
    (proj / "old.jsonl").write_text(json.dumps({"type": "user"}) + "\n")
    head = [{"type": "session-owner"},
            {"type": "system", "subtype": "compact_boundary",
             "forkedFrom": {"sessionId": "old"}}]
    (proj / "new.jsonl").write_text("".join(json.dumps(d) + "\n" for d in head))
    # A user --fork-session copy is a separate conversation: not followed.
    (proj / "branch.jsonl").write_text(json.dumps(
        {"type": "system", "forkedFrom": {"sessionId": "new"}}) + "\n")
    assert parser.session_path("old") == str(proj / "new.jsonl")
    assert parser.live_id("old") == "new" and parser.live_id("gone") == "gone"
    files = events._files()
    assert files["old"][1] == files["new"]       # child writes wake the root id
    # Resuming the old id later carries on in the original: the fork is now stale.
    later = os.path.getmtime(proj / "new.jsonl") + 60
    os.utime(proj / "old.jsonl", (later, later))
    assert parser.session_path("old") == str(proj / "old.jsonl")
    assert parser.session_path("new") == str(proj / "new.jsonl")
    assert parser.session_path("gone") is None
