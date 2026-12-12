"""Account API contract with a synthetic Spring service. Tests never contact an account provider."""
import json

from fastapi.testclient import TestClient
import httpx
import pytest


@pytest.fixture
def gateway(monkeypatch, tmp_path):
    monkeypatch.setenv("PROPOSAL_AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SUPABASE_URL", "")
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "")
    from server import app
    from proposal import cloud_business

    calls = []
    replies = []

    def spring(request):
        assert request.method == "POST"
        assert request.url.host == "business.example.test"
        assert request.headers["X-Stardust-Business"] == "fixture-service-credential-32-characters"
        calls.append((request.url.path, json.loads(request.content), request.headers.get("authorization")))
        status, body = replies.pop(0)
        return httpx.Response(status, json=body)

    def unexpected(*args, **kwargs):
        pytest.fail("Unexpected legacy account transport")

    monkeypatch.setattr(app, "auth_http", unexpected)
    monkeypatch.setattr(app, "CLOUD_MODE", True)
    monkeypatch.setattr(app, "_platform_bundle_ready", lambda: False)
    monkeypatch.setenv("STARDUST_BUSINESS_URL", "https://business.example.test")
    monkeypatch.setenv("STARDUST_BUSINESS_SECRET", "fixture-service-credential-32-characters")
    with httpx.Client(transport=httpx.MockTransport(spring)) as transport, TestClient(app.app) as browser:
        monkeypatch.setattr(cloud_business, "_client", transport)
        yield browser, replies, calls
    assert replies == []


@pytest.mark.parametrize("action", ["login", "signup"])
def test_legacy_credentials_delegate_with_same_response(gateway, action):
    client, replies, calls = gateway
    user = {"id": "fixture-user", "created_at": "2026-10-19T00:00:00Z"}
    response = user if action == "signup" else {"user": user, "access_token": "fixture-access"}
    replies.append((200, {"status": 200, "payload": response}))
    result = client.post("/api/auth/" + action, json={
        "email": " Student@Example.Test ", "password": "fixture-password", "captcha_token": "fixture-captcha",
    })
    assert result.status_code == 200
    assert result.json() == response
    assert "no-store" in result.headers["cache-control"]
    path, command, token = calls.pop()
    assert path == "/v1/auth/exchange" and command["method"] == "POST" and token is None
    body = {"email": "student@example.test", "password": "fixture-password"}
    if action == "signup":
        body["gotrue_meta_security"] = {"captcha_token": "fixture-captcha"}
        assert command["query"] == {} and command["path"] == "signup"
    else:
        assert command["query"] == {"grant_type": "password"} and command["path"] == "token"
    assert command["body"] == body


def test_sdk_refresh_forwards_session_and_rate_limit(gateway, caplog):
    client, replies, calls = gateway
    payload = {"error_code": "over_request_rate_limit", "msg": "Rate limit exceeded"}
    replies.append((200, {"status": 429, "payload": payload, "retry_after": "30", "location": "ignored"}))
    result = client.post("/api/auth/proxy/token?grant_type=refresh_token",
                         json={"refresh_token": "fixture-refresh-secret"},
                         headers={"Authorization": "Bearer fixture-access", "X-Forwarded-For": "untrusted"})
    assert result.status_code == 429 and result.json() == payload and result.headers["retry-after"] == "30"
    assert "location" not in result.headers and "no-store" in result.headers["cache-control"]
    assert calls == [("/v1/auth/exchange", {"method": "POST", "path": "token", "query": {"grant_type": "refresh_token"},
                                           "body": {"refresh_token": "fixture-refresh-secret"}}, "Bearer fixture-access")]
    assert "fixture-refresh-secret" not in caplog.text and "fixture-access" not in caplog.text


def test_legacy_auth_uses_friendly_errors_and_retry_after(gateway):
    client, replies, _ = gateway
    replies.append((200, {"status": 429, "payload": {"msg": "Rate limit exceeded"}, "retry_after": "42"}))
    result = client.post("/api/auth/login", json={"email": "student@example.test", "password": "fixture"})
    assert result.status_code == 429 and result.headers["retry-after"] == "42"
    assert "过于频繁" in result.json()["detail"]


def test_sdk_logout_keeps_empty_no_content(gateway):
    client, replies, calls = gateway
    replies.append((200, {"status": 204, "payload": None}))
    result = client.post("/api/auth/proxy/logout?scope=local", headers={"Authorization": "Bearer fixture-user"})
    assert result.status_code == 204 and result.content == b""
    assert calls[0][1] == {"method": "POST", "path": "logout", "query": {"scope": "local"}, "body": None}


