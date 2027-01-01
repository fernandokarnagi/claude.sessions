"""
sdk_runner.py — owns the SDK sessions: Claude Agent SDK and opencode.

An SDK session is a child process, so whatever starts it takes it down on exit.
That can't be the dashboard, which restarts all day, so this is a process of its
own: `python -m server.sdk_runner`, started on demand by sdkio.start().

It listens on a Unix socket inside a 0700 directory, never on a port: it can
approve tool calls, and any web page can reach a localhost port.

Sessions bill to the Claude plan login. `_clean_env` drops API keys, and a
session whose login is anything else is closed before a prompt is sent. A model that
is not Claude's runs on the server its launcher names, with that server's own
token, and never uses the Claude login.

An opencode session is one `opencode serve` process and its HTTP API. That API only
listens on a localhost port, so each process gets a random password.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from typing import Optional

import httpx
import uvicorn
from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient,
                              ConversationResetMessage, PermissionResultAllow,
                              PermissionResultDeny, RateLimitEvent, ResultMessage,
                              ToolUseBlock)
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from . import sdkio

_KEEP = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN")
_PREVIEW_MAX = 4000
_NO = "No, and tell Claude what to do differently"
_NO_OPENCODE = "No, and say what to do differently"


def _clean_env() -> None:
    """Drop API keys and gateways, and whatever a Claude or tmux session that
    ran the launcher left behind: these sessions belong to neither."""
    for k in list(os.environ):
        if k.startswith(("ANTHROPIC_", "CLAUDE", "TMUX")) and k not in _KEEP:
            del os.environ[k]


def _shell_env() -> dict[str, str]:
    """What a new terminal window would have: a login zsh from a bare environment.
    The runner outlives edits to .zshrc, so its own copy goes stale."""
    seed = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "TMPDIR", "SSH_AUTH_SOCK",
                                       *_KEEP) if k in os.environ}
    mark = "@@agent-os-env@@"          # .zshrc may print things of its own first
    try:
        out = subprocess.run(
            ["/bin/zsh", "-lic", f"printf '{mark}'; /usr/bin/env -0"],
            env={**seed, "SHELL": "/bin/zsh", "TERM": "xterm-256color"},
            cwd=seed.get("HOME"), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True, timeout=15).stdout
    except (OSError, subprocess.TimeoutExpired):
        out = b""                      # the exception text could carry the environment
    env = dict(x.split("=", 1) for x in os.fsdecode(out).partition(mark)[2].split("\0")
               if "=" in x)
    if "PATH" not in env:
        raise RuntimeError("could not load your settings from ~/.zshrc")
    return env


def on_plan(account: Optional[dict]) -> bool:
    """True only when the CLI itself reports a claude.ai plan and no API key."""
    a = account or {}
    return bool(a.get("subscriptionType")) and a.get("apiKeySource") in (None, "none")


def _options(labels: list[str]) -> list[dict]:
    return [{"num": i, "label": lab, "selected": i == 1}
            for i, lab in enumerate(labels, 1)]


def tool_prompt(tool: str, inp: dict, rules: list[str], no: str = _NO) -> dict:
    """A permission request in the shape tmuxio.parse_prompt returns, so the UI
    and the yolo policy treat it like any other gate."""
    if tool == "Bash":
        body = f"Bash command\n\n{inp.get('command', '')}\n{inp.get('description', '')}"
    elif tool == "ExitPlanMode":
        body = f"Plan\n\n{inp.get('plan', '')}"
    else:
        body = f"{tool}\n\n" + "\n".join(
            f"{k}: {v if isinstance(v, str) else json.dumps(v)}" for k, v in inp.items())
    if len(body) > _PREVIEW_MAX:
        body = body[:_PREVIEW_MAX] + f"\n… {len(body) - _PREVIEW_MAX} {sdkio.CUT}"
    labels = ["Yes"]
    if rules:
        labels.append("Yes, and don't ask again for: " + ", ".join(rules))
    return {"question": "Do you want to proceed?", "context": body.strip(),
            "options": _options(labels + [no])}


def question_prompt(q: dict) -> dict:
    """One AskUserQuestion question. `custom` marks the free-text row, which is
    also what tells the yolo policy to leave it for a human."""
    if q.get("multiSelect"):
        return {"question": q["question"], "context": q.get("header", ""), "multi": True,
                "options": [{"num": i, "label": o["label"], "desc": o.get("description", ""),
                             "checked": False, "selected": False}
                            for i, o in enumerate(q["options"], 1)]}
    labels = [o["label"] + (f" — {o['description']}" if o.get("description") else "")
              for o in q["options"]]
    return {"question": q["question"], "context": q.get("header", ""),
            "options": _options(labels + ["Type your own answer"]),
            "custom": len(labels) + 1}


class _Live:
    """What both engines share: the task that owns the session, and its prompts.
    An engine adds _connect, _read, _close, say and interrupt."""

    def __init__(self, sid: str, cwd: str, model: str):
        self.id, self.cwd, self.model = sid, cwd, model
        self.busy, self.spinner, self.error = False, "", None
        self.gates: list[dict] = []
        self._stop = asyncio.Event()
        self.ready: asyncio.Future = asyncio.get_running_loop().create_future()
        self.task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        """Connect, read until stopped, disconnect — all in one task, which the
        Claude SDK's cancel scopes require."""
        try:
            await self._connect()
            SESSIONS[self.id] = self
            self.ready.set_result(True)
            reader = asyncio.create_task(self._read())
            stop = asyncio.create_task(self._stop.wait())
            await asyncio.wait({reader, stop}, return_when=asyncio.FIRST_COMPLETED)
            for t in (reader, stop):
                t.cancel()
            for r in await asyncio.gather(reader, stop, return_exceptions=True):
                if isinstance(r, Exception):
                    print(f"[sdk] {self.id[:8]} ended: {r}", flush=True)
        except Exception as e:  # noqa: BLE001 — reported to whoever called /start
            print(f"[sdk] {self.id[:8]} failed: {e}", flush=True)
            if not self.ready.done():
                self.ready.set_exception(RuntimeError(getattr(e, "detail", None) or str(e)))
        finally:
            if SESSIONS.get(self.id) is self:
                del SESSIONS[self.id]
            with contextlib.suppress(Exception):
                await self._close()
            print(f"[sdk] {self.id[:8]} closed", flush=True)

    async def _ask(self, prompt: dict, rid: str = "") -> dict:
        gate = {"prompt": {**prompt, "id": secrets.token_hex(8)}, "rid": rid,
                "fut": asyncio.get_running_loop().create_future()}
        self.gates.append(gate)
        try:
            return await gate["fut"]
        finally:                       # answered, or cancelled by an interrupt
            self.gates.remove(gate)

    async def _pick(self, q: dict, rid: str = "") -> list[str]:
        a = await self._ask(question_prompt(q), rid)
        return [a["text"]] if a["text"] else [
            q["options"][n - 1]["label"] for n in a["nums"] if n <= len(q["options"])]

    def answer(self, nums: list[int], text: str, gate_id: str) -> None:
        gate = next((g for g in self.gates
                     if not g["fut"].done() and g["prompt"]["id"] == gate_id), None)
        if gate is None:
            raise HTTPException(409, "that prompt is no longer waiting")
        p = gate["prompt"]
        if any(n not in [o["num"] for o in p["options"]] for n in nums) or (
                len(nums) != 1 and not p.get("multi")):
            raise HTTPException(409, "not an option of this prompt")
        if nums == [p.get("custom")] and not text.strip():
            raise HTTPException(409, "type an answer first")
        gate["fut"].set_result({"nums": nums, "text": text.strip()})

    def state(self) -> dict:
        waiting = [g["prompt"] for g in self.gates if not g["fut"].done()]
        return {"cwd": self.cwd, "model": self.model, "working": self.busy and not waiting,
                "prompt": waiting[0] if waiting else None, "spinner": self.spinner,
                "error": self.error}


