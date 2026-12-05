"""The private engine derives exactly two log rows from one verified Java request outcome."""
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.app as workbench
from proposal import direct_audit_broker as audit

PATH = audit.ACCOUNT_AUDIT_PATH
SERVICE = "synthetic-engine-" + "a" * 32
WRITE = "synthetic-api-" + "b" * 32
HEADERS = {"X-Stardust-Engine": SERVICE}
TRACE = "a0" * 16
OWNER = "00000000-0000-4000-8000-000000000001"
OUTCOME = {"category": "auth", "trace_id": TRACE, "version": "abcdef0", "started_ms": 1796460372571,
           "duration_ms": 17, "http_status": 200, "interrupted": False}


@pytest.fixture
def broker(monkeypatch):
    for name, value in {"STARDUST_ENGINE_ONLY": "true", "STARDUST_CREDENTIAL_BROKER": "true",
                        "STARDUST_BUSINESS_SECRET": SERVICE, "STARDUST_BUSINESS_URL": "https://spring.invalid",
                        "SUPABASE_URL": "https://db.invalid", "SUPABASE_PUBLISHABLE_KEY": "synthetic-public",
                        "OBSERVABILITY_ENABLED": "true", "OBSERVABILITY_WRITE_KEY": WRITE,
                        "VERCEL_ENV": "production"}.items():
        monkeypatch.setenv(name, value)
    rpc = Mock(return_value={"written": 2, "unexpected_field": "synthetic-private"})
    monkeypatch.setattr(audit.obs, "rpc", rpc)
    app = FastAPI()
    audit.register_account_audit(app)
    app.add_middleware(audit.obs.ObservabilityMiddleware)
    return TestClient(app), rpc


@pytest.mark.parametrize("category,status,interrupted,event,stage,level", [
    ("auth", 200, False, "auth.operation", "response_returned", "info"),
    ("billing", 403, False, "billing.recharge", "response_returned", "warning"),
    ("billing", 503, False, "billing.recharge", "response_returned", "error"),
    ("auth", 500, True, "auth.operation", "response_interrupted", "error"),
])
def test_derived_events_have_only_fixed_fields(broker, category, status, interrupted, event, stage, level):
    web, rpc = broker
    payload = dict(OUTCOME, category=category, http_status=status, interrupted=interrupted)
    if status == 200:
        payload["owner_id"] = OWNER
    for _ in range(2):
        assert web.post(PATH, headers=HEADERS, json=payload).json() == {"written": 2}
    assert rpc.call_count == 2 and rpc.call_args_list[0] == rpc.call_args_list[1]
    key, action, args = rpc.call_args.args
    assert (key, action, set(args)) == (WRITE, "append", {"events"})
    received, finished = args["events"]
    common_fields = {"trace_id", "http_request_id", "version", "environment", "event", "event_id",
                     "occurred_at", "stage", "status", "level"}
    for row in (received, finished):
        assert row["event"] == event and row["trace_id"] == row["http_request_id"] == TRACE
        assert (row["environment"], row["version"]) == ("production", "abcdef0")
        if status == 200:
            common_fields.add("owner_id")
            assert row["owner_id"] == OWNER
    assert set(received) == common_fields
    assert set(finished) == common_fields | {"duration_ms", "http_status"}
    assert (received["stage"], received["status"], received["level"]) == ("received", "started", "info")
    assert received["event_id"] != finished["event_id"]
    assert (finished["stage"], finished["level"], finished["http_status"]) == (stage, level, status)
    assert finished["status"] == ("failed" if status >= 400 else "completed")
    assert datetime.fromisoformat(finished["occurred_at"]) - datetime.fromisoformat(received["occurred_at"]) == timedelta(milliseconds=17)


