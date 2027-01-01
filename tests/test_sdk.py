"""The SDK sessions: gates, id moves, billing guard, tmuxio hand-off.

The Claude client and the opencode server are fakes; nothing here calls a model.
"""

import asyncio
import json
import os
import subprocess
import sys
import time
import types

import pytest
from claude_agent_sdk import (ConversationResetMessage, PermissionResultAllow,
                              PermissionResultDeny, ResultMessage, SystemMessage)
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from fastapi import HTTPException

from server import autonomy, models, sdk_runner, sdkio, tmuxio

PLAN = {"subscriptionType": "Claude Pro", "apiProvider": "firstParty"}


class FakeClient:
    account = PLAN

    def __init__(self, options):
        self.options, self.sent, self.closed = options, [], False
        self.inbox = asyncio.Queue()

    async def connect(self):
        pass

    async def disconnect(self):
        self.closed = True

    async def get_server_info(self):
        return {"account": self.account}

    async def query(self, text):
        self.sent.append(text)

    async def receive_messages(self):
        while True:
            m = await self.inbox.get()
            if m is None:
                return
            yield m


@pytest.fixture(autouse=True)
def fake_client(monkeypatch):
    monkeypatch.setattr(sdk_runner, "ClaudeSDKClient", FakeClient)
    monkeypatch.setattr(sdk_runner, "SESSIONS", {})


def result(sid, text="done", **kw):
    return ResultMessage(**{"subtype": "success", "duration_ms": 1, "duration_api_ms": 1,
                            "is_error": False, "num_turns": 1, "session_id": sid,
                            "result": text, **kw})


async def live(sid="s1"):
    s = sdk_runner.Session(sid, "/tmp", "haiku", False, {})
    await s.ready
    return s


async def ask(s, tool, inp, suggestions=()):
    t = asyncio.create_task(
        s._can_use_tool(tool, inp, types.SimpleNamespace(suggestions=list(suggestions))))
    await asyncio.sleep(0)
    return t


QUESTION = {"question": "Which colour?", "header": "Colour", "multiSelect": False,
            "options": [{"label": "Red", "description": "warm"},
                        {"label": "Blue", "description": ""}]}


def test_sessions_keep_claude_codes_own_system_prompt():
    async def go():
        s = await live()
        cmd = SubprocessCLITransport(prompt="", options=s.client.options)._build_command()
        assert not any(str(c).startswith("--system-prompt") for c in cmd)
    asyncio.run(go())


def reply(s, nums, text):
    """Answer the prompt that is showing, as the page does."""
    s.answer(nums, text, (s.state()["prompt"] or {}).get("id", ""))


def test_an_answer_only_reaches_the_prompt_it_was_given_for():
    async def go():
        s = await live()
        first = await ask(s, "Bash", {"command": "ls"})
        seen = s.state()["prompt"]["id"]
        second = await ask(s, "Bash", {"command": "rm -rf build"})
        first.cancel()                         # closes while the operator reads it
        await asyncio.gather(first, return_exceptions=True)
        for gate in (seen, ""):
            with pytest.raises(HTTPException):
                s.answer([1], "", gate)
        assert not second.done() and "rm -rf" in s.state()["prompt"]["context"]
        reply(s, [1], "")
        assert isinstance(await second, PermissionResultAllow)
    asyncio.run(go())


def test_bash_gate_is_one_yolo_can_approve():
    async def go():
        s = await live()
        t = await ask(s, "Bash", {"command": "ls -la"})
        p = s.state()["prompt"]
        assert "ls -la" in p["context"]
        assert not autonomy.is_choice(p)
        yes = autonomy._affirmative(p)
        assert (yes["num"] if isinstance(yes, dict) else yes) == 1
        reply(s, [1], "")
        assert s.state()["prompt"] is None
        r = await t
        assert isinstance(r, PermissionResultAllow) and r.updated_permissions is None
    asyncio.run(go())


