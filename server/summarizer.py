"""
summarizer.py — turn a session's last assistant message into text for the UI:
a one-paragraph "what's expected from you" summary (generate), or the follow-up
message to queue as a task (as_task).

Runs the user's configured model via `claude --print --output-format json`
on the session's last assistant message. The throwaway run is isolated to a
dedicated cwd and its transcript is deleted afterwards, so it never appears in
the dashboard's session list.
"""

from __future__ import annotations

import asyncio
import glob
import json
import os
import re
import shutil
from typing import Optional

from . import parser

CLAUDE_BIN = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
GEN_TIMEOUT = 90  # seconds
MAX_INPUT_CHARS = 4000

PROMPT = """You are summarizing a paused AI coding session for the user who \
stepped away. Below is the assistant's most recent message, after which it \
stopped and is now waiting for the user. In ONE concise paragraph, with no \
preamble, heading, or quotes, tell the user what response or decision the \
assistant needs from them to continue. If it asked specific questions or \
offered options, fold them in briefly. Write in second person ("you").

Assistant's last message:
\"\"\"
{msg}
\"\"\""""

TASK_PROMPT = """Below is the most recent message from an AI coding assistant, \
after which it stopped and is now waiting for its user. Write the follow-up \
message the user should send back to keep the work moving: the decision, answer, \
or instruction the assistant is waiting for. Reply with that message only — no \
preamble, heading, quotes, or explanation. Keep it under 40 words, imperative, \
and specific to what was asked. If the assistant offered options, pick the one it \
recommended and say so.

Assistant's last message:
\"\"\"
{msg}
\"\"\""""


PIN_TASK_PROMPT = """Below is a message pinned out of an AI coding session — \
it may be something the user said or something the assistant replied. Write the \
follow-up message the user should send to that session to act on what was pinned: \
the instruction, question, or decision it implies. Reply with that message only — \
no preamble, heading, quotes, or explanation. Keep it under 40 words, imperative, \
and specific to the pinned text.

Pinned message (from the {kind}):
\"\"\"
{msg}
\"\"\""""


NOTE_HEADLINE_PROMPT = """Below is a message pinned out of an AI coding session \
and about to be filed as a note on a presales bid record. Write ONE sentence \
saying what the message is about, so someone scanning a list of collapsed notes \
knows whether to open this one. Reply with that sentence only — no preamble, \
heading, quotes, bullet, or Markdown. Under 20 words, plain prose, past or \
present tense, ending in a full stop. Name the specific thing (the bid decision, \
the number, the blocker), not the genre of message.

Pinned message (from the {kind}):
\"\"\"
{msg}
\"\"\""""


def _delete_throwaway(session_id: str) -> None:
    for p in glob.glob(os.path.join(parser.PROJECTS_DIR, "*", f"{session_id}.jsonl")):
        try:
            os.remove(p)
        except OSError:
            pass


async def generate(last_assistant_text: str) -> Optional[str]:
    """Return a one-paragraph summary, or None on failure."""
    return await _run(PROMPT, last_assistant_text)


async def as_task(last_assistant_text: str) -> Optional[str]:
    """Return the last assistant message rewritten as the follow-up message to
    send back — the text of a queued task. None on failure.

    Same throwaway run as generate(); only the prompt differs.
    """
    return await _run(TASK_PROMPT, last_assistant_text)


async def as_pin_task(text: str, kind: str = "assistant") -> Optional[str]:
    """Return the task text for a pinned message — the follow-up to send back.

    Pins are taken from both sides of the conversation, so this can't reuse
    as_task's prompt: that one assumes the text is the assistant's last turn.
    None on failure, and the caller falls back to the pinned text itself.
    """
    who = "user" if kind == "user" else "assistant"
    return await _run(PIN_TASK_PROMPT.replace("{kind}", who), text)


async def as_note_headline(text: str, kind: str = "assistant") -> Optional[str]:
    """Return one sentence describing a pinned message, for the top of the bid
    note it becomes. None on failure — the note is still worth writing without
    a headline, it just reads as it did before.

    The model is told to answer in one plain sentence and is trimmed to one here
    anyway: the note's first line is what the tracker shows collapsed, so a
    second line or a stray bullet would break the row it has to fit on.
    """
    who = "user" if kind == "user" else "assistant"
    line = await _run(NOTE_HEADLINE_PROMPT.replace("{kind}", who), text)
    return _one_line(line)


# Markers the model was told not to emit. Cheap to strip, and the cost of
# leaving one in is a `##` or a `- ` rendered raw at the top of the bid record.
_HEADLINE_STRIP = re.compile(r"^\s*(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s?)")

HEADLINE_MAX_CHARS = 220


def _one_line(text: Optional[str]) -> Optional[str]:
    """One sentence, no Markdown, no wrapping quotes, short enough to sit on a
    single row."""
    if not text:
        return None
    line = _HEADLINE_STRIP.sub("", text.strip().splitlines()[0]).strip()
    line = line.strip("*_`").strip()
    if len(line) > 1 and line[0] in "\"'“‘" and line[-1] in "\"'”’":
        line = line[1:-1].strip()
    if len(line) > HEADLINE_MAX_CHARS:
        line = line[:HEADLINE_MAX_CHARS].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    return line or None


EMAIL_PROMPT = """Below is the text of one email (attachments are not \
included). Write for its recipient, in second person ("you"), with no preamble:

Summary: two to four sentences on what the email says and what it asks.
What to do: one to three short lines on the action you should take, with any \
deadline the email names. Say "Nothing needed" if it is only for information.

Email:
\"\"\"
{msg}
\"\"\""""

MAX_EMAIL_CHARS = 12000


async def summarize_email(body_text: str) -> Optional[str]:
    """Summary + suggested action for one email body (plain text, no attachments)."""
    return await _run(EMAIL_PROMPT, body_text, limit=MAX_EMAIL_CHARS)


async def _run(prompt_tmpl: str, last_assistant_text: str,
               limit: int = MAX_INPUT_CHARS) -> Optional[str]:
    text = (last_assistant_text or "").strip()
    if not text:
        return None
    os.makedirs(parser.SUMMARIZER_CWD, exist_ok=True)

    prompt = prompt_tmpl.replace("{msg}", text[:limit])
    # No tools, no MCP: the input can be an outside email, and a summary needs
    # none. `--` because --tools takes many values and would eat the prompt.
    cmd = [CLAUDE_BIN, "--print", "--output-format", "json",
           "--strict-mcp-config", "--tools", "", "--", prompt]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=parser.SUMMARIZER_CWD,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=GEN_TIMEOUT)
    except (FileNotFoundError, asyncio.TimeoutError):
        return None

    raw = out.decode("utf-8", "replace").strip()
    if not raw:
        return None

    # `--output-format json` returns a single result object with result+session_id
    try:
        data = json.loads(raw)
        summary = (data.get("result") or "").strip()
        sid = data.get("session_id")
        if sid:
            _delete_throwaway(sid)
    except json.JSONDecodeError:
        summary = raw  # fall back to raw text if not JSON

    return summary or None
