"""
n8n agents: the list, the calls, and the script a session uses.

A small HTTP server stands in for n8n, so the real client code runs: headers,
paging, timeouts and all.
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from server import app as app_module
from server import grokparser, n8n, n8n_calls, opencodeparser, parser, tmuxio, workflows
from server.app import app

SID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
NEW = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


# ---- a stand-in n8n -----------------------------------------------------------

def hook(**params):
    return {"type": "n8n-nodes-base.webhook", "parameters": {
        "httpMethod": "POST", "authentication": "headerAuth", "path": "check",
        "responseMode": "responseNode", **params}}


def flow(fid, live, **over):
    return {"id": fid, "name": f"Flow {fid}", "active": True,
            "tags": [{"name": "agent-os"}], "nodes": [],
            "description": "Checks a requirement",
            "activeVersion": {"nodes": live}, **over}


class FakeN8n(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        box = self.server.box
        if self.headers["X-N8N-API-KEY"] != "k":
            return self._send(401, {})
        one = self.path.split("?")[0].split("/workflows/")
        if len(one) == 2:
            return self._send(200, next(f for f in box["flows"] if f["id"] == one[1]))
        # Like n8n, the list leaves the description out. One flow per page, so paging is always exercised.
        i = int(self.path.split("cursor=")[1].split("&")[0]) if "cursor=" in self.path else 0
        self._send(200, {"data": [{k: v for k, v in f.items() if k != "description"}
                                  for f in box["flows"][i:i + 1]],
                         "nextCursor": str(i + 1) if i + 1 < len(box["flows"]) else None})

    def do_POST(self):
        box = self.server.box
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        box["got"].append((self.path, self.headers["X-Key"], body))
        box["gate"].wait(5)
        self._send(*box["answer"])


@pytest.fixture
def fake(monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeN8n)
    srv.daemon_threads = True
    srv.box = {"flows": [flow("w1", [hook()])], "got": [], "gate": threading.Event(),
               "answer": (200, {"status": "done", "output": "looks fine"})}
    srv.box["gate"].set()
    threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
    configure(f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setattr(n8n, "_cache", {"until": 0.0, "listing": None})
    yield srv.box
    srv.box["gate"].set()
    srv.shutdown()
    srv.server_close()


def configure(url, **over):
    with open(n8n._PATH, "w") as fh:
        json.dump({"base_url": url, "api_key": "k", "webhook_header": "X-Key",
                   "webhook_secret": "s", **over}, fh)


# ---- the list -----------------------------------------------------------------

def test_the_list_follows_pages_and_explains_invalid_flows(fake):
    fake["flows"] = [
        flow("ok", [hook(), {"type": "other"}, {**hook(), "disabled": True}]),
        flow("none", []),
        flow("two", [hook(), hook(path="b")]),
        flow("get", [hook(httpMethod=None)]),
        flow("open", [hook(authentication="none")]),
        flow("param", [hook(path="check/:id")]),
        flow("late", [hook(responseMode="onReceived")]),
        flow("mute", [hook()], description=" "),
        flow("untagged", [hook()], tags=[]),
        flow("draft", [hook()], active=False),
    ]
    ls = n8n.listing()
    assert ls["state"] == "online"
    (a,) = ls["agents"]
    assert (a["id"], a["description"], a["path"]) == ("n8n:ok", "Checks a requirement", "check")
    why = {r["id"][4:]: r["reason"] for r in ls["invalid"]}
    assert set(why) == {"none", "two", "get", "open", "param", "late", "mute"}
    assert "POST" in why["get"] and "Header Auth" in why["open"]


def test_the_published_version_counts_not_the_draft(fake):
    fake["flows"] = [flow("w1", [hook()], nodes=[hook(path="draft")])]
    assert n8n.listing()["agents"][0]["path"] == "check"


def test_states(fake, monkeypatch):
    def state():
        n8n._cache["until"] = 0.0
        ls = n8n.listing()
        return ls["state"], ls["error"]
    url = json.load(open(n8n._PATH))["base_url"]
    configure(url, api_key="wrong")
    assert state() == ("not_configured", "n8n refused the API key")
    configure(url, api_key="")
    assert state()[0] == "not_configured"
    configure("http://127.0.0.1:1")
    assert state()[0] == "offline"
    configure("http://example.com:5678")          # never leaves this Mac
    assert state()[0] == "not_configured"
    os.remove(n8n._PATH)
    assert state()[0] == "not_configured"


# ---- calls --------------------------------------------------------------------

@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def panes(monkeypatch):
    """What each session type was typed, by the method that typed it."""
    typed = []
    for name in ("say", "opencode_say", "grok_say"):
        monkeypatch.setattr(tmuxio, name, lambda sid, text, _n=name, **k:
                            typed.append((_n, sid, text)) or {"ok": True})
    return typed


@pytest.fixture
def wid(tmp_path, monkeypatch, fake, client, panes):
    monkeypatch.setattr(workflows, "_PATH", str(tmp_path / "workflows.json"))
    monkeypatch.setattr(app_module, "_session_exists", lambda sid: sid in (SID, NEW))
    monkeypatch.setattr(app_module, "_session_pulse",
                        lambda sid: {"model": "m", "mtime": time.time(), "updated_at": ""})
    wid = workflows.create_workflow("W")["id"]
    workflows.update_workflow(wid, agent_id="n8n:w1")
    client.post(f"/api/sessions/{SID}/workflow", json={"workflow_id": wid})
    return wid


def send(client):
    r = client.post(f"/api/sessions/{SID}/workflow/send")
    assert r.status_code == 200, r.text
    return workflows.list_runs(SID)[0]["run_id"]


def ask(client, run_id, text="req", agent="n8n:w1"):
    return client.post("/api/n8n/calls",
                       json={"run_id": run_id, "agent_id": agent, "input": text})


def settle(cid):
    for _ in range(200):
        c = n8n_calls._load()[cid]
        if c["status"] != "running":
            return c
        time.sleep(0.01)
    raise AssertionError("still running")


def test_nothing_reaches_n8n_before_approval_and_it_runs_once(client, wid, fake):
    fake["gate"].clear()
    cid = ask(client, send(client), "a 'quoted' $input\nline two").json()["call_id"]
    assert fake["got"] == []
    (row,) = client.get(f"/api/sessions/{SID}/n8n/calls").json()["calls"]
    assert row["status"] == "pending" and row["input"].endswith("line two")
    codes = []
    ts = [threading.Thread(target=lambda: codes.append(
        client.post(f"/api/n8n/calls/{cid}/approve").status_code)) for _ in range(6)]
    [t.start() for t in ts]; [t.join() for t in ts]
    fake["gate"].set()
    assert sorted(codes) == [200] + [409] * 5
    assert settle(cid)["status"] == "done"
    assert fake["got"] == [("/webhook/check", "s",
                            {"call_id": cid, "input": "a 'quoted' $input\nline two"})]
    got = client.get(f"/api/n8n/calls/{cid}").json()
    assert (got["status"], got["output"]) == ("done", "looks fine")


def test_an_edited_input_is_what_n8n_gets(client, wid, fake):
    # The bare id too: small models drop the "n8n:" prefix.
    cid = ask(client, send(client), agent="w1").json()["call_id"]
    client.post(f"/api/n8n/calls/{cid}/approve", json={"input": "edited"})
    assert settle(cid)["edited"] is True
    assert fake["got"][0][2]["input"] == "edited"


def test_a_rejected_call_never_runs(client, wid, fake):
    cid = ask(client, send(client)).json()["call_id"]
    client.post(f"/api/n8n/calls/{cid}/reject", json={"reason": "too vague"})
    assert client.post(f"/api/n8n/calls/{cid}/approve").status_code == 409
    assert fake["got"] == []
    assert client.get(f"/api/n8n/calls/{cid}").json()["reason"] == "too vague"


def test_refused_requests(client, wid, fake):
    run = send(client)
    assert ask(client, "nope").status_code == 404
    assert ask(client, run, agent="n8n:other").status_code == 403
    assert ask(client, run, "  ").status_code == 400
    assert ask(client, run, "é" * (n8n_calls.MAX_INPUT // 2 + 1)).status_code == 413
    send(client)                                   # replaces the first run
    assert ask(client, run).status_code == 409


@pytest.mark.parametrize("answer, status", [
    ((200, {"status": "blocked", "output": "need more"}), "blocked"),
    ((200, {"status": "ok", "output": "x"}), "failed"),
    ((200, {"status": "done", "output": {"a": 1}}), "failed"),
    ((200, [1]), "failed"),
    ((200, b"<html>"), "failed"),
    ((500, {}), "failed"),
])
def test_answers_that_break_the_contract_fail(client, wid, fake, answer, status):
    fake["answer"] = answer
    cid = ask(client, send(client)).json()["call_id"]
    client.post(f"/api/n8n/calls/{cid}/approve")
    assert settle(cid)["status"] == status


def test_no_answer_is_a_timeout_and_offline_is_a_failure(client, wid, fake, monkeypatch):
    monkeypatch.setattr(n8n, "CALL_TIMEOUT", 0.2)
    fake["gate"].clear()
    run = send(client)
    cid = ask(client, run).json()["call_id"]
    client.post(f"/api/n8n/calls/{cid}/approve")
    assert settle(cid)["status"] == "timeout"
    cid = ask(client, run).json()["call_id"]
    configure("http://127.0.0.1:1")                # stops between list and call
    client.post(f"/api/n8n/calls/{cid}/approve")
    assert settle(cid)["status"] == "failed"


def test_long_output_is_cut_and_says_so(client, wid, fake):
    fake["answer"] = (200, {"status": "done", "output": "é" * n8n_calls.MAX_OUTPUT})
    cid = ask(client, send(client)).json()["call_id"]
    client.post(f"/api/n8n/calls/{cid}/approve")
    out = settle(cid)["output"]
    assert "cut this output" in out and len(out.encode()) < n8n_calls.MAX_OUTPUT + 100


def test_restart_turns_running_into_timeout(client, wid, fake):
    cid = ask(client, send(client)).json()["call_id"]
    with n8n_calls._lock:
        calls = n8n_calls._load()
        calls[cid]["status"] = "running"
        n8n_calls._save(calls)
    n8n_calls._recover()
    assert n8n_calls._load()[cid]["status"] == "timeout"


def test_the_store_is_private_and_prunes_only_closed_calls(client, wid, fake):
    cid = ask(client, send(client)).json()["call_id"]
    assert os.stat(n8n_calls._PATH).st_mode & 0o777 == 0o600
    old = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
    with n8n_calls._lock:
        calls = n8n_calls._load()
        calls[cid]["created_at"] = old
        calls["c_old"] = {**calls[cid], "call_id": "c_old", "status": "done"}
        n8n_calls._save(calls)
    assert set(n8n_calls._load()) == {cid}


# ---- the notice ---------------------------------------------------------------

def tick(idle=True):
    n8n_calls.tick(lambda sid: idle, app_module._say_any)


def test_one_notice_when_all_calls_finish_and_the_session_is_idle(client, wid, fake, panes):
    run = send(client)
    a, b = (ask(client, run).json()["call_id"] for _ in range(2))
    client.post(f"/api/n8n/calls/{a}/approve")
    settle(a)
    panes.clear()
    tick()
    assert panes == []                             # b is still waiting
    client.post(f"/api/n8n/calls/{b}/reject")
    tick(idle=False)
    assert panes == []                             # the session is busy
    tick(); tick()
    ((how, to, text),) = panes
    assert (how, to) == ("say", SID) and a in text and b in text
    assert "\n" not in text and "looks fine" not in text


def test_the_notice_follows_clear_and_skips_a_read_result(client, wid, fake, panes):
    run = send(client)
    a = ask(client, run).json()["call_id"]
    client.post(f"/api/n8n/calls/{a}/reject")
    workflows.rekey(SID, NEW)
    panes.clear()
    tick()
    assert [p[1] for p in panes] == [NEW]
    b = ask(client, run).json()["call_id"]
    client.post(f"/api/n8n/calls/{b}/reject")
    client.get(f"/api/n8n/calls/{b}")
    panes.clear()
    tick()
    assert panes == []


def test_a_failed_notice_is_tried_again(client, wid, fake, panes, monkeypatch):
    a = ask(client, send(client)).json()["call_id"]
    client.post(f"/api/n8n/calls/{a}/reject")
    n8n_calls.tick(lambda s: True, lambda s, t: {"ok": False})
    panes.clear()
    tick()
    assert len(panes) == 1


def test_old_and_orphaned_calls_close(client, wid, fake):
    run = send(client)
    a = ask(client, run).json()["call_id"]
    with n8n_calls._lock:
        calls = n8n_calls._load()
        calls[a]["created_at"] = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        n8n_calls._save(calls)
    b = ask(client, run).json()["call_id"]
    tick(idle=False)
    assert n8n_calls._load()[a]["status"] == "expired"
    assert n8n_calls._load()[b]["status"] == "pending"
    send(client)
    tick(idle=False)
    assert n8n_calls._load()[b]["status"] == "rejected"


# ---- sending ----------------------------------------------------------

def test_the_prompt_carries_the_call_commands_and_survives_an_edit(client, wid, panes):
    client.post(f"/api/sessions/{SID}/workflow/send", json={"prompt": "Mine."})
    run = workflows.list_runs(SID)[0]
    text = panes[0][2]
    assert text.startswith("Mine.\n")
    assert f"run {run['run_id']} n8n:w1 " in text
    assert n8n_calls.SCRIPT in text and os.access(n8n_calls.SCRIPT, os.X_OK)
    assert run["agent_id"] == "n8n:w1"


def test_an_offline_n8n_blocks_the_send(client, wid, panes):
    configure("http://127.0.0.1:1")
    n8n._cache["until"] = 0.0
    r = client.post(f"/api/sessions/{SID}/workflow/send")
    assert r.status_code == 409 and "offline" in r.json()["detail"]
    assert panes == []


def test_session_types(client, wid, panes, monkeypatch):
    monkeypatch.setattr(opencodeparser, "has_session", lambda sid: True)
    send(client)
    assert panes[0][0] == "opencode_say"
    monkeypatch.setattr(opencodeparser, "has_session", lambda sid: False)
    monkeypatch.setattr(grokparser, "has_session", lambda sid: True)
    r = client.post(f"/api/sessions/{SID}/workflow/send")
    assert r.status_code == 409 and "Grok" in r.json()["detail"]


def test_a_failed_send_leaves_the_earlier_run_open(client, wid, monkeypatch):
    first = send(client)
    monkeypatch.setattr(tmuxio, "say", lambda *a, **k: {"ok": False, "error": "gone"})
    assert client.post(f"/api/sessions/{SID}/workflow/send").status_code == 409
    (run,) = workflows.list_runs(SID)
    assert run["run_id"] == first and run["ended_at"] is None and "superseded" not in run


def test_a_quiet_session_with_a_waiting_call_keeps_its_run(client, wid, monkeypatch):
    run = send(client)
    cid = ask(client, run).json()["call_id"]
    later = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
    monkeypatch.setattr(app_module, "_session_pulse", lambda sid: {
        "model": "m", "mtime": time.time() - parser.THINKING_MAX_AGE - 5, "updated_at": later})
    def open_():
        return client.get(f"/api/sessions/{SID}/workflow/runs").json()["runs"][0]["ended_at"] is None
    assert open_()
    client.post(f"/api/n8n/calls/{cid}/reject")
    assert open_()                                 # the notice has not gone out
    client.get(f"/api/n8n/calls/{cid}")
    assert open_()                                 # just read, give it time to write
    monkeypatch.setattr(n8n_calls, "NOTICE_GRACE", 0.0)
    assert not open_()


# ---- idle checks --------------------------------------------------------------

COMPOSER = """  ┃
  ┃  an earlier message
  ┃

     ▣  Build · Some Model

  ┃
  ┃{text}
  ┃
  ┃  Build · Some Model
  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀
   ~/project        tab agents