def test_no_with_guidance_goes_on_and_a_bare_no_stops_the_turn():
    async def go():
        s = await live()
        t = await ask(s, "Write", {"file_path": "a", "content": "b"})
        reply(s, [2], "use b.txt")
        r = await t
        assert isinstance(r, PermissionResultDeny)
        assert (r.message, r.interrupt) == ("use b.txt", False)
        t = await ask(s, "Write", {"file_path": "a", "content": "b"})
        reply(s, [2], "")
        assert (await t).interrupt is True
    asyncio.run(go())


def test_dont_ask_again_applies_the_suggested_rules():
    async def go():
        s = await live()
        rule = types.SimpleNamespace(tool_name="Bash", rule_content="ls:*")
        sug = types.SimpleNamespace(rules=[rule])
        t = await ask(s, "Bash", {"command": "ls"}, [sug])
        assert "Bash(ls:*)" in s.state()["prompt"]["options"][1]["label"]
        reply(s, [2], "")
        assert (await t).updated_permissions == [sug]
    asyncio.run(go())


def test_long_input_says_how_much_is_hidden():
    p = sdk_runner.tool_prompt("Bash", {"command": "x" * 9000}, [])
    assert "more characters not shown" in p["context"]


def test_auto_safe_leaves_a_cut_prompt_to_a_human():
    def level(name, n):
        return autonomy.decide(name, sdk_runner.tool_prompt(
            "Read", {"file_path": "a" * n, "x": "; rm -rf /"}, []))
    short = sdk_runner.tool_prompt("Read", {"file_path": "a"}, [])
    assert autonomy.decide("auto-safe", short) == 1
    assert level("auto-safe", 9000) is None and level("yolo", 9000) == 1


def test_questions_are_asked_one_by_one_and_left_to_a_human():
    async def go():
        s = await live()
        many = {**QUESTION, "question": "Which sizes?", "multiSelect": True}
        t = await ask(s, "AskUserQuestion", {"questions": [QUESTION, many]})
        p = s.state()["prompt"]
        assert autonomy.is_choice(p) and p["options"][0]["label"] == "Red — warm"
        with pytest.raises(HTTPException):
            reply(s, [3], " ")                 # free text row with no text
        reply(s, [3], "Green")
        await asyncio.sleep(0.01)
        p = s.state()["prompt"]
        assert p["multi"] and autonomy.is_choice(p)
        reply(s, [1, 2], "")
        assert (await t).updated_input["answers"] == {
            "Which colour?": "Green", "Which sizes?": "Red, Blue"}
    asyncio.run(go())


def test_answers_that_match_nothing_are_refused():
    async def go():
        s = await live()
        with pytest.raises(HTTPException):
            reply(s, [1], "")
        t = await ask(s, "Bash", {"command": "ls"})
        for bad in ([9], [], [1, 2]):
            with pytest.raises(HTTPException):
                reply(s, bad, "")
        t.cancel()                             # what an interrupt does
        await asyncio.gather(t, return_exceptions=True)
        assert s.gates == []
    asyncio.run(go())


@pytest.mark.parametrize("account", [
    None, {}, {"tokenSource": "ANTHROPIC_AUTH_TOKEN"},
    {"apiKeySource": "ANTHROPIC_API_KEY", "tokenSource": "claude.ai"},
    {**PLAN, "apiKeySource": "ANTHROPIC_API_KEY"}])
def test_anything_but_a_plan_login_is_refused_before_a_prompt(monkeypatch, account):
    monkeypatch.setattr(FakeClient, "account", account)

    async def go():
        s = sdk_runner.Session("s1", "/tmp", "haiku", False, {})
        with pytest.raises(RuntimeError, match="Claude plan"):
            await s.ready
        await s.task
        assert s.client.closed and s.client.sent == [] and not sdk_runner.SESSIONS
    asyncio.run(go())


GATE = {"ANTHROPIC_BASE_URL": "http://mac:8080", "ANTHROPIC_AUTH_TOKEN": "t"}


