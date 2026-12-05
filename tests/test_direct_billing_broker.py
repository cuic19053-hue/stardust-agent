"""Exercise the private aliases through the workbench's real FastAPI middleware."""
import base64
import hashlib
import hmac
import io
import json
import socket
import time

import pytest
from fastapi.testclient import TestClient

import server.app as workbench
from proposal import billing_diagnostics, billing_reconcile, cloud_business, direct_billing_broker, supabase_store

PREFIX = "/internal/direct/business/billing-"
ENGINE = {"X-Stardust-Engine": "e" * 64}
USER = {"Authorization": "Bearer fixture-session"}
OWNER = "01908aa1-62b6-4890-bdc3-572339f41fc1"


@pytest.fixture
def site(monkeypatch):
    for name, value in {
        "STARDUST_CREDENTIAL_BROKER": "true", "STARDUST_ENGINE_ONLY": "true",
        "STARDUST_BUSINESS_SECRET": ENGINE["X-Stardust-Engine"], "STARDUST_BUSINESS_URL": "https://java.invalid",
        "SUPABASE_URL": "https://db.invalid", "SUPABASE_PUBLISHABLE_KEY": "public-fixture",
        "ADMIN_DASHBOARD_TOKEN": "dashboard-fixture", "BILLING_DIAGNOSTIC_TOKEN": "billing-fixture",
        "SUB2_PAYMENT_WEBHOOK_SECRET": "payment-fixture", "WORKBENCH_BACKEND_SECRET": "backend-fixture",
        "WOPALLY_SERVICE_ACCESS_TOKEN": "provider-fixture", "WORKBENCH_CARD_REDEMPTION_APPROVED": "true",
        "WORKBENCH_CARD_REDEMPTION_PAUSED": "false", "WOPALLY_REDEEM_API_VERIFIED": "true",
        "WORKBENCH_REDEEM_ENCRYPTION_KEY": base64.urlsafe_b64encode(b"x" * 32).decode(),
        "WOPALLY_CARD_SHOP_URL": "https://shop.invalid", "WOPALLY_ALLOWED_CARD_VALUES_CNY": "5",
        "WOPALLY_CARD_REDEEM_PATH": "/redeem", "WOPALLY_CARD_REDEEM_HISTORY_PATH": "/history",
        "WOPALLY_WORKBENCH_API_KEY_ID": "17", "WOPALLY_WORKBENCH_API_KEY": "model-fixture",
        "WOPALLY_SERVICE_USER_ID": "91", "WOPALLY_MODEL_BASE_URL": "https://model.invalid",
        "WORKBENCH_VOUCHERS_APPROVED": "true", "WORKBENCH_VOUCHERS_PAUSED": "false",
        "WORKBENCH_MODEL_BUNDLE_READY": "true", "WORKBENCH_MODEL_BUNDLE_PAUSED": "false",
        "WORKBENCH_SHOW_SHOP_LINK": "true",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(workbench, "CLOUD_MODE", True)
    store = object.__new__(supabase_store.SupabaseStore)
    store.project_url, store.publishable_key = "https://db.invalid", "public-fixture"
    store.backend_secret, store.service_role_key = "backend-fixture", "role-fixture"
    monkeypatch.setattr(workbench, "store", store)

    async def session(path, payload, *, token):
        assert path == "/v1/session"
        if token != "fixture-session":
            raise cloud_business.CloudBusinessError(401)
        return {"id": OWNER}

    monkeypatch.setattr(cloud_business, "async_call", session)
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("unexpected network call"))
    with TestClient(workbench.app) as client:
        yield client