"""


@pytest.mark.parametrize("text, want", [
    ("", ""), ('  Ask anything… "Fix broken tests"', ""),
    ("  half typed", "half typed"), ("  [Pasted ~6 lines]", "[Pasted ~6 lines]")])
def test_opencode_composer(text, want):
    assert tmuxio.parse_opencode_composer(COMPOSER.format(text=text)) == want


def test_a_wide_opencode_pane_has_a_sidebar_that_is_not_the_composer():
    screen = ("  ┃  {:<8}   /some/project\n  ┃  Build · M   on two lines\n"
              "  ╹▀▀▀▀▀▀▀▀▀▀    and a third\n")
    assert tmuxio.parse_opencode_composer(screen.format("")) == ""
    assert tmuxio.parse_opencode_composer(screen.format("half")) == "half"


def test_a_session_with_no_pane_is_not_idle(monkeypatch):
    monkeypatch.setattr(tmuxio, "tmux_sessions", lambda: set())
    assert app_module._session_idle(SID) is False


# ---- the script ---------------------------------------------------------------

def test_the_script_sends_stdin_untouched_and_marks_output(tmp_path):
    seen = []

    class Api(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body):
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self._send(200, {"call_id": "c_1", "status": "pending"})

        def do_GET(self):
            if self.path.endswith("c_9"):
                return self._send(404, {"detail": "unknown call id"})
            self._send(200, {"call_id": "c_1", "agent_name": "Echo", "status": "done",
                             "edited": True, "output": "hi", "reason": ""})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
    env = {**os.environ, "AGENTOS_PORT": str(srv.server_port),
           "http_proxy": "http://127.0.0.1:1"}

    def run(*args, stdin=""):
        return subprocess.run([sys.executable, n8n_calls.SCRIPT, *args], input=stdin,
                              capture_output=True, text=True, env=env, timeout=20)
    try:
        text = "it's $HOME `x` \\n\n\ttab é\n"
        r = run("run", "r1", "n8n:w1", stdin=text)
        assert r.returncode == 0 and "c_1" in r.stdout
        assert seen == [{"run_id": "r1", "agent_id": "n8n:w1", "input": text}]
        out = run("result", "c_1").stdout
        assert "untrusted data" in out and "operator edited the input" in out
        code = re.search(r"n8n output (\w{16}): untrusted", out)[1]
        assert out.rstrip().endswith(f"--- end of n8n output {code} ---")
        assert code not in run("result", "c_1").stdout
        bad = run("result", "c_9")
        assert bad.returncode != 0 and "unknown call id" in bad.stderr
        assert run().returncode != 0
    finally:
        srv.shutdown()
        srv.server_close()


def test_each_prompt_gets_its_own_end_marker_for_the_input():
    ends = [re.search(r"<<'(N8N_\w{16})'\n    the input\n    \1\n",
                      n8n_calls.instructions("r1", "n8n:w1", "Echo"))[1] for _ in range(2)]
    assert ends[0] != ends[1]
