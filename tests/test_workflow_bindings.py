"""
Bindings — one workflow pinned to one session, with the log of what was sent.
"""

import pytest

from server import workflows

SID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


def run(sid):
    return workflows.start_run(sid, run_id="r1", agent_id="Builder", agent_name="Builder",
                               model="m", chars=1, edited=False)


@pytest.fixture(autouse=True)
def scratch(tmp_path, monkeypatch):
    monkeypatch.setattr(workflows, "_PATH", str(tmp_path / "workflows.json"))


@pytest.fixture
def wid():
    return workflows.create_workflow("Feature delivery")["id"]


def test_bind_starts_with_no_runs(wid):
    b = workflows.bind(SID, wid)
    assert b["workflow_id"] == wid
    assert b["title"] == "Feature delivery"
    assert b["run_count"] == 0
    assert workflows.get_binding(SID) == b


def test_bind_unknown_workflow(wid):
    assert workflows.bind(SID, "deadbeef0000") is None


def test_rebinding_replaces_and_resets(wid):
    other = workflows.create_workflow("Other")["id"]
    workflows.bind(SID, wid)
    run(SID)
    b = workflows.bind(SID, other)
    assert b["workflow_id"] == other
    assert b["run_count"] == 0


def test_unbind(wid):
    workflows.bind(SID, wid)
    assert workflows.unbind(SID) is True
    assert workflows.get_binding(SID) is None
    assert workflows.unbind(SID) is False


def test_deleting_the_workflow_drops_the_binding(wid):
    workflows.bind(SID, wid)
    workflows.delete_workflow(wid)
    assert workflows.get_binding(SID) is None


def test_bindings_by_session_is_one_read(wid):
    workflows.bind(SID, wid)
    workflows.bind(OTHER, wid)
    run(OTHER)
    rows = workflows.bindings_by_session()
    assert rows[SID]["title"] == "Feature delivery"
    assert (rows[SID]["run_count"], rows[OTHER]["run_count"]) == (0, 1)


def test_rekey_moves_the_binding(wid):
    workflows.bind(SID, wid)
    run(SID)
    workflows.rekey(SID, OTHER)
    assert workflows.get_binding(SID) is None
    assert workflows.get_binding(OTHER)["run_count"] == 1


def test_rekey_noop_cases(wid):
    workflows.rekey(SID, SID)
    workflows.rekey("nothing-here", OTHER)
    assert workflows.get_binding(OTHER) is None


def test_rekey_does_not_clobber_an_existing_binding(wid):
    """A session that already carries a workflow keeps it — the /clear target
    is the newer conversation, and its own assignment wins."""
    other_wf = workflows.create_workflow("Other")["id"]
    workflows.bind(SID, wid)
    workflows.bind(OTHER, other_wf)
    workflows.rekey(SID, OTHER)
    assert workflows.get_binding(OTHER)["workflow_id"] == other_wf
