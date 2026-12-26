"""
YAML round-trip — a workflow you can diff, review, and keep in git.

The agent lives in n8n and is referenced by id, so a file also imports on a
machine that does not have that agent.

Import always mints a new id: bringing a file in must never silently
overwrite a workflow you are already running.
"""

import pytest
import yaml

from server import workflows


@pytest.fixture(autouse=True)
def scratch(tmp_path, monkeypatch):
    monkeypatch.setattr(workflows, "_PATH", str(tmp_path / "workflows.json"))


@pytest.fixture
def wid():
    w = workflows.create_workflow("Feature delivery")["id"]
    workflows.update_workflow(w, agent_id="Builder", instructions="First line.\n\nSecond: line.")
    return w


def test_export_shape(wid):
    # Identity and timestamps belong to this machine, not to the document.
    assert set(yaml.safe_load(workflows.to_yaml(wid))) == {"title", "agent_id", "instructions"}


def test_export_unknown_workflow():
    assert workflows.to_yaml("deadbeef0000") is None


def test_round_trip_makes_an_equal_copy_with_a_new_id(wid):
    copy = workflows.from_yaml(workflows.to_yaml(wid))
    assert copy["id"] != wid
    original = workflows.get_workflow(wid)
    for field in ("title", "agent_id", "instructions"):
        assert copy[field] == original[field]


def test_import_rejects_non_mapping():
    with pytest.raises(ValueError, match="mapping"):
        workflows.from_yaml("- just\n- a list\n")


def test_import_rejects_broken_yaml():
    with pytest.raises(ValueError, match="YAML"):
        workflows.from_yaml("title: [unclosed\n")


def test_import_rejects_missing_title():
    with pytest.raises(ValueError, match="title"):
        workflows.from_yaml("stages: []\n")


def test_import_needs_only_a_title_and_keeps_an_unknown_agent():
    assert workflows.from_yaml("title: W\n")["agent_id"] == ""
    assert workflows.from_yaml("title: W\nagent_id: ghost\n")["agent_id"] == "ghost"


def test_import_refuses_a_file_that_uses_stages():
    with pytest.raises(ValueError, match="uses stages"):
        workflows.from_yaml("title: W\nstages:\n  - name: X\n")
    assert workflows.list_workflows() == []