def test_the_plan_login_and_a_gateway_never_mix(monkeypatch):
    env = {**GATE, "API_TIMEOUT_MS": "9", "ANTHROPIC_API_KEY": "k", "CLAUDECODE": "1"}
    for m in ("opus", "opus[1m]", "claude-opus-5", "default"):
        assert sdkio.session_env(m, env) == {"API_TIMEOUT_MS": "9"}
    assert sdkio.session_env("qwen", env) == {**GATE, "API_TIMEOUT_MS": "9"}
    for k in GATE:
        with pytest.raises(ValueError):
            sdkio.session_env("qwen", {**GATE, k: ""})
    monkeypatch.setattr(sdk_runner, "_shell_env", lambda: dict(os.environ))
    monkeypatch.setattr(FakeClient, "account", {"tokenSource": "ANTHROPIC_AUTH_TOKEN"})

    async def go():
        def req(**k):
            return sdk_runner.Start(session_id="s2", cwd="/tmp", **k)
        with pytest.raises(HTTPException):
            await sdk_runner.start(req(model="qwen"))
        r = await sdk_runner.start(req(model="qwen", env=GATE))
        assert r["gateway"] == "http://mac:8080"
        assert sdk_runner.SESSIONS["s2"].client.options.env == GATE
    asyncio.run(go())


def test_a_runner_that_ignores_the_gateway_gets_no_prompt(monkeypatch):
    sent = []
    monkeypatch.setattr(sdkio, "_ensure_runner", lambda: True)
    monkeypatch.setattr(sdkio, "_post", lambda p, *a, **k: sent.append(p) or {"ok": True})
    assert "out of date" in sdkio.start("x", os.getcwd(), "qwen", env=GATE)["error"]
    assert sent == ["/start", "/x/stop"]
    assert sdkio.start("x", os.getcwd(), "opus")["ok"]


def test_clean_env_drops_keys_and_inherited_session_markers(monkeypatch):
    fake = dict.fromkeys(("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDECODE",
                          "CLAUDE_CODE_SESSION_ID", "TMUX_SESSIONID",
                          "CLAUDE_CONFIG_DIR", "PATH"), "x")
    monkeypatch.setattr(sdk_runner.os, "environ", fake)
    sdk_runner._clean_env()
    left = sorted(fake)
    monkeypatch.undo()
    assert left == ["CLAUDE_CONFIG_DIR", "PATH"]


