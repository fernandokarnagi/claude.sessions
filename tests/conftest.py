"""
Shared fixtures.

Workflow agents are n8n flows, so every test gets a fixed list of three in place
of a live n8n.

The full-text index is pointed at a scratch file for the same reason, and its
background refresh is disarmed: a test that calls /api/search must not spend
half a minute re-reading the operator's transcripts, nor write over the index
the running server is using.
"""

import pytest

from server import app, index, n8n, n8n_calls, sdkio


@pytest.fixture(autouse=True)
def _testclient_host(monkeypatch):
    """TestClient sends Host: testserver; allow it in tests only."""
    monkeypatch.setattr(app, "_LOCAL_HOSTS", app._LOCAL_HOSTS | {"testserver"})


@pytest.fixture(autouse=True)
def n8n_agents(tmp_path, monkeypatch):
    """Three agents, as if n8n had just answered. The settings and call log are
    scratch files, so no test reads the real keys or reaches the real n8n."""
    monkeypatch.setattr(n8n, "_PATH", str(tmp_path / ".n8n.json"))
    monkeypatch.setattr(n8n_calls, "_PATH", str(tmp_path / ".n8n_calls.json"))
    agents = [{"id": name, "name": name, "description": note, "path": name.lower(),
               "url": f"http://127.0.0.1:5678/workflow/{name}"}
              for name, note in (("Builder", "Write the code"),
                                 ("Researcher", "Find prior art"),
                                 ("Reviewer", "Check the work"))]
    listing = {"state": "online", "error": "", "agents": agents, "invalid": []}
    monkeypatch.setattr(n8n, "_cache", {"until": float("inf"), "listing": listing})
    return listing


@pytest.fixture(autouse=True)
def search_index(tmp_path, monkeypatch):
    """A scratch index path, and no background refresh unless a test asks."""
    monkeypatch.setattr(index, "DB_PATH", str(tmp_path / ".search.db"))
    monkeypatch.setattr(index, "ensure_fresh", lambda force=False: False)
    return tmp_path / ".search.db"


@pytest.fixture(autouse=True)
def sdk_dir(tmp_path, monkeypatch):
    """No runner in this folder, so no test sees or drives a real SDK session."""
    monkeypatch.setattr(sdkio, "DIR", str(tmp_path / "sdk"))
    monkeypatch.setattr(sdkio, "_cache", {"at": 0.0, "state": {}})