class Session(_Live):
    """A Claude Agent SDK session."""

    def __init__(self, sid: str, cwd: str, model: str, resume: str, env: dict):
        self.moved: Optional[asyncio.Future] = None     # /clear waiting for the new id
        self.result: Optional[asyncio.Future] = None    # /usage waiting for its text
        self._reset_seen = False
        self.gateway = env.get("ANTHROPIC_BASE_URL")
        self.client = ClaudeSDKClient(ClaudeAgentOptions(
            cwd=cwd, model=model, cli_path=shutil.which("claude"),
            env=env,
            # Left out, the SDK sends an empty system prompt instead of Claude Code's.
            system_prompt={"type": "preset", "preset": "claude_code"},
            setting_sources=["user", "project", "local"],
            can_use_tool=self._can_use_tool, max_buffer_size=32 * 1024 * 1024,
            **({"resume": resume} if resume else {"session_id": sid})))
        super().__init__(sid, cwd, model)

    async def _connect(self) -> None:
        await self.client.connect()
        info = await self.client.get_server_info() or {}
        if not self.gateway and not on_plan(info.get("account")):
            raise RuntimeError("not signed in with a Claude plan — run `claude auth "
                               "login`. SDK sessions never use an API key.")

    async def _close(self) -> None:
        for f in (self.moved, self.result):
            if f and not f.done():
                f.cancel()
        await self.client.disconnect()

    async def _read(self) -> None:
        async for m in self.client.receive_messages():
            self._note(m)

    def _note(self, m) -> None:
        if isinstance(m, ConversationResetMessage):
            self._reset_seen = True
            return
        sid = getattr(m, "session_id", None) or (getattr(m, "data", None) or {}).get("session_id")
        # Only /clear moves the id here. Compaction keeps it, as in tmux.
        if self._reset_seen and sid and sid != self.id:
            self._reset_seen = False
            SESSIONS.pop(self.id, None)
            self.id = sid
            SESSIONS[sid] = self
            if self.moved and not self.moved.done():
                self.moved.set_result(sid)
        if isinstance(m, AssistantMessage) and not m.parent_tool_use_id:
            self.busy, self.error = True, m.error
            tools = [b.name for b in m.content if isinstance(b, ToolUseBlock)]
            self.spinner = f"Running {', '.join(tools)}…" if tools else "Thinking…"
        elif isinstance(m, ResultMessage):
            self.busy, self.spinner = False, ""
            # An interrupt is also is_error, with no result text: not a fault.
            self.error = (m.result or None) if m.is_error else None
            if self.result and not self.result.done():
                self.result.set_result(m.result or "")
        elif isinstance(m, RateLimitEvent) and m.rate_limit_info.status == "rejected":
            at = m.rate_limit_info.resets_at
            self.error = "Claude plan limit reached" + (
                time.strftime(", resets %H:%M", time.localtime(at)) if at else "")

    async def _can_use_tool(self, tool: str, inp: dict, ctx):
        if tool == "AskUserQuestion":
            answers = {}
            for q in inp.get("questions", []):
                answers[q["question"]] = ", ".join(await self._pick(q))
            return PermissionResultAllow(updated_input={**inp, "answers": answers})
        rules = [f"{r.tool_name}({r.rule_content})" if r.rule_content else r.tool_name
                 for s in ctx.suggestions for r in (s.rules or [])]
        prompt = tool_prompt(tool, inp, rules)
        a = await self._ask(prompt)
        label = prompt["options"][a["nums"][0] - 1]["label"]
        if label == _NO:
            # A bare No ends the turn, as Esc does in the terminal.
            return PermissionResultDeny(
                message=a["text"] or "The user declined this action.",
                interrupt=not a["text"])
        return PermissionResultAllow(
            updated_permissions=ctx.suggestions if label != "Yes" else None)

    async def say(self, text: str) -> None:
        self.busy, self.spinner, self.error = True, "Thinking…", None
        await self.client.query(text)

    async def interrupt(self) -> None:
        await self.client.interrupt()


