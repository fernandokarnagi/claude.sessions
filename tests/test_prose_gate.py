"""
An assistant's own numbered list is not a permission gate once the REPL has
moved past it.

A prose list under "To proceed, I need you to confirm:" carries no ❯ pointer and
is only let through by the "proceed" hint. It stays on the visible pane long
after you answered, so the approval card kept popping up while the session was
already working. A live gate is always the last thing on screen; anything the
REPL rendered after the list proves the list is history.
"""

from server import tmuxio

PROSE_THEN_WORK = """\
  Order: repo changes merge first, then AWS.

  To proceed, I need you to confirm:
  1. Delete everything. This can't be undone.
  2. For SG sg-0290: leave it alone?
  3. Should I create a GitLab plan issue?

✻ Cogitated for 2m 28s · done 5:09 PM

❯ 1

⏺ Going ahead with 1.

✶ Unraveling… (1m 18s)
─────────
❯
─────────
"""

LIVE_GATE = """\
⏺ Bash command

  rm -rf ./build

Do you want to proceed?
  1. Yes
  2. No
"""


def test_prose_list_followed_by_repl_output_is_not_a_gate():
    assert tmuxio.parse_prompt(PROSE_THEN_WORK) is None


def test_hint_only_gate_at_bottom_still_detected():
    p = tmuxio.parse_prompt(LIVE_GATE)
    assert p is not None
    assert p["question"] == "Do you want to proceed?"


def test_pointer_gate_below_stale_prose_still_detected():
    screen = PROSE_THEN_WORK.rsplit("✶", 1)[0] + (
        "Do you want to proceed?\n❯ 1. Yes\n  2. No\n")
    p = tmuxio.parse_prompt(screen)
    assert p is not None
    assert [o["label"] for o in p["options"]] == ["Yes", "No"]
