"""The workbench changes the command owner only when its cloud deployment enables it."""
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from proposal import cloud_business


@pytest.fixture
def business(monkeypatch):
    monkeypatch.setenv("STARDUST_BUSINESS_URL", "https://business.example.test/stardust-business")
    monkeypatch.setenv("STARDUST_BUSINESS_SECRET", "test-internal-identity-only-123456789")
    requests = []

    def respond(req):
        requests.append(req)
        return httpx.Response(200, json={"id": "test-owner"})

    with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=False) as client:
        monkeypatch.setattr(cloud_business, "_client", client)
        yield requests


def test_account_and_service_credentials_reach_only_the_configured_command(business):
    assert cloud_business.call("/v1/session", {}, token="user-session") == {"id": "test-owner"}
    first, = business
    assert str(first.url) == "https://business.example.test/stardust-business/v1/session"
    assert first.headers["Authorization"] == "Bearer user-session"
    assert first.headers["X-Stardust-Business"] == "test-internal-identity-only-123456789"
    assert not first.headers["Cookie"]


@pytest.mark.parametrize("location", ["", "http://not-local.example.test", "https://business.example.test?callback=data"])
def test_incomplete_or_cleartext_cloud_configuration_stops_the_request(business, monkeypatch, location):
    monkeypatch.setenv("STARDUST_BUSINESS_URL", location)
    with pytest.raises(cloud_business.CloudBusinessError) as error:
        cloud_business.call("/v1/session", {}, token="user-session")
    assert error.value.status == 503
    assert not business


def test_middleware_sets_identity_from_spring_and_preserves_java_unavailability(monkeypatch):
    from fastapi.testclient import TestClient
    import app

    observed = []
    async def session(path, payload, *, token):
        observed.append((path, token))
        if token == "expired":
            raise cloud_business.CloudBusinessError(401, "登录已过期")
        if token == "unavailable":
            raise cloud_business.CloudBusinessError(503)
        return {"id": "user-id", "created_at": "2026-01-01T00:00:00Z"}

    monkeypatch.setattr(app, "CLOUD_MODE", True)
    monkeypatch.setattr(cloud_business, "enabled", lambda: True)
    monkeypatch.setattr(cloud_business, "async_call", session)
    class ListStore:
        def list_projects(self):
            assert app.request_identity.get()["user_id"] == "user-id"
            return []
    monkeypatch.setattr(app, "store", ListStore())
    with TestClient(app.app) as client:
        ok = client.get("/api/projects", headers={"Authorization": "Bearer user-session"})
        assert ok.status_code == 200 and ok.json() == {"projects": []}
        assert ok.headers["X-Stardust-Business-Runtime"] == "spring-boot"
        for token, status in [("expired", 401), ("unavailable", 503)]:
            assert client.get("/api/projects", headers={"Authorization": "Bearer " + token}).status_code == status
    assert observed[0] == ("/v1/session", "user-session")


def test_direct_provider_switch_requires_java_and_the_current_material_lease(monkeypatch):
    from fastapi.testclient import TestClient
    from unittest.mock import Mock
    import app

    primary = "test-only-business-transport-credential-00001"
    target = {"id": "a" * 32, "lease": "b" * 32, "request_id": "o2x1_" + "c" * 32,
              "owner_id": "00000000-0000-0000-0000-000000000001", "api_key_id": 7}
    context = {"kind": "section", "owner_id": target["owner_id"], "payload": {"paid": True, "platform": True}}
    monkeypatch.setattr(app, "CLOUD_MODE", True)
    monkeypatch.setenv("STARDUST_BUSINESS_SECRET", primary)
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY_ID", "7")
    lease = Mock(return_value=(None, context))
    switch = Mock(return_value=True)
    monkeypatch.setattr(app, "_material_worker_bridge", lease)
    monkeypatch.setattr(app.deepseek_fallback, "switch_cloud_hold", switch)
    path = "/api/material/internal/business-switch"
    with TestClient(app.app) as client:
        assert client.post(path, json=target).status_code == 403
        assert not lease.called
        headers = {"X-Stardust-Business": primary, "Authorization": "Bearer local-worker-fixture"}
        assert client.post(path, headers=headers, json={**target, "api_key_id": 9}).status_code == 403
        assert not switch.called
        response = client.post(path, headers=headers, json=target)
        assert response.status_code == 200 and response.json() is True
    switch.assert_called_once_with(target["owner_id"], target["request_id"], 7,
                                   job_kind="material", job_id=target["id"], lease=target["lease"])


@pytest.mark.parametrize("action", ["claim", "heartbeat", "checkpoint", "finish"])
def test_ch_worker_queue_scoped_to_local_origin(business, monkeypatch, action):
    monkeypatch.setattr(cloud_business, "_worker_local", True)
    path = "/v1/worker/" + action
    with pytest.raises(cloud_business.CloudBusinessError):
        cloud_business.call(path, {}, token="worker-example")
    monkeypatch.setenv("STARDUST_BUSINESS_URL", "http://127.0.0.1:18092")
    with pytest.raises(cloud_business.CloudBusinessError):
        cloud_business.call("/v1/session", {}, token="worker-example")
    with pytest.raises(cloud_business.CloudBusinessError):
        cloud_business.call(path, {})
    assert not business
    cloud_business.call(path, {"test": 1}, token="worker-example")
    first, = business
    assert str(first.url) == "http://127.0.0.1:18092" + path
    assert first.headers["authorization"] == "Bearer worker-example"


def test_queue_transport_lost_reply_is_not_replayed(business, monkeypatch):
    monkeypatch.setattr(cloud_business, "_worker_local", True)
    monkeypatch.setenv("STARDUST_BUSINESS_URL", "http://127.0.0.1:18092")

    def timeout(req):
        business.append(req)
        raise httpx.ReadTimeout("synthetic timeout")

    with httpx.Client(transport=httpx.MockTransport(timeout)) as client:
        monkeypatch.setattr(cloud_business, "_client", client)
        with pytest.raises(cloud_business.CloudBusinessError) as caught:
            cloud_business.call("/v1/worker/finish", {}, token="worker-example")
        assert caught.value.status == 503
        assert len(business) == 1
