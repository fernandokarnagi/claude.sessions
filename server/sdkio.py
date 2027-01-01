"""
sdkio.py — the dashboard's side of the SDK sessions, Claude and opencode.

tmuxio asks here first: a session listed in state() is driven through
sdk_runner, everything else stays on tmux. Every call returns tmuxio's
{ok, error} shape. With no runner up, state() is empty and nothing changes.

Also the launchers' entry point (ccoe/runclaude_base.sh, runopencode_base.sh):
    python -m server.sdkio <model> [session-id] --cwd DIR
    python -m server.sdkio --opencode <provider/model> [ses_id] --cwd DIR
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
import uuid
from typing import Optional

import httpx

DIR = os.path.expanduser("~/.claude_dashboard_sdk")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_cache: dict = {"at": 0.0, "state": {}}

_NATIVE = re.compile(r"(default|opus|sonnet|haiku|fable|claude-.+)(\[1m\])?")
_GATEWAY = ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN")
# What a runclaude_*.sh wrapper may set for its session. Everything else comes
# from ~/.zshrc, so the terminal's leftovers stay out.
_WRAPPER_ENV = _GATEWAY + (
    "API_TIMEOUT_MS", "BASH_DEFAULT_TIMEOUT_MS", "BASH_MAX_TIMEOUT_MS",
    "BASH_MAX_OUTPUT_LENGTH", "CLAUDE_ASYNC_AGENT_STALL_TIMEOUT_MS",
    "CLAUDE_CODE_RETRY_WATCHDOG", "CLAUDE_CODE_MAX_RETRIES",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS", "CLAUDE_CODE_ATTRIBUTION_HEADER",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY")
_OPENCODE_ENV = ("OPENCODE_CONFIG", "OPENCODE_BIN")
_OLD_RUNNER = ("the SDK runner is out of date. When its sessions are idle, run "
               "`pkill -f server.sdk_runner` and try again")


def session_env(model: str, env) -> dict[str, str]:
    """The wrapper's settings for one session. A Claude model never gets a
    gateway. Any other model must bring one with its own token: without it,
    Claude Code would send the plan login to that server."""
    out = {k: env[k] for k in _WRAPPER_ENV if k in env}
    if _NATIVE.fullmatch(model):
        return {k: v for k, v in out.items() if k not in _GATEWAY}
    if not all(out.get(k) for k in _GATEWAY):
        raise ValueError(f"'{model}' is not a Claude model, so its launcher must set "
                         + " and ".join(_GATEWAY))
    return out


def sock() -> str:
    return os.path.join(DIR, "runner.sock")


def _call(method: str, path: str, body: Optional[dict] = None, timeout: float = 10) -> dict:
    # trust_env off: a proxy setting must not reroute a local socket.
    with httpx.Client(transport=httpx.HTTPTransport(uds=sock()), trust_env=False,
                      base_url="http://runner", timeout=timeout) as c:
        r = c.request(method, path, json=body)
    if r.is_success:
        return r.json()
    try:
        err = str(r.json().get("detail"))
    except ValueError:
        err = f"SDK runner error {r.status_code}"
    return {"ok": False, "error": err}


def _post(path: str, body: Optional[dict] = None, timeout: float = 10) -> dict:
    try:
        return _call("POST", path, body, timeout)
    except httpx.HTTPError as e:
        return {"ok": False, "error": f"SDK runner not reachable: {e}"}
    finally:
        _cache["at"] = 0.0


def state(ttl: float = 0.5) -> dict[str, dict]:
    """{live SDK session id: {cwd, model, working, prompt, spinner, error}}."""
    now = time.monotonic()
    if now - _cache["at"] < ttl:
        return _cache["state"]
    live: dict = {}
    if os.path.exists(sock()):
        try:
            live = _call("GET", "/state", timeout=2)
        except httpx.ConnectError:
            pass                       # a stale socket: the runner is gone
        except httpx.HTTPError:
            live = _cache["state"]     # slow, not gone: don't drop its sessions
    _cache.update(at=now, state=live)
    return live


def has(session_id: str) -> bool:
    return session_id in state()


def say(sid: str, text: str) -> dict:
    return _post(f"/{sid}/say", {"text": text})


# Ends a prompt preview that was cut. autonomy looks for it: a rule must not
# approve text it has not seen.
CUT = "more characters not shown"


def answer(sid: str, nums: list[int], text: str = "", gate: str = "") -> dict:
    """`gate` is the id of the prompt that was read, so no other one gets the answer."""
    return _post(f"/{sid}/answer", {"nums": nums, "text": text, "gate": gate})


def interrupt(sid: str) -> dict:
    return _post(f"/{sid}/interrupt")


def kill(sid: str) -> dict:
    return _post(f"/{sid}/stop", timeout=30)


def reset(sid: str) -> dict:
    return _post(f"/{sid}/reset", timeout=30)


def usage(sid: str) -> dict:
    return _post(f"/{sid}/usage", timeout=20)


def _runner_up() -> bool:
    try:
        _call("GET", "/state", timeout=2)
        return True
    except httpx.HTTPError:
        return False


def _ensure_runner() -> bool:
    if _runner_up():
        return True
    os.makedirs(DIR, mode=0o700, exist_ok=True)
    with open(os.path.join(DIR, "runner.log"), "a") as log:
        subprocess.Popen([sys.executable, "-m", "server.sdk_runner"], cwd=_ROOT,
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True)
    for _ in range(40):
        time.sleep(0.25)
        if _runner_up():
            return True
    return False


def _open_elsewhere(sid: str) -> bool:
    """Two processes writing one transcript corrupt it, so look for a tmux
    session or a plain `claude` or `opencode` already on this id."""
    from . import tmuxio
    if tmuxio.capture_pane(sid) is not None:
        return True
    return subprocess.run(["pgrep", "-f", 
                           f"(claude|opencode).* (--resume|--session-id|--session|-s)[ =]{sid}"],
                          capture_output=True).returncode == 0


_OPEN = "this session is open in tmux or a terminal — close it first"


def _blocked(sid: str, cwd: str, resume: bool) -> Optional[dict]:
    """Why this session can't start, or None with the runner up."""
    if resume and _open_elsewhere(sid):
        return {"ok": False, "error": _OPEN}
    if not cwd or not os.path.isdir(cwd):
        return {"ok": False, "error": f"project dir not found: {cwd}"}
    if not _ensure_runner():
        return {"ok": False, "error": f"the SDK runner did not start, see {DIR}/runner.log"}
    return None