def test_mode_service_and_user_boundaries(site, monkeypatch):
    path = PREFIX + "redeem"
    for headers, status in [(USER, 403), (ENGINE, 401), ({**ENGINE, "Authorization": "Bearer wrong"}, 401)]:
        assert site.post(path, headers=headers, json={"code": "fixture-card"}).status_code == status
    assert site.post(PREFIX + "rpc", headers={**ENGINE, **USER}, json={"action": "grant"}).status_code == 404
    assert site.get(PREFIX + "redeem", headers={**ENGINE, **USER}).status_code == 404
    assert site.get(PREFIX + "balance?url=https://elsewhere.invalid", headers={**ENGINE, **USER}).status_code == 422
    assert site.post("/api/pay/redeem", headers={**ENGINE, **USER}, json={"code": "fixture-card"}).status_code == 404
    monkeypatch.setenv("STARDUST_CREDENTIAL_BROKER", "false")
    assert site.post(path, headers={**ENGINE, **USER}, json={"code": "fixture-card"}).status_code == 404


@pytest.mark.parametrize(("verb", "operation", "body"), [
    ("GET", "profit-summary", None), ("GET", "usage-details", None), ("GET", "provider-health", None),
    ("POST", "provider-usage", {"request_id": "0" * 32}), ("POST", "configure-reconcile", {}),
    ("POST", "reconcile", {}),
])
def test_user_jwt_does_not_authorize_management(site, verb, operation, body):
    response = site.request(verb, PREFIX + operation, headers={**ENGINE, **USER}, json=body)
    assert response.status_code == 403


def test_redeem_recovers_pending_intent_with_users_scoped_ledger(site, monkeypatch):
    calls = []

    def database(request, **_):
        operation = request.full_url.rsplit("/", 1)[1]
        args = json.loads(request.data)
        calls.append(operation)
        assert request.get_header("Authorization") == USER["Authorization"]
        assert args["p_user_id"] == OWNER and args["p_server_secret"] == "backend-fixture"
        assert operation in {"workbench_backend_begin_card_redemption", "workbench_backend_get_intent"}
        # Even within the authenticated redemption handler, an unrelated command is denied.
        with pytest.raises(PermissionError):
            workbench.store._service_rpc("workbench_grant_payment_credits", {})
        with pytest.raises(PermissionError):
            workbench.store._service_rpc("workbench_get_intent", {"p_user_id": "other"})
        row = ({"intent_id": "old-intent", "status": "pending", "duplicate": True}
               if operation.endswith("begin_card_redemption") else {"status": "pending"})
        return io.BytesIO(json.dumps(row).encode())

    monkeypatch.setattr(supabase_store, "supabase_urlopen", database)
    assert site.post(PREFIX + "redeem", headers={**ENGINE, **USER},
                     json={"code": "CaseSensitiveCard", "p_user_id": "other"}).status_code == 422
    response = site.post(PREFIX + "redeem", headers={**ENGINE, **USER}, json={"code": "CaseSensitiveCard"})
    assert response.status_code == 202
    assert response.json()["reference"] == "old-intent"
    assert calls == ["workbench_backend_begin_card_redemption", "workbench_backend_get_intent"]
    with pytest.raises(PermissionError):
        workbench.store._service_rpc("workbench_begin_card_redemption", {})


def test_exact_signed_payment_is_the_only_grant_route(site, monkeypatch):
    body = ('{ "status":"paid", "workbench_user_id":"' + OWNER + '", "amount_cny":1, "event_id":"fixture-order" }').encode()
    signature = hmac.digest(b"payment-fixture", body, "sha256").hex()

    def database(request, **_):
        assert request.full_url.endswith("/rpc/workbench_grant_payment_credits")
        assert json.loads(request.data) == {"p_user_id": OWNER, "p_event_id": "fixture-order", "p_amount_micro_cny": 1000000}
        with pytest.raises(PermissionError):
            workbench.store._service_rpc("workbench_begin_card_redemption", {})
        return io.BytesIO(b'{"credited_micro_cny":1000000,"balance_micro_cny":1000000,"duplicate":true}')

    monkeypatch.setattr(supabase_store, "supabase_urlopen", database)
    headers = {**ENGINE, "Content-Type": "application/json", "X-Sub2-Payment-Signature": signature}
    assert site.post(PREFIX + "payment-notify", headers=headers, content=body + b" ").status_code == 401
    response = site.post(PREFIX + "payment-notify", headers=headers, content=body)
    assert response.status_code == 200 and response.json()["duplicate"] is True
    with pytest.raises(PermissionError):
        workbench.store._service_rpc("workbench_grant_payment_credits", {})


