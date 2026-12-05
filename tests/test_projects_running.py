"""/api/projects counts running members and puts those projects first."""

import os
import sys

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from server import projects, runner, tmuxio  # noqa: E402
from server.app import app  # noqa: E402


def test_projects_with_running_sessions_come_first(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "_PATH", str(tmp_path / ".projects.json"))
    monkeypatch.setattr(tmuxio, "tmux_sessions", lambda: {"s1", "s2"})
    monkeypatch.setattr(runner, "running_ids", lambda: {"s3"})
    # busy is older, so newest-first alone would list it second
    busy = projects.create_project("busy")["id"]
    monkeypatch.setattr(projects, "_now", lambda: "2099-01-01T00:00:00Z")
    quiet = projects.create_project("quiet")["id"]
    # tag() checks only the project, so fake session ids are fine here
    for sid in ("s1", "s3", "idle"):
        projects.tag(sid, busy)
    projects.tag("idle2", quiet)
    rows = TestClient(app).get("/api/projects").json()["projects"]
    assert [(p["title"], p["running_count"]) for p in rows] == [("busy", 2), ("quiet", 0)]