def start_opencode(sid: str, cwd: str, model: str, env: Optional[dict] = None) -> dict:
    """Resume `sid`, or with an empty one start a new session. Returns its id."""
    if sid and has(sid):
        return {"ok": True, "already": True, "session_id": sid}
    if err := _blocked(sid, cwd, bool(sid)):
        return err
    env = {k: v for k, v in (env or {}).items() if k in _OPENCODE_ENV and v}
    res = _post("/opencode", {"session_id": sid, "cwd": cwd, "model": model, "env": env},
                timeout=120)
    if res.get("error") == "Not Found":
        res["error"] = _OLD_RUNNER
    return res


def start(sid: str, cwd: str, model: str, resume: bool = False,
          env: Optional[dict] = None) -> dict:
    from . import parser
    if has(sid):
        return {"ok": True, "already": True}
    if err := _blocked(sid, cwd, resume):
        return err
    target = parser.live_id(sid) if resume else sid
    if target != sid and _open_elsewhere(target):
        return {"ok": False, "error": _OPEN}
    res = _post("/start" if target == sid else "/resume-fork",
                {"session_id": sid, "cwd": cwd, "model": model, "resume": resume,
                 "transcript": target, "env": env or {}}, timeout=90)
    if res.get("error") == "Not Found":
        return {"ok": False, "error": _OLD_RUNNER}
    if res.get("ok") and res.get("gateway") != (env or {}).get("ANTHROPIC_BASE_URL"):
        kill(sid)                      # a runner from before `env` ignores it
        return {"ok": False, "error": _OLD_RUNNER}
    return res


def _first_message() -> str:
    try:
        print("First message: ", end="", file=sys.stderr, flush=True)
        text = input().strip()
    except EOFError:
        text = ""
    return text or sys.exit("Error: a new session needs a first message")


def _launch_claude(a) -> dict:
    from . import parser
    try:
        env = session_env(a.model, os.environ)
    except ValueError as e:
        return {"error": e}
    if a.session_id:
        try:
            sid = str(uuid.UUID(a.session_id))
        except ValueError:
            return {"error": f"'{a.session_id}' is not a session id"}
        # Resume only finds a session from the folder it was started in.
        cwd = parser.session_cwd(sid)
        if not cwd:
            return {"error": f"no Claude session {sid}"}
        return {**start(sid, cwd, a.model, resume=True, env=env), "session_id": sid}
    sid, text = str(uuid.uuid4()), _first_message()
    res = start(sid, a.cwd, a.model, env=env)
    if res.get("ok"):
        res = say(sid, text)
        for _ in range(40):            # the page needs the transcript to exist
            if parser.session_path(sid):
                break
            time.sleep(0.25)
    return {**res, "session_id": sid}


def _launch_opencode(a) -> dict:
    from . import opencodeparser
    sid, cwd = a.session_id, a.cwd
    if sid:
        spec = opencodeparser.launch_spec(sid)
        if not spec:
            return {"error": f"no opencode session {sid}"}
        return start_opencode(sid, spec["cwd"], a.model, os.environ)
    text = _first_message()
    res = start_opencode("", cwd, a.model, os.environ)
    if res.get("ok"):
        res = {**say(res["session_id"], text), "session_id": res["session_id"]}
    return res


def main() -> None:
    ap = argparse.ArgumentParser(prog="run<engine>_base.sh")
    ap.add_argument("model")
    ap.add_argument("session_id", nargs="?", default="")
    ap.add_argument("--cwd", required=True)
    ap.add_argument("--opencode", action="store_true")
    a = ap.parse_args()
    res = (_launch_opencode if a.opencode else _launch_claude)(a)
    if not res.get("ok"):
        sys.exit(f"Error: {res.get('error')}")
    sid = res["session_id"]
    url = f"http://127.0.0.1:{os.environ.get('PORT', '8765')}/session.html?id={sid}"
    print(f"✓ SDK session is live. Open it in Agent OS: {url}", file=sys.stderr)
    print(sid)


if __name__ == "__main__":
    main()
