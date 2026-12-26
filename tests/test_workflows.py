"""
Workflows — the store. A workflow is a name, one n8n agent and optional
instructions. The agents are not stored here: see test_n8n.py for the list, and
conftest.py for the fixed agents these tests read.

Every test points the store at a tmp file, so the real state under server/ is
never touched.
"""

import json

import pytest

from server import workflows


@pytest.fixture(autouse=True)
def scratch(tmp_path, monkeypatch):
    monkeypatch.setattr(workflows, "_PATH", str(tmp_path / "workflows.json"))


def test_create_defaults():
    wf = workflows.create_workflow("  Check requirements  ")
    assert wf["title"] == "Check requirements"        # stored trimmed
    assert wf["agent_id"] == "" and wf["instructions"] == ""
    assert len(wf["id"]) == 12
    assert wf["created_at"] and wf["updated_at"]


def test_update_replaces_only_what_is_passed():
    wid = workflows.create_workflow("W")["id"]
    workflows.update_workflow(wid, agent_id="Builder", instructions="  Do it.  ")
    wf = workflows.update_workflow(wid, title="New")
    assert (wf["title"], wf["agent_id"], wf["instructions"]) == ("New", "Builder", "Do it.")


def test_a_record_from_the_stage_days_loads_and_saves():
    with open(workflows._PATH, "w") as fh:
        json.dump({"workflows": {"old": {
            "title": "Old", "description": "d", "agents": [{"id": "x"}],
            "stages": [{"id": "s1", "name": "One", "agent_ids": ["Builder"]}],
            "created_at": "2026-01-01", "updated_at": "2026-01-01"}}}, fh)
    assert workflows.list_workflows()[0]["title"] == "Old"
    assert workflows.get_workflow("old")["agent_id"] == ""
    workflows.update_workflow("old", agent_id="Builder")
    rec = json.load(open(workflows._PATH))["workflows"]["old"]
    assert rec["agent_id"] == "Builder"
    assert not {"stages", "agents", "description"} & set(rec)


def test_an_agent_id_n8n_does_not_know_is_kept():
    """n8n can be offline, or a flow unpublished. The workflow must still save."""
    wid = workflows.create_workflow("W")["id"]
    assert workflows.update_workflow(wid, agent_id="ghost")["agent_id"] == "ghost"
    assert workflows.list_workflows()[0]["agent_name"] == ""


def test_list_is_newest_first_with_agent_and_session_count():
    a = workflows.create_workflow("A")["id"]
    workflows.update_workflow(a, agent_id="Builder")
    workflows.create_workflow("B")
    workflows.bind("sid", a)
    rows = workflows.list_workflows()
    assert [r["title"] for r in rows] == ["B", "A"]
    assert [(r["agent_name"], r["session_count"]) for r in rows] == [("", 0), ("Builder", 1)]


def test_create_blank_title_falls_back():
    assert workflows.create_workflow("   ")["title"] == "Untitled workflow"


def test_update_unknown_workflow_returns_none():
    assert workflows.update_workflow("deadbeef0000", title="x") is None


def test_delete():
    wid = workflows.create_workflow("W")["id"]
    assert workflows.delete_workflow(wid) is True
    assert workflows.get_workflow(wid) is None
    assert workflows.delete_workflow(wid) is False


def test_corrupt_file_reads_as_empty(tmp_path, monkeypatch):
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(workflows, "_PATH", str(path))
    assert workflows.list_workflows() == []
