"""
models.py — registry of known model launch names, learned from the local
runclaude_*.sh scripts (Ollama local + cloud models behind ANTHROPIC_BASE_URL).

Claude Code's transcript only records the *resolved* model id (a cloud launch
`glm-5.2:cloud` shows up in messages as `glm-5.2`; `gemma4:31b-cloud` as
`gemma4:31b`). To display the real launch name — and to tell a cloud model
(`:cloud` / `-cloud` suffix) apart from a local one (e.g. `gemma4:12b`) — we
read the launch scripts and map each resolved id back to its full name.

Override the scripts dir with CCOE_SCRIPTS_DIR; if it's absent, the registry is
simply empty and the parser falls back to the resolved id as-is.
"""

from __future__ import annotations

import glob
import os
import re
import subprocess
import time

SCRIPTS_DIR = os.environ.get(
    "CCOE_SCRIPTS_DIR", os.path.expanduser("~/App/ccoe"))

# `runclaude_base.sh "glm-5.2:cloud" "$SESSION_ID"` and `--model gemma4:12b`.
_ARG_RE = re.compile(r'runclaude_base\.sh"?\s+"([^"$][^"]*)"')
# `GO_PROVIDER=llama.cpp "$SCRIPT_DIR/runopencode_base.sh" "Qwen3.5-9B" "$SID"`
_OPENCODE_RE = re.compile(
    r'^(?:GO_PROVIDER="?([^"\s]+)"?\s+)?\S*runopencode_base\.sh"?\s+"([^"$]+)"', re.M)
_MODEL_RE = re.compile(r'--model\s+"?([A-Za-z0-9._:\-]+)"?')

# Names that are Anthropic aliases, not Ollama models — skip.
_SKIP = {"opus", "sonnet", "haiku", "fable", "default"}

_cache: dict = {"at": 0.0, "reg": {}}


def _strip_cloud(full: str) -> str:
    """Resolved id = launch name minus its cloud marker (`:cloud` / `-cloud`)."""
    for suf in (":cloud", "-cloud"):
        if full.endswith(suf):
            return full[: -len(suf)]
    return full


def _extract(path: str) -> set[str]:
    names: set[str] = set()
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            txt = fh.read()
    except OSError:
        return names
    for m in _ARG_RE.finditer(txt):
        names.add(m.group(1))
    for m in _MODEL_RE.finditer(txt):
        v = m.group(1)
        if v and not v.startswith("$"):
            names.add(v)
    return names


def registry(ttl: float = 30.0) -> dict[str, str]:
    """Map resolved-id (lowercased) -> full launch name, cached for `ttl`s."""
    now = time.time()
    if now - float(_cache["at"]) < ttl and _cache["reg"]:
        return _cache["reg"]  # type: ignore[return-value]
    reg: dict[str, str] = {}
    for p in glob.glob(os.path.join(SCRIPTS_DIR, "runclaude_*.sh")):
        for full in _extract(p):
            if full.lower() in _SKIP:
                continue
            reg[_strip_cloud(full).lower()] = full
    _cache["at"], _cache["reg"] = now, reg
    return reg


def canonical(resolved: str | None) -> str | None:
    """Full launch name for a resolved model id, or None if unknown."""
    if not resolved:
        return None
    return registry().get(resolved.lower())


# Scripts that can't resume a session on one model — hide from the picker.
# `default` opens plain `claude` in the terminal and takes no session id.
_NOT_LAUNCHERS = {"base", "ollama", "default"}


def launchers() -> list[dict]:
    """The runclaude_<model>.sh scripts, one per selectable model.

    Returns [{key, script, model}] sorted by key — `key` is the name after
    `runclaude_` (e.g. "kimi"), `script` the absolute path, `model` the launch
    model arg it passes (best-effort; may be empty if not parseable).
    """
    out = []
    for path in sorted(glob.glob(os.path.join(SCRIPTS_DIR, "runclaude_*.sh"))):
        key = os.path.basename(path)[len("runclaude_"):-len(".sh")]
        if key in _NOT_LAUNCHERS:
            continue
        names = _extract(path)
        model = sorted(names)[0] if names else ""
        out.append({"key": key, "script": path, "model": model})
    return out


def agy_launchers() -> list[dict]:
    """The runagy_<x>.sh scripts — Antigravity (agy) tmux launchers.

    agy resumes a session with `agy --conversation <id>`; the script wraps that
    (tmux name == conversation id). Returns [{key, script}] sorted by key.
    """
    out = []
    for path in sorted(glob.glob(os.path.join(SCRIPTS_DIR, "runagy_*.sh"))):
        key = os.path.basename(path)[len("runagy_"):-len(".sh")]
        out.append({"key": key, "script": path, "model": "agy"})
    return out


def grok_launchers() -> list[dict]:
    """The rungrok_<x>.sh scripts — xAI grok tmux launchers.

    grok resumes a session with `grok --resume <id>` / pins a new one with
    `grok --session-id <uuid>`; the script wraps that (tmux name == session id).
    Returns [{key, script}] sorted by key.
    """
    out = []
    for path in sorted(glob.glob(os.path.join(SCRIPTS_DIR, "rungrok_*.sh"))):
        key = os.path.basename(path)[len("rungrok_"):-len(".sh")]
        out.append({"key": key, "script": path, "model": "grok"})
    return out


def opencode_launchers() -> list[dict]:
    """The runopencode_<x>.sh scripts, one per model.

    `runopencode_base.sh` is the shared machinery those wrappers call, not
    something you can launch on its own, so it's filtered out the same way
    runclaude_base.sh is. `model` is provider/model, the form a session records.
    Returns [{key, script, model}] sorted by key.
    """
    out = []
    for path in sorted(glob.glob(os.path.join(SCRIPTS_DIR, "runopencode_*.sh"))):
        key = os.path.basename(path)[len("runopencode_"):-len(".sh")]
        if key in _NOT_LAUNCHERS:
            continue
        with open(path, encoding="utf-8", errors="ignore") as fh:
            m = _OPENCODE_RE.search(fh.read())
        model = f"{m[1] or 'opencode-go'}/{m[2]}" if m else ""
        out.append({"key": key, "script": path, "model": model})
    return out


def launch(script: str, session_id: str, cwd: str, timeout: int = 150) -> dict:
    """Resume a session by running its launcher, as a terminal would.

    `script` must come from one of the lists above, never from a request.
    The tmux launchers (agy, grok) end by attaching to the session, which fails
    without a terminal, so success is the id they print first, not exit code 0.
    """
    try:
        r = subprocess.run([script, session_id], cwd=cwd, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"the launcher did not finish in {timeout}s"}
    except OSError as e:
        return {"ok": False, "error": str(e)}
    if session_id in r.stdout.split():
        return {"ok": True}
    lines = r.stderr.strip().splitlines() or [f"the launcher exited with code {r.returncode}"]
    return {"ok": False, "error": lines[-1].removeprefix("Error: ")}
