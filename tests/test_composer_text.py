"""
Whether a Claude composer holds text someone typed. Finish notices and
auto-resume wait while it does. The lines are captured from Claude Code 2.1.358.
"""

import pytest

from server import tmuxio


@pytest.mark.parametrize("line, typed", [
    ("\x1b[39m❯\xa0", False),
    ("\x1b[39m❯\xa0\x1b[2mcheck the echo result\x1b[0m", False),   # a suggestion
    ("\x1b[39m❯\xa0hello", True),
    ("\x1b[39m❯\xa0[Pasted text #3 +29 lines]", True),
])
def test_only_typed_text_counts(monkeypatch, line, typed):
    screen = f"⏺ Done.\n────\n{line}\n────\n  \x1b[2m⏸ manual mode on\x1b[0m\n"
    monkeypatch.setattr(tmuxio, "capture_pane_ansi", lambda sid: screen)
    assert tmuxio._composer_has_text("s") is typed