def opencode_env(extra: dict) -> dict[str, str]:
    """The fresh shell, the wrapper's settings, and nothing of Claude's."""
    env = {k: v for k, v in os.environ.items() if k not in _KEEP}
    return {**env, **extra, "OPENCODE_SERVER_USERNAME": "opencode",
            "OPENCODE_SERVER_PASSWORD": secrets.token_urlsafe(24)}


# exec makes opencode the process the runner holds. The subshell waits on the
# runner's end of the pipe, so opencode ends with the runner even after kill -9.
_SERVE = ('exec 3<&0; (read _ <&3; kill $$) >/dev/null 2>&1 & '
          'exec "$0" serve --port 0 --hostname 127.0.0.1 </dev/null 3<&-')


class OpencodeSession(_Live):
    """One `opencode serve` process, driven over its HTTP API."""

    def __init__(self, sid: str, cwd: str, model: str, env: dict):
        self.env, self.proc, self.http = env, None, None
        self._tasks: set[asyncio.Task] = set()
        self._retrying = False
        provider, _, name = model.partition("/")
        self._model = {"providerID": provider, "modelID": name}
        super().__init__(sid, cwd, model)

    async def _connect(self) -> None:
        binary = self.env.get("OPENCODE_BIN") or os.path.expanduser("~/.opencode/bin/opencode")
        self.proc = await asyncio.create_subprocess_exec(
            "/bin/sh", "-c", _SERVE, binary, cwd=self.cwd, env=self.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True)
        try:
            url = await asyncio.wait_for(self._url(), 60)
        except asyncio.TimeoutError:
            raise RuntimeError("opencode did not start within 60 seconds")
        self._spawn(self._drain())
        # trust_env off: a proxy setting must not reroute a local call.
        self.http = httpx.AsyncClient(base_url=url, trust_env=False, timeout=30, auth=(
            self.env["OPENCODE_SERVER_USERNAME"], self.env["OPENCODE_SERVER_PASSWORD"]))
        if self.id:
            await self._api("GET", f"/session/{self.id}")
        else:
            self.id = (await self._api("POST", "/session", {}))["id"]
        stream = await self.http.send(
            self.http.build_request("GET", "/event", timeout=None), stream=True)
        stream.raise_for_status()
        self._lines = stream.aiter_lines()
        await self._lines.__anext__()  # its hello: from here on no event is missed

    async def _url(self) -> str:
        async for line in self.proc.stdout:
            if m := re.search(rb"listening on (http://\S+)", line):
                return m[1].decode()
        raise RuntimeError(f"opencode stopped at once. Run `opencode serve` in {self.cwd} "
                           "to see why")

    async def _drain(self) -> None:
        async for _ in self.proc.stdout:
            pass                       # a full pipe would block opencode

    async def _close(self) -> None:
        if self.http:
            if self.busy:              # so a running command ends with the session
                with contextlib.suppress(HTTPException):
                    await self.interrupt()
            await self.http.aclose()
        for t in list(self._tasks):
            t.cancel()
        if self.proc:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.proc.pid, sig)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.proc.wait(), 5)
                    break

    async def _api(self, method: str, path: str, body: Optional[dict] = None, **kw):
        try:
            r = await self.http.request(method, path, json=body, **kw)
        except httpx.HTTPError as e:
            raise HTTPException(409, f"opencode did not answer: {type(e).__name__}")
        if r.is_error:
            raise HTTPException(409, f"opencode refused {path.split('/')[-1]}: "
                                     f"{r.status_code} {r.text[:200]}")
        return r.json() if r.content else None

    def _spawn(self, coro) -> None:
        async def run():
            try:
                await coro
            except HTTPException as e:
                self.error = e.detail
        t = asyncio.create_task(run())
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _read(self) -> None:
        async for line in self._lines:
            if line.startswith("data:"):
                self._note(json.loads(line[5:]))

    def _note(self, e: dict) -> None:
        kind, p = e.get("type", ""), e.get("properties") or {}
        # Prompts count whoever asks: a sub-agent has a session id of its own.
        if kind == "permission.asked":
            self._spawn(self._permission(p))
        elif kind == "question.asked":
            self._spawn(self._question(p))
        elif kind in ("permission.replied", "question.replied", "question.rejected"):
            self._drop({p.get("requestID")})
        elif p.get("sessionID", self.id) != self.id:
            return
        elif kind == "session.status":
            st = p["status"]
            self.busy = st["type"] != "idle"
            if st["type"] == "retry":
                self.error = f"{st['message']} (retry {st['attempt']})"
            elif self._retrying:
                self.error = None
            self._retrying = st["type"] == "retry"
            if not self.busy:
                self.spinner = ""
        elif kind == "session.error":
            err = p.get("error") or {}
            self.busy = self._retrying = False
            if err.get("name") != "MessageAbortedError":      # that one is Stop
                self.error = (err.get("data") or {}).get("message") or err.get("name")
        elif kind == "message.part.updated":
            part = p["part"]
            running = part.get("type") == "tool" and part["state"]["status"] == "running"
            self.spinner = f"Running {part['tool']}…" if running else "Thinking…"

    def _drop(self, rids: set) -> None:
        for g in self.gates:
            if g["rid"] in rids:
                g["fut"].cancel()

    async def _permission(self, p: dict) -> None:
        tool, meta = p["permission"], p.get("metadata") or {}
        what = "\n".join(p["patterns"])
        prompt = (tool_prompt("Bash", {"command": what, **meta}, p["always"], _NO_OPENCODE)
                  if tool == "bash" else
                  tool_prompt(tool, {"for": what, **meta}, p["always"], _NO_OPENCODE))
        a = await self._ask(prompt, p["id"])
        label = prompt["options"][a["nums"][0] - 1]["label"]
        reply = {"reply": "once" if label == "Yes" else "always"}
        if label == _NO_OPENCODE:      # with no text the turn ends, as in the terminal
            reply = {"reply": "reject", **({"message": a["text"]} if a["text"] else {})}
        await self._api("POST", f"/permission/{p['id']}/reply", reply)

    async def _question(self, p: dict) -> None:
        answers = [await self._pick({**q, "multiSelect": q.get("multiple")}, p["id"])
                   for q in p["questions"]]
        await self._api("POST", f"/question/{p['id']}/reply", {"answers": answers})

    async def _turn(self, path: str, body: dict) -> None:
        try:
            await self._api("POST", f"/session/{self.id}/{path}", body, timeout=None)
        except HTTPException:
            self.busy = False
            raise

    async def say(self, text: str) -> None:
        cmd, _, args = text.strip().partition(" ")
        if cmd == "/compact":
            if not await self._api("GET", f"/session/{self.id}/message", params={"limit": 1}):
                raise HTTPException(409, "nothing to compact — the session has no turns yet")
            self.busy, self.spinner, self.error = True, "Compacting…", None
            self._spawn(self._turn("summarize", self._model))
            return
        # Without an agent opencode goes back to its default, so a session that
        # was in plan mode would start editing.
        agent = (await self._api("GET", f"/session/{self.id}")).get("agent")
        extra = {"agent": agent} if agent else {}
        is_cmd = cmd.startswith("/") and cmd[1:] in {
            c["name"] for c in await self._api("GET", "/command")}
        self.busy, self.spinner, self.error = True, "Thinking…", None
        if is_cmd:                     # answers only when the whole turn is over
            self._spawn(self._turn("command", {
                "command": cmd[1:], "arguments": args.strip(), "model": self.model, **extra}))
        else:
            await self._turn("prompt_async", {
                "model": self._model, "parts": [{"type": "text", "text": text}], **extra})

    async def interrupt(self) -> None:
        await self._api("POST", f"/session/{self.id}/abort")
        for rid in {g["rid"] for g in self.gates}:     # an abort leaves these open
            with contextlib.suppress(HTTPException):
                if rid.startswith("que"):
                    await self._api("POST", f"/question/{rid}/reject")
                else:
                    await self._api("POST", f"/permission/{rid}/reply", {"reply": "reject"})
            self._drop({rid})

    async def reset(self) -> str:
        if self.busy or self.gates:
            raise HTTPException(409, "the session is busy")
        new = (await self._api("POST", "/session", {}))["id"]
        SESSIONS.pop(self.id, None)
        self.id, self.error = new, None
        SESSIONS[new] = self
        return new


