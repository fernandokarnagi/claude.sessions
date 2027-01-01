"""The 📂 button: shows the session's own folder in Finder, nothing else."""

import os
import sys
from types import SimpleNamespace

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from server import app as app_module  # noqa: E402


def _post(monkeypatch, summary):
    ran = []
    monkeypatch.setattr(app_module.parser, "get_summary", lambda sid: summary)
    monkeypatch.setattr(app_module.subprocess, "run", lambda cmd, **kw: ran.append(cmd)
                        or SimpleNamespace(returncode=0, stderr=""))
    return TestClient(app_module.app).post("/api/sessions/s1/open-folder").status_code, ran


def test_opens_the_sessions_folder_in_finder(tmp_path, monkeypatch):
    assert _post(monkeypatch, {"cwd": str(tmp_path)}) == (
        200, [["/usr/bin/open", "-a", "Finder", str(tmp_path)]])


def test_a_missing_folder_or_session_opens_nothing(tmp_path, monkeypatch):
    assert _post(monkeypatch, {"cwd": str(tmp_path / "gone")}) == (409, [])
    assert _post(monkeypatch, {"cwd": None}) == (409, [])
    assert _post(monkeypatch, None) == (404, [])