@pytest.mark.parametrize("changes", [
    {"event": "custom.event"}, {"category": "admin"}, {"action": "list"}, {"url": "https://example.invalid"},
    {"rpc": "observability_api"}, {"metadata": {"password": "private"}}, {"events": [{"event": "one"}, {"event": "two"}]},
    {"trace_id": "not-a-trace"}, {"owner_id": "private"}, {"version": "private"}, {"interrupted": 0},
    {"interrupted": True}, {"http_status": 600}, {"http_status": "200"}, {"duration_ms": -1},
    {"duration_ms": True}, {"started_ms": 10**18},
])
def test_payload_cannot_choose_event_or_call(broker, changes):
    web, rpc = broker
    response = web.post(PATH, headers=HEADERS, json={**OUTCOME, **changes})
    assert response.status_code == 422 and "private" not in response.text
    rpc.assert_not_called()


def test_accepts_only_one_small_outcome_without_query_or_bearer(broker):
    web, rpc = broker
    assert web.post(PATH, headers=HEADERS, json=[OUTCOME]).status_code == 422
    assert web.post(PATH + "?action=trace", headers=HEADERS, json=OUTCOME).status_code == 422
    assert web.post(PATH, headers=dict(HEADERS, Authorization="Bearer user"), json=OUTCOME).status_code == 422
    assert web.post(PATH, headers=HEADERS, content=b"x" * 513).status_code == 413
    assert web.get(PATH, headers=HEADERS).status_code == 405
    assert web.post(PATH + "/list", headers=HEADERS, json=OUTCOME).status_code == 404
    rpc.assert_not_called()


def test_service_identity_and_both_mode_flags_required(broker, monkeypatch):
    web, rpc = broker
    for headers in ({}, {"Authorization": "Bearer user"}, {"X-Stardust-Engine": "wrong"}):
        assert web.post(PATH, headers=headers, json=OUTCOME).status_code == 403
    for flag in ("STARDUST_ENGINE_ONLY", "STARDUST_CREDENTIAL_BROKER"):
        with monkeypatch.context() as scoped:
            scoped.setenv(flag, "false")
            assert web.post(PATH, headers=HEADERS, json=OUTCOME).status_code == 404
    rpc.assert_not_called()


def test_disabled_missing_key_partial_and_unavailable(broker, monkeypatch):
    web, rpc = broker
    monkeypatch.setenv("OBSERVABILITY_ENABLED", "false")
    assert web.post(PATH, headers=HEADERS, json=OUTCOME).json() == {"disabled": True}
    monkeypatch.setenv("OBSERVABILITY_ENABLED", "true")
    monkeypatch.delenv("OBSERVABILITY_WRITE_KEY")
    assert web.post(PATH, headers=HEADERS, json=OUTCOME).status_code == 503
    rpc.assert_not_called()
    monkeypatch.setenv("OBSERVABILITY_WRITE_KEY", WRITE)
    rpc.return_value = {"written": 1}
    assert web.post(PATH, headers=HEADERS, json=OUTCOME).status_code == 503
    rpc.side_effect = OSError("synthetic-private-upstream")
    response = web.post(PATH, headers=HEADERS, json=OUTCOME)
    assert response.status_code == 503 and "synthetic-private" not in response.text


def test_only_public_redeem_emits_http_stages():
    assert audit.obs.operation("/api/pay/redeem", "POST") == "billing.recharge"
    assert audit.obs.operation("/internal/direct/business/billing-redeem", "POST") is None
    assert audit.obs.operation(PATH, "POST") is None


def test_mounted_app_uses_service_identity_before_user_session_gate(broker, monkeypatch):
    _, rpc = broker
    monkeypatch.setattr(workbench, "CLOUD_MODE", True)
    with TestClient(workbench.app) as web:
        assert web.post(PATH, headers={"Authorization": "Bearer fixture-session"}, json=OUTCOME).status_code == 403
        assert web.post(PATH, headers=HEADERS, json=OUTCOME).json() == {"written": 2}
        assert web.get("/api/ops/logs", headers=HEADERS).status_code == 404
        monkeypatch.setenv("STARDUST_ENGINE_ONLY", "false")
        assert web.post(PATH, headers=HEADERS, json=OUTCOME).status_code == 404
    rpc.assert_called_once()