def test_each_start_reads_zshrc_afresh(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    for k, v in {"HOME": str(tmp_path), "https_proxy": "http://old:1", "GONE": "x"}.items():
        os.environ[k] = v
    rc = tmp_path / ".zshrc"

    async def go():
        for n in ("1", "2"):
            rc.write_text(f"echo hello\nexport https_proxy=http://new:{n}\n"
                          "export ANTHROPIC_API_KEY=x\nexport TWO='a\nb=c'\n")
            await sdk_runner.start(sdk_runner.Start(session_id=n, cwd="/tmp", model="haiku"))
            assert os.environ["https_proxy"] == f"http://new:{n}"
            assert os.environ["TWO"] == "a\nb=c"
            assert "GONE" not in os.environ and "ANTHROPIC_API_KEY" not in os.environ
        rc.write_text("exit 1\n")
        with pytest.raises(HTTPException, match="zshrc"):
            await sdk_runner.start(sdk_runner.Start(session_id="3", cwd="/tmp", model="haiku"))
        assert os.environ["https_proxy"] == "http://new:2"
    asyncio.run(go())


def test_clear_moves_the_session_to_its_new_id():
    async def go():
        s = await live("old")
        t = asyncio.create_task(sdk_runner.reset("old"))
        await asyncio.sleep(0)
        assert s.client.sent == ["/clear"]
        s.client.inbox.put_nowait(ConversationResetMessage(
            new_conversation_id="n", uuid="u", session_id="old"))
        s.client.inbox.put_nowait(SystemMessage(subtype="init", data={"session_id": "new"}))
        s.client.inbox.put_nowait(result("new"))
        assert (await t)["session_id"] == "new"
        await asyncio.sleep(0.01)
        assert list(sdk_runner.SESSIONS) == ["new"] and not s.busy
        await sdk_runner.stop("new")
        assert s.client.closed and not sdk_runner.SESSIONS
    asyncio.run(go())


def test_a_dead_claude_process_leaves_the_live_list():
    async def go():
        s = await live()
        s.client.inbox.put_nowait(None)
        await s.task
        assert not sdk_runner.SESSIONS
    asyncio.run(go())


def test_errors_show_but_an_interrupt_is_not_one():
    async def go():
        s = await live()
        s._note(result("s1", "limit reached", is_error=True))
        assert s.state()["error"] == "limit reached"
        await s.say("again")
        assert s.state()["error"] is None and s.state()["working"]
        s._note(result("s1", None, is_error=True, subtype="error_during_execution"))
        assert s.state()["error"] is None and not s.state()["working"]
    asyncio.run(go())


# --- opencode ---------------------------------------------------------------

FAKE_OPENCODE = """#!%s
import base64, json, os, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
LOG, NEW = open(os.environ["LOG"], "a"), []
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def out(self, code, body=b""):
        self.send_response(code); self.send_header("content-length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        want = "opencode:" + os.environ["OPENCODE_SERVER_PASSWORD"]
        if self.headers.get("authorization") != "Basic " + base64.b64encode(want.encode()).decode():
            return self.out(401)
        if self.path == "/event":
            self.send_response(200); self.end_headers()
            self.wfile.write(b'data: {"type": "server.connected", "properties": {}}\\n\\n')
            self.wfile.flush(); threading.Event().wait()
        path = self.path.split("?")[0]
        self.out(200, json.dumps([{"name": "init"}] if path == "/command" else
                                 [] if path.endswith("/message") else {"agent": "plan"}).encode())
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or "null")
        print(json.dumps([self.path, body]), file=LOG, flush=True)
        if self.path == "/session":
            NEW.append(1); return self.out(200, b'{"id": "ses_%%d"}' %% len(NEW))
        self.out(204)
s = ThreadingHTTPServer(("127.0.0.1", 0), H)
print("opencode server listening on http://127.0.0.1:%%d" %% s.server_port, flush=True)
s.serve_forever()
""" % sys.executable


@pytest.fixture
def opencode(tmp_path, monkeypatch):
    """Start a session on a fake `opencode serve`; `posts()` is what reached it."""
    binary, log = tmp_path / "opencode", tmp_path / "log"
    binary.write_text(FAKE_OPENCODE)
    binary.chmod(0o755)
    log.touch()
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")

    async def start():
        s = sdk_runner.OpencodeSession("", str(tmp_path), "prov/mod/el", sdk_runner.opencode_env(
            {"OPENCODE_BIN": str(binary), "LOG": str(log)}))
        await s.ready
        return s

    def posts():
        return [json.loads(l) for l in log.read_text().splitlines()]
    return types.SimpleNamespace(start=start, posts=posts)


def oc_event(s, kind, **p):
    s._note({"type": kind, "properties": p})


PERMISSION = {"id": "per_1", "sessionID": "ses_child", "permission": "bash",
              "patterns": ["ls /x"], "metadata": {}, "always": ["ls *"]}


def test_opencode_gates_go_back_as_replies(opencode):
    async def go():
        s = await opencode.start()
        assert s.id == "ses_1" and list(sdk_runner.SESSIONS) == ["ses_1"]
        for nums, text in (([1], ""), ([2], ""), ([3], "use rg"), ([3], "")):
            oc_event(s, "permission.asked", **PERMISSION)     # asked by a sub-agent
            await asyncio.sleep(0.01)
            p = s.state()["prompt"]
            assert "ls /x" in p["context"] and not autonomy.is_choice(p)
            reply(s, nums, text)
            await asyncio.sleep(0.1)
        oc_event(s, "question.asked", id="que_1", sessionID="ses_1", questions=[
            QUESTION, {**QUESTION, "question": "Sizes?", "multiple": True}])
        await asyncio.sleep(0.01)
        reply(s, [3], "Green")
        await asyncio.sleep(0.01)
        assert s.state()["prompt"]["multi"]
        reply(s, [1, 2], "")
        await asyncio.sleep(0.1)
        await sdk_runner.stop("ses_1")
        assert s.proc.returncode is not None and not sdk_runner.SESSIONS
    asyncio.run(go())
    assert [b for p, b in opencode.posts() if p.endswith("/reply")] == [
        {"reply": "once"}, {"reply": "always"}, {"reply": "reject", "message": "use rg"},
        {"reply": "reject"}, {"answers": [["Green"], ["Red", "Blue"]]}]


def test_opencode_say_stop_and_reset(opencode):
    async def go():
        s = await opencode.start()
        with pytest.raises(HTTPException, match="no turns"):
            await s.say("/compact")
        await s.say("/tmp is full")                  # not a command
        assert s.state()["working"]
        with pytest.raises(HTTPException, match="busy"):
            await sdk_runner.reset("ses_1")
        oc_event(s, "permission.asked", **PERMISSION)
        await asyncio.sleep(0.01)
        await s.interrupt()
        await asyncio.sleep(0.01)
        oc_event(s, "session.error", sessionID="ses_1", error={"name": "MessageAbortedError"})
        assert s.state()["prompt"] is None and s.state()["error"] is None
        oc_event(s, "session.status", sessionID="ses_child", status={"type": "busy"})
        assert not s.state()["working"]
        await s.say("/init now")
        await asyncio.sleep(0.1)
        oc_event(s, "session.status", sessionID="ses_1", status={"type": "idle"})
        assert (await sdk_runner.reset("ses_1"))["session_id"] == "ses_2"
        assert list(sdk_runner.SESSIONS) == ["ses_2"]
        s.proc.kill()                                # a dead server leaves the live list
        await s.task
        assert not sdk_runner.SESSIONS
    asyncio.run(go())
    assert opencode.posts()[1:-1] == [
        ["/session/ses_1/prompt_async", {
            "model": {"providerID": "prov", "modelID": "mod/el"},
            "parts": [{"type": "text", "text": "/tmp is full"}], "agent": "plan"}],
        ["/session/ses_1/abort", None], ["/permission/per_1/reply", {"reply": "reject"}],
        ["/session/ses_1/command", {"command": "init", "arguments": "now",
                                    "model": "prov/mod/el", "agent": "plan"}]]


def test_opencode_ends_when_the_runner_is_killed(opencode, tmp_path):
    code = (f"import asyncio, os\nfrom server import sdk_runner as r\n"
            f"async def go():\n"
            f"    s = r.OpencodeSession('', '/tmp', 'a/b', r.opencode_env("
            f"{{'OPENCODE_BIN': {str(tmp_path / 'opencode')!r}, 'LOG': '/dev/null'}}))\n"
            f"    await s.ready\n    print(s.proc.pid, flush=True)\n    os.kill(os.getpid(), 9)\n"
            f"asyncio.run(go())")
    pid = int(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout)
    for _ in range(50):
        if subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode:
            return
        time.sleep(0.1)
    pytest.fail("opencode outlived its runner")


def test_an_old_runner_is_reported_when_opencode_starts(monkeypatch):
    monkeypatch.setattr(sdkio, "_ensure_runner", lambda: True)
    monkeypatch.setattr(sdkio, "_post", lambda *a, **k: {"ok": False, "error": "Not Found"})
    assert "out of date" in sdkio.start_opencode("", os.getcwd(), "a/b")["error"]


# --- the dashboard's side ---------------------------------------------------

@pytest.fixture
def sdk_live(monkeypatch):
    """One gated SDK session, and tmux calls that fail the test."""
    prompt = sdk_runner.tool_prompt("Bash", {"command": "ls"}, [])
    st = {"cwd": "/tmp", "model": "haiku", "working": False, "prompt": prompt,
          "spinner": "", "error": "boom"}
    sent = []
    monkeypatch.setattr(sdkio, "state", lambda ttl=0.5: {"sdk1": st})
    monkeypatch.setattr(sdkio, "_post",
                        lambda path, body=None, timeout=10: sent.append((path, body)) or {"ok": True})
    monkeypatch.setattr(tmuxio, "_send_keys", lambda *a: pytest.fail("typed into tmux"))
    monkeypatch.setattr(tmuxio.subprocess, "run",
                        lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr=""))
    monkeypatch.setattr(tmuxio, "_WORK_CACHE", {"at": 0.0, "ids": set(), "errors": {}})
    monkeypatch.setattr(tmuxio, "_CACHE", {"at": 0.0, "ids": set()})
    return sent