def test_sdk_rejects_invalid_requests_before_business_call(gateway):
    client, _, calls = gateway
    assert client.post("/api/auth/proxy/admin/users").status_code == 404
    assert client.post("/api/auth/proxy/signup", content=b"z" * 16385).status_code == 413
    assert client.post("/api/auth/proxy/token?grant_type=password&grant_type=refresh_token").status_code == 400
    for data in (b"not json", b"[]", b'{"number":NaN}', b'{"value":"\\uD800"}'):
        assert client.post("/api/auth/proxy/signup", content=data).status_code == 400
    assert client.get("/api/auth/proxy/user", headers={"Authorization": "Basic unused"}).status_code == 401
    assert calls == []


def test_sdk_rejects_redirect_and_header_injection_in_envelope(gateway):
    client, replies, _ = gateway
    replies.append((200, {"status": 307, "payload": {}, "location": "https://ignored.example.test"}))
    result = client.get("/api/auth/proxy/settings")
    assert result.status_code == 503 and "location" not in result.headers
    replies.append((200, {"status": 429, "payload": {"msg": "rate limit"}, "retry_after": "5\r\nX-Other: bad"}))
    result = client.get("/api/auth/proxy/settings")
    assert result.status_code == 429 and "retry-after" not in result.headers and "x-other" not in result.headers


@pytest.mark.parametrize("background", [False, True])
def test_balance_reconciles_at_existing_owner_then_delegates_read(gateway, monkeypatch, background):
    from server import app

    client, replies, calls = gateway
    owner = {"id": "fixture-owner", "created_at": "2026-10-19T00:00:00Z"}
    balance = {"user_id": owner["id"], "credits": 10, "total_credited": 10, "total_consumed": 0,
               "free_chats_remaining": 0, "billing_mode": "credits", "transactions": []}
    replies.extend([(200, owner), (200, balance)])
    settled = []

    class PendingStore:
        def pending_workbench_usage(self, user_id):
            assert user_id == owner["id"]
            assert [c[0] for c in calls] == ["/v1/session"]
            return [{"api_key_id": 99, "request_id": "fixture-request", "model": "fixture-model"}]

    class Meter:
        def __init__(self, store, user_id, key_id):
            assert user_id == owner["id"] and key_id == 99

        def settle(self, request_id, model):
            settled.append((request_id, model))

    monkeypatch.setenv("BILLING_BACKGROUND_RECONCILIATION", str(background).lower())
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY_ID", "99")
    monkeypatch.setattr(app, "_platform_bundle_ready", lambda: True)
    monkeypatch.setattr(app, "store", PendingStore())
    monkeypatch.setattr(app, "WorkbenchMeter", Meter)
    result = client.get("/api/user/balance?user_id=untrusted", headers={"Authorization": "Bearer fixture-owner"})
    assert result.status_code == 200 and result.json() == balance
    assert settled == ([] if background else [("fixture-request", "fixture-model")])
    assert calls == [("/v1/session", {}, "Bearer fixture-owner"), ("/v1/accounts/balance", {}, "Bearer fixture-owner")]


def test_balance_fails_closed_without_legacy_read(gateway):
    client, replies, calls = gateway
    assert client.get("/api/user/balance").status_code == 401 and not calls
    replies.extend([(200, {"id": "fixture-owner"}), (401, {"detail": "fixture"})])
    result = client.get("/api/user/balance", headers={"Authorization": "Bearer expired-at-read"})
    assert result.status_code == 401
    assert [c[0] for c in calls] == ["/v1/session", "/v1/accounts/balance"]


def test_new_password_floor_does_not_lock_out_existing_accounts(gateway):
    client, replies, calls = gateway
    short = {"email": "student@example.test", "password": "1234567"}
    assert client.post("/api/auth/signup", json=short).status_code == 422
    assert client.post("/api/auth/proxy/signup", json=short).status_code == 422
    assert client.put("/api/auth/proxy/user", json=short).status_code == 422
    assert not calls
    for path, password in [("signup", "12345678"), ("login", "123456")]:
        replies.append((200, {"status": 200, "payload": {"id": "owner"}}))
        response = client.post("/api/auth/" + path, json={**short, "password": password})
        assert response.status_code == 200
        assert calls.pop()[1]["body"]["password"] == password
