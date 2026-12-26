"""
Workflow CRUD over HTTP. Validation is the store's; this file checks that the
right ValueError becomes the right status code.
"""

import pytest
from fastapi.testclient import TestClient

from server import workflows
from server.app import app

DOC = {"title": "W", "agent_id": "Builder", "instructions": "Ship it."}


@pytest.fixture(autouse=True)
def scratch(tmp_path, monkeypatch):
    monkeypatch.setattr(workflows, "_PATH", str(tmp_path / "workflows.json"))


@pytest.fixture
def client():
    return TestClient(app)


def test_create_and_list(client):
    r = client.post("/api/workflows", json={"title": "Feature delivery"})
    assert r.status_code == 200
    wid = r.json()["id"]
    rows = client.get("/api/workflows").json()["workflows"]
    assert [w["id"] for w in rows] == [wid]
    assert rows[0]["agent_name"] == ""


def test_create_requires_a_title(client):
    assert client.post("/api/workflows", json={"title": "  "}).status_code == 400


def test_get_full_document(client):
    wid = client.post("/api/workflows", json={"title": "W"}).json()["id"]
    assert client.put(f"/api/workflows/{wid}", json=DOC).status_code == 200
    doc = client.get(f"/api/workflows/{wid}").json()
    assert {k: doc[k] for k in DOC} == DOC


def test_get_unknown_is_404(client):
    assert client.get("/api/workflows/deadbeef0000").status_code == 404


def test_put_unknown_is_404(client):
    r = client.put("/api/workflows/deadbeef0000", json=DOC)
    assert r.status_code == 404


def test_delete(client):
    wid = client.post("/api/workflows", json={"title": "W"}).json()["id"]
    assert client.delete(f"/api/workflows/{wid}").status_code == 200
    assert client.delete(f"/api/workflows/{wid}").status_code == 404


def test_export_then_import(client):
    wid = client.post("/api/workflows", json={"title": "W"}).json()["id"]
    client.put(f"/api/workflows/{wid}", json=DOC)
    text = client.get(f"/api/workflows/{wid}/export").text
    assert "agent_id: Builder" in text
    r = client.post("/api/workflows/import", json={"yaml": text})
    assert r.status_code == 200
    assert r.json()["id"] != wid
    assert len(client.get("/api/workflows").json()["workflows"]) == 2


def test_export_unknown_is_404(client):
    assert client.get("/api/workflows/deadbeef0000/export").status_code == 404


def test_import_bad_yaml_is_400(client):
    r = client.post("/api/workflows/import", json={"yaml": "- a\n- b\n"})
    assert r.status_code == 400 and "mapping" in r.json()["detail"]


def test_import_oversized_yaml_is_413(client):
    text = "title: W\n" + ("x" * (1024 * 1024 + 1))
    r = client.post("/api/workflows/import", json={"yaml": text})
    assert r.status_code == 413
    assert r.json()["detail"] == "workflow file too large"


def test_import_rejects_alias_amplification(client):
    """yaml.safe_load resolves aliases by sharing references, so a handful
    of bytes can expand into megabytes once the parsed result is str()'d.
    Refusing any alias at parse time closes this off at the root, and must
    leave no partial workflow behind."""
    text = (
        "title: W\n"
        "a: &a [x, x, x, x, x, x, x, x, x]\n"
        "b: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a]\n"
        "c: [*b, *b, *b, *b, *b, *b, *b, *b, *b]\n"
    )
    r = client.post("/api/workflows/import", json={"yaml": text})
    assert r.status_code == 400
    assert "alias" in r.json()["detail"].lower()
    assert client.get("/api/workflows").json()["workflows"] == []


def test_import_rejects_deep_nesting(client):
    """A document well inside the byte guard can still blow the recursion
    limit in PyYAML's constructor; that must come back as 400, not 500."""
    depth = 20000
    text = "title: W\nx: " + "[" * depth + "]" * depth
    r = client.post("/api/workflows/import", json={"yaml": text})
    assert r.status_code == 400
    assert "nested" in r.json()["detail"].lower()
    assert client.get("/api/workflows").json()["workflows"] == []


def test_import_ignores_a_legacy_agents_block(client):
    """Agents come from n8n now. An agents block in an older file
    is not this store's business, so it is skipped rather than validated."""
    text = "title: W\nagents: [just-a-string]\nstages: []\n"
    r = client.post("/api/workflows/import", json={"yaml": text})
    assert r.status_code == 200
    assert "agents" not in r.json()


def test_import_of_a_stages_file_is_400_and_saves_nothing(client):
    r = client.post("/api/workflows/import", json={"yaml": "title: W\nstages: [{name: X}]\n"})
    assert r.status_code == 400 and "stages" in r.json()["detail"]
    assert client.get("/api/workflows").json()["workflows"] == []
