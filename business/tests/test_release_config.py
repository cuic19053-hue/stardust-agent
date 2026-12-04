"""Deployment mode boundaries for the single-user Java workbench."""
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from business import run


@pytest.mark.parametrize("custom", [False, True], ids=["default-directory", "existing-pilot"])
def test_launcher_selects_only_the_pilot_directory(tmp_path, monkeypatch, custom):
    monkeypatch.setattr(run, "ROOT", tmp_path / "repo")
    legacy = tmp_path / "regular-workbench"
    monkeypatch.setenv("PROPOSAL_AGENT_DATA_DIR", str(legacy))
    monkeypatch.delenv("STARDUST_JAVA_DATA_DIR", raising=False)
    expected = run.ROOT / ".agent-data/java-workbench"
    if custom:
        expected = tmp_path / "previous-pilot"
        expected.mkdir()
        monkeypatch.setenv("STARDUST_JAVA_DATA_DIR", str(expected))

    env = run.local_environment()

    assert Path(env["PROPOSAL_AGENT_DATA_DIR"]) == expected
    assert expected.is_dir()
    assert not legacy.exists()


@pytest.fixture
def api(tmp_path, monkeypatch):
    # Importing the app initializes its default store.
    monkeypatch.setenv("PROPOSAL_AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SUPABASE_URL", "")
    from server import app

    monkeypatch.setenv("STARDUST_LOCAL_GATEWAY_TOKEN", "test-gateway")
    return app


def test_cloud_uses_verified_identity_even_with_local_gateway_setting(api, monkeypatch):
    monkeypatch.setattr(api, "CLOUD_MODE", True)
    monkeypatch.setattr(api, "SUPABASE_URL", "https://auth.invalid")
    monkeypatch.setattr(api, "SUPABASE_PUBLISHABLE_KEY", "test-public")
    monkeypatch.setattr(api.store, "list_projects", lambda: [{"owner": api.request_identity.get()["user_id"]}])
    verify = AsyncMock(return_value=httpx.Response(200, json={"id": "verified-student"}))
    with TestClient(api.app) as client:
        monkeypatch.setattr(api.app.state.auth_http, "get", verify)
        assert client.get("/api/ping").json()["status"] == "ok"
        config = client.get("/api/config").raise_for_status().json()
        assert config["cloud_mode"] and "java_chapters" not in config
        assert client.get("/api/projects", headers={"X-Stardust-Gateway": "test-gateway"}).status_code == 401
        headers = {"Authorization": "Bearer test-session"}
        projects = client.get("/api/projects", headers=headers).raise_for_status().json()
        assert projects == {"projects": [{"owner": "verified-student"}]}
        verify.assert_awaited_once_with("https://auth.invalid/auth/v1/user",
                                        headers={"apikey": "test-public", **headers}, timeout=10)


def test_local_gateway_still_protects_python_and_advertises_java_only_in_pilot(api, monkeypatch):
    monkeypatch.setattr(api, "CLOUD_MODE", False)
    with TestClient(api.app) as client:
        assert client.get("/api/config").status_code == 403
        assert client.get("/api/config", headers={"X-Stardust-Gateway": "other"}).status_code == 403
        config = client.get("/api/config", headers={"X-Stardust-Gateway": "test-gateway"}).raise_for_status().json()
        assert config["java_chapters"] and not config["cloud_mode"]
        monkeypatch.delenv("STARDUST_LOCAL_GATEWAY_TOKEN")
        assert "java_chapters" not in client.get("/api/config").raise_for_status().json()