SESSIONS: dict[str, _Live] = {}
_starting: set[str] = set()


@contextlib.asynccontextmanager
async def _lifespan(_app):
    yield
    live = list(SESSIONS.values())
    for s in live:
        s._stop.set()
    await asyncio.gather(*(s.task for s in live), return_exceptions=True)


api = FastAPI(lifespan=_lifespan)


def _get(sid: str) -> _Live:
    if sid not in SESSIONS:
        raise HTTPException(404, "no live SDK session")
    return SESSIONS[sid]


class Start(BaseModel):
    session_id: str
    cwd: str
    model: str
    resume: bool = False
    transcript: str = ""               # resume this one instead: a compaction fork
    env: dict[str, str] = {}


class StartOpencode(BaseModel):
    session_id: str = ""               # empty: opencode makes a new one
    cwd: str
    model: str                         # provider/model
    env: dict[str, str] = {}


class Text(BaseModel):
    text: str = ""


class Answer(BaseModel):
    nums: list[int]
    text: str = ""
    gate: str = ""


@api.get("/state")
async def state():
    return {sid: s.state() for sid, s in SESSIONS.items()}


async def _fresh_env() -> None:
    env = await asyncio.to_thread(_shell_env)
    os.environ.clear()                 # so a line removed from .zshrc goes too
    os.environ.update(env)
    _clean_env()