def test_reconcile_reuses_signed_tick_replay_fence(site, monkeypatch):
    tick = int(time.time()) // 60 * 60
    signature = hmac.new(b"billing-fixture", f"stardust-billing-tick:{tick}".encode(), hashlib.sha256).hexdigest()
    seen = []

    def worker(store, action, args):
        assert action == "scheduler_tick" and args == {"timestamp": tick}
        seen.append(tick)
        return {"status": "duplicate"}

    monkeypatch.setattr(billing_reconcile, "worker_rpc", worker)
    headers = {**ENGINE, "X-Billing-Scheduler-Timestamp": str(tick), "X-Billing-Scheduler-Signature": signature}
    assert site.post(PREFIX + "reconcile", headers={**headers, "X-Billing-Scheduler-Signature": "0"*64}).status_code == 403
    response = site.post(PREFIX + "reconcile", headers=headers)
    assert response.status_code == 200
    assert response.json() == {"status": "idle", "processed": 0, "alert_count": 0} and seen == [tick]


def test_provider_inspection_uses_operator_header_and_server_key_id(site, monkeypatch):
    calls = []

    def inspect(request_id, api_key_id):
        calls.append((request_id, api_key_id))
        return {"status": "receipt_not_found"}

    monkeypatch.setattr(billing_diagnostics, "inspect_receipt", inspect)
    headers = {**ENGINE, "X-Billing-Probe-Token": "billing-fixture"}
    body = {"request_id": "0" * 32}
    assert site.post(PREFIX + "provider-usage", headers=headers, json={**body, "api_key_id": 999}).status_code == 422
    response = site.post(PREFIX + "provider-usage", headers=headers, json=body)
    assert response.status_code == 200 and response.json()["status"] == "receipt_not_found"
    assert calls == [(body["request_id"], 17)]


def test_configure_reuses_existing_scheduler_with_operator_token(site, monkeypatch):
    calls = []

    def database(request, **_):
        calls.append(request.full_url)
        assert json.loads(request.data) == {"p_backend_secret": "backend-fixture", "p_worker_secret": "billing-fixture"}
        return io.BytesIO(b'{"status":"configured","job_id":42}')

    monkeypatch.setattr(billing_reconcile, "supabase_urlopen", database)
    response = site.post(PREFIX + "configure-reconcile", headers={**ENGINE, "X-Billing-Probe-Token": "billing-fixture"})
    assert response.status_code == 200 and response.json()["job_id"] == 42
    assert calls == ["https://db.invalid/rest/v1/rpc/billing_reconciliation_scheduler"]


def test_capabilities_use_the_original_readiness_checks(site, monkeypatch):
    config = direct_billing_broker.billing_capabilities(workbench.app_config())
    assert config == {"preset_enabled": True, "card_redemption_enabled": True,
                      "voucher_redemption_enabled": True, "card_shop_url": "https://shop.invalid"}
    response = site.post("/internal/direct/engine-capabilities", headers=ENGINE)
    assert response.status_code == 200 and {k: response.json()[k] for k in config} == config
    assert "backend-fixture" not in response.text and "provider-fixture" not in response.text
    monkeypatch.setenv("WORKBENCH_MODEL_BUNDLE_PAUSED", "true")
    config = direct_billing_broker.billing_capabilities(workbench.app_config())
    assert config["card_redemption_enabled"] and not config["voucher_redemption_enabled"] and not config["preset_enabled"]