def test_tmuxio_hands_sdk_sessions_to_the_runner(sdk_live):
    assert tmuxio.tmux_sessions() == {"sdk1"}
    assert tmuxio.pending_ids() == {"sdk1"} and tmuxio.error_lines() == {"sdk1": "boom"}
    tmuxio.say("sdk1", "hi")
    tmuxio.answer("sdk1", 1, gate_id="g1")
    tmuxio.answer_multi("sdk1", [1, 2], gate_id="g1")
    tmuxio.interrupt("sdk1")
    tmuxio.compact("sdk1", "keep names")
    tmuxio.reset("sdk1", None)
    tmuxio.usage("sdk1")
    tmuxio.kill("sdk1")
    assert sdk_live == [
        ("/sdk1/say", {"text": "hi"}),
        ("/sdk1/answer", {"nums": [1], "text": "", "gate": "g1"}),
        ("/sdk1/answer", {"nums": [1, 2], "text": "", "gate": "g1"}),
        ("/sdk1/interrupt", None),
        ("/sdk1/say", {"text": "/compact keep names"}),
        ("/sdk1/reset", None), ("/sdk1/usage", None), ("/sdk1/stop", None)]
    sdk_live.clear()
    assert tmuxio.opencode_pending("sdk1") and tmuxio.opencode_working("sdk1") is False
    tmuxio.opencode_say("sdk1", "hi")
    tmuxio.opencode_answer("sdk1", 3, "use rg", gate_id="g1")
    tmuxio.opencode_answer_multi("sdk1", [1, 2], gate_id="g1")
    tmuxio.opencode_compact("sdk1")
    tmuxio.opencode_reset("sdk1", "/tmp", "a/b")
    assert sdk_live == [
        ("/sdk1/say", {"text": "hi"}),
        ("/sdk1/answer", {"nums": [3], "text": "use rg", "gate": "g1"}),
        ("/sdk1/answer", {"nums": [1, 2], "text": "", "gate": "g1"}),
        ("/sdk1/say", {"text": "/compact"}), ("/sdk1/reset", None)]
    assert "relay needs tmux" in tmuxio.relay("other", "sdk1", "hi")["error"]