@contextlib.contextmanager
def _claim(sid: str):
    """One start at a time per session."""
    if sid and sid in _starting:
        raise HTTPException(409, "already starting")
    _starting.add(sid)
    try:
        yield
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    finally:
        _starting.discard(sid)


@api.post("/resume-fork")             # its own path, so an older runner refuses it
@api.post("/start")
async def start(b: Start):
    if b.session_id in SESSIONS:
        return {"ok": True, "already": True}
    try:
        extra = sdkio.session_env(b.model, b.env)
    except ValueError as e:
        raise HTTPException(409, str(e))
    with _claim(b.session_id):
        await _fresh_env()
        await Session(b.session_id, b.cwd, b.model,
                      b.resume and (b.transcript or b.session_id), extra).ready
    return {"ok": True, "gateway": extra.get("ANTHROPIC_BASE_URL")}


@api.post("/opencode")
async def start_opencode(b: StartOpencode):
    if b.session_id in SESSIONS:
        return {"ok": True, "already": True, "session_id": b.session_id}
    with _claim(b.session_id):
        await _fresh_env()
        s = OpencodeSession(b.session_id, b.cwd, b.model, opencode_env(b.env))
        await s.ready
    return {"ok": True, "session_id": s.id}


@api.post("/{sid}/say")
async def say(sid: str, b: Text):
    await _get(sid).say(b.text)
    return {"ok": True}


@api.post("/{sid}/answer")
async def answer(sid: str, b: Answer):
    _get(sid).answer(b.nums, b.text, b.gate)
    return {"ok": True}


@api.post("/{sid}/interrupt")
async def interrupt(sid: str):
    await _get(sid).interrupt()
    return {"ok": True}


@api.post("/{sid}/stop")
async def stop(sid: str):
    s = _get(sid)
    s._stop.set()
    await s.task
    return {"ok": True}


async def _command(sid: str, cmd: str, slot: str, timeout: float):
    """Send a slash command and wait for the one thing it produces."""
    s = _get(sid)
    if not isinstance(s, Session):
        raise HTTPException(409, f"{cmd} is for Claude sessions")
    if s.busy or s.gates:
        raise HTTPException(409, "the session is busy")
    fut = asyncio.get_running_loop().create_future()
    setattr(s, slot, fut)
    await s.say(cmd)
    try:
        return await asyncio.wait_for(fut, timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        raise HTTPException(409, f"{cmd} got no reply")
    finally:
        setattr(s, slot, None)


@api.post("/{sid}/reset")
async def reset(sid: str):
    s = _get(sid)
    new = await (s.reset() if isinstance(s, OpencodeSession)
                 else _command(sid, "/clear", "moved", 25))
    return {"ok": True, "old_id": sid, "session_id": new}


@api.post("/{sid}/usage")
async def usage(sid: str):
    return {"ok": True, "text": await _command(sid, "/usage", "result", 15)}


def main() -> None:
    os.makedirs(sdkio.DIR, mode=0o700, exist_ok=True)
    os.chmod(sdkio.DIR, 0o700)         # uvicorn makes the socket itself 0666
    lock = open(os.path.join(sdkio.DIR, "runner.lock"), "w")
    try:                               # a second runner would steal the socket
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("[sdk] a runner is already up")
    _clean_env()
    uvicorn.run(api, uds=sdkio.sock(), log_level="warning")


if __name__ == "__main__":
    main()