def test_no_runner_means_no_sdk_sessions():
    assert sdkio.state() == {}
    assert sdkio.say("x", "hi")["ok"] is False


def test_resume_is_refused_while_the_session_is_open_elsewhere(monkeypatch):
    monkeypatch.setattr(sdkio, "_open_elsewhere", lambda sid: True)
    monkeypatch.setattr(sdkio, "_ensure_runner", lambda: pytest.fail("runner started"))
    assert "close it first" in sdkio.start("x", os.getcwd(), "haiku", resume=True)["error"]


def test_the_base_script_is_not_offered_as_a_model(tmp_path, monkeypatch):
    for n in ("opus", "base"):
        (tmp_path / f"runclaude_{n}.sh").write_text("#!/bin/sh\n")
    monkeypatch.setattr(models, "SCRIPTS_DIR", str(tmp_path))
    assert [l["key"] for l in models.launchers()] == ["opus"]


def test_an_offline_session_starts_from_the_page(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from server import app, parser

    def script(name, body):
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    script("runclaude_opus.sh", f'pwd > "{tmp_path}/ran"; echo "$1"')
    script("runclaude_tmux.sh", 'echo "$1"; echo "not a terminal" >&2; exit 1')
    script("runclaude_bad.sh", 'echo "Error: close it first" >&2; exit 1')
    script("runclaude_default.sh", "claude")
    script("runopencode_a.sh", '"$D/runopencode_base.sh" "glm" "$SID"')
    script("runopencode_b.sh", 'GO_PROVIDER=llama.cpp "$D/runopencode_base.sh" "Qwen" "$SID"')
    monkeypatch.setattr(models, "SCRIPTS_DIR", str(tmp_path))
    assert [l["model"] for l in models.opencode_launchers()] == ["opencode-go/glm", "llama.cpp/Qwen"]

    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(parser, "get_summary",
                        lambda sid: {"cwd": str(work)} if sid == "s1" else None)
    live = []
    monkeypatch.setattr(tmuxio, "has_session", lambda sid: sid in live)

    def start(key, sid="s1"):
        r = TestClient(app.app).post(f"/api/sessions/{sid}/start", json={"launcher": key})
        return r.status_code, r.json().get("detail")
    assert start("opus") == (200, None)
    assert (tmp_path / "ran").read_text().strip() == os.path.realpath(work)
    assert start("tmux") == (200, None)            # printed the id, then could not attach
    assert start("bad") == (409, "close it first")
    for key in ("default", "a", "../runclaude_opus", str(tmp_path / "runclaude_opus.sh")):
        assert start(key)[0] == 400
    assert start("opus", "nope")[0] == 404
    live.append("s1")
    assert start("bad") == (200, None)             # already live: nothing is run
    work.rmdir()
    live.clear()
    assert start("opus")[0] == 409


def test_a_compacted_session_resumes_its_newest_fork(tmp_path, monkeypatch):
    """The original file ends at the compaction: resuming it loses what came after."""
    from server import parser, runner
    sent, res = [], {"ok": True}
    monkeypatch.setattr(parser, "live_id", lambda sid: "fork" if sid == "old" else sid)
    monkeypatch.setattr(sdkio, "has", lambda sid: False)
    monkeypatch.setattr(sdkio, "_open_elsewhere", lambda sid: False)
    monkeypatch.setattr(sdkio, "_ensure_runner", lambda: True)
    monkeypatch.setattr(sdkio, "_post", lambda p, b=None, **k: sent.append((p, b)) or dict(res))
    assert sdkio.start("old", str(tmp_path), "haiku", resume=True)["ok"]
    assert sdkio.start("plain", str(tmp_path), "haiku", resume=True)["ok"]
    assert [(p, b["session_id"], b["transcript"]) for p, b in sent] == [
        ("/resume-fork", "old", "fork"), ("/start", "plain", "plain")]

    # A runner from before this has no such path: nothing is resumed.
    res = {"ok": False, "error": "Not Found"}
    assert "out of date" in sdkio.start("old", str(tmp_path), "haiku", resume=True)["error"]
    # The fork is already open in a terminal.
    monkeypatch.setattr(sdkio, "_open_elsewhere", lambda sid: sid == "fork")
    assert "close it first" in sdkio.start("old", str(tmp_path), "haiku", resume=True)["error"]

    # The runner resumes the fork and keeps the session's own id.
    async def go():
        await sdk_runner.start(sdk_runner.Start(session_id="old", cwd="/tmp", model="haiku",
                                                resume=True, transcript="fork"))
        s = sdk_runner.SESSIONS["old"]
        s._stop.set()
        await s.task
        return s.client.options
    monkeypatch.setattr(sdk_runner, "_shell_env", lambda: dict(os.environ))
    opts = asyncio.run(go())
    assert opts.resume == "fork" and opts.session_id is None

    # A reply from the page to an offline session does the same.
    cmds = []

    async def spawn(*cmd, **kw):
        cmds.append(cmd)
        raise FileNotFoundError
    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", spawn)

    async def turn():
        return [e async for e in runner.run_turn("old", "hi", None)]
    asyncio.run(turn())
    assert cmds[0][cmds[0].index("--resume") + 1] == "fork"
