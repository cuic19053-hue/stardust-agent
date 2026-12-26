import io
import json
import sys
import urllib.parse
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import app
from proposal.agent import OllamaAgent
from proposal.storage import Store
from proposal.tools import ProposalTools


JOB_ID = "a" * 32
LEASE = "b" * 32
PROJECT_ID = "c" * 32
OWNER_ID = "11111111-1111-4111-8111-111111111111"
WORKER_SECRET = "w" * 64


@pytest.fixture
def api(monkeypatch, tmp_path):
    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "true")
    monkeypatch.setenv("MATERIAL_WORKER_READY", "true")
    monkeypatch.setattr(app, "CLOUD_MODE", False)
    store = Store(tmp_path)
    tools = ProposalTools(store)
    monkeypatch.setattr(app, "store", store)
    monkeypatch.setattr(app, "tools", tools)
    monkeypatch.setattr(app, "agent", OllamaAgent(store, tools))
    project = store.create_project(title="worker proxy test")
    with TestClient(app.app) as client:
        yield client, store, project


def setup_proxy(monkeypatch, context):
    calls = []

    class FakeBridge:
        def __init__(self, secret, job_id, lease):
            assert secret == WORKER_SECRET
            assert job_id == JOB_ID
            assert lease == LEASE

        def context(self):
            return context

        def worker_rpc(self, action, **args):
            calls.append((action, args))
            return {"status": action}

        def authorize_byok(self, call_id, operation):
            calls.append(("authorize_byok", {"call_id": call_id, "operation": operation}))
            return {"ok": True}

        def record_model_interaction(self, request_id, model, input_text, output_text, status, error_code):
            calls.append(("record_model_interaction", {
                "request_id": request_id,
                "model": model,
                "input_text": input_text,
                "output_text": output_text,
                "status": status,
                "error_code": error_code,
            }))
            return {"ok": True}
    monkeypatch.setattr(app, "CLOUD_MODE", True)
    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "true")
    monkeypatch.setenv("MATERIAL_WORKER_READY", "true")
    monkeypatch.setenv("MATERIAL_PLATFORM_JOBS_READY", "true")
    monkeypatch.setattr(app, "MaterialWorkerBridge", FakeBridge)
    return calls


def auth_headers():
    return {"Authorization": f"Bearer {WORKER_SECRET}"}


@pytest.mark.parametrize(("status", "expected"), [(503, ["reserve"]), (401, ["reserve", "refund"])])
def test_gateway_failure_does_not_invent_a_refund(api, monkeypatch, status, expected):
    client, _, _ = api
    calls = setup_proxy(monkeypatch, {
        "id": JOB_ID, "project_id": PROJECT_ID, "owner_id": OWNER_ID,
        "kind": "section", "payload": {"paid": True, "platform": True},
    })
    monkeypatch.setattr(app, "_platform_bundle_ready", lambda **_: True)
    monkeypatch.setenv("WOPALLY_MODEL_BASE_URL", "https://api.wopally.cn/v1")
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY", "test-only-provider-key")
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY_ID", "17")

    def failure(request, **_kwargs):
        raise urllib.error.HTTPError(request.full_url, status, "failed", {}, io.BytesIO(b""))

    monkeypatch.setattr(app, "wopally_urlopen", failure)
    response = client.post("/api/material/internal/model", headers=auth_headers(), json={
        "job_id": JOB_ID, "lease": LEASE, "request_body": {"messages": [], "stream": False},
    })
    assert response.status_code == 502
    assert [action for action, _ in calls if action in {"reserve", "refund"}] == expected
    statuses = [args['status'] for action, args in calls if action == 'record_model_interaction']
    assert statuses == ['started', 'failed' if status == 401 else 'unknown']


def test_internal_proxy_rejects_missing_capability(api, monkeypatch):
    client, _, _ = api
    monkeypatch.setattr(app, "CLOUD_MODE", True)
    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "true")
    monkeypatch.setenv("MATERIAL_WORKER_READY", "true")
    response = client.post("/api/material/internal/model", json={
        "job_id": JOB_ID, "lease": LEASE, "request_body": {"messages": []},
    })
    assert response.status_code == 401


def test_internal_proxy_is_closed_while_feature_flags_are_off(api, monkeypatch):
    client, _, _ = api
    monkeypatch.setattr(app, "CLOUD_MODE", True)
    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "false")
    monkeypatch.setenv("MATERIAL_WORKER_READY", "false")
    response = client.post("/api/material/internal/model", json={
        "job_id": JOB_ID, "lease": LEASE, "request_body": {"messages": []},
    }, headers=auth_headers())
    assert response.status_code == 503


@pytest.mark.parametrize("model", ["deepseek-v4-flash", "deepseek-v4.1-flash"])
def test_platform_model_proxy_preserves_confirmation_metering_and_no_secret_echo(api, monkeypatch, model):
    client, _, _ = api
    context = {
        "id": JOB_ID,
        "project_id": PROJECT_ID,
        "owner_id": OWNER_ID,
        "kind": "section",
        "payload": {"paid": True, "platform": True, "config": {"provider": "preset"}},
    }
    calls = setup_proxy(monkeypatch, context)
    monkeypatch.setattr(app, "_platform_bundle_ready", lambda **_: True)
    monkeypatch.setenv("WOPALLY_MODEL_BASE_URL", "https://api.wopally.cn/v1")
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY", "test-only-provider-key")
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY_ID", "17")
    monkeypatch.setenv("WORKBENCH_TEXT_MODEL", model)
    upstream_requests = []

    def fake_open(request, timeout=45):
        upstream_requests.append(request)
        response = io.BytesIO(json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "已生成 sk-test1234567890123456"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }).encode())
        response.status = 200
        response.headers = {}
        return response

    monkeypatch.setattr(app, "wopally_urlopen", fake_open)
    response = client.post("/api/material/internal/model", headers=auth_headers(), json={
        "job_id": JOB_ID,
        "lease": LEASE,
        "request_body": {
            "model": "deepseek-v4-flash",
            "messages": [{"role": "user", "content": "请写项目方法"}],
            "stream": False,
        },
    })
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "已生成 sk-test1234567890123456"
    request_id = response.headers["x-material-usage-request-id"]
    assert response.headers["x-material-usage-model"] == model
    assert request_id.startswith("o2x1_")
    assert upstream_requests[0].full_url == "https://api.wopally.cn/v1/chat/completions"
    assert upstream_requests[0].get_header("User-agent") == f"StardustWorkbench/{request_id}"
    assert json.loads(upstream_requests[0].data)["max_tokens"] == 2048
    assert json.loads(upstream_requests[0].data)["model"] == model
    assert calls[0][0] == "reserve"
    records = [args for action, args in calls if action == 'record_model_interaction']
    assert [record['status'] for record in records] == ['started', 'completed']
    assert records[-1]['output_text'] == '已生成 [REDACTED]'
    assert "test-only-provider-key" not in response.text


@pytest.mark.parametrize('body', [{'choices': [{'message': {'content': ''}}]}, []])
def test_empty_or_malformed_provider_response_records_failure(api, monkeypatch, body):
    client, _, _ = api
    calls = setup_proxy(monkeypatch, {
        'id': JOB_ID, 'project_id': PROJECT_ID, 'owner_id': OWNER_ID,
        'kind': 'outline', 'payload': {'paid': True, 'platform': True},
    })
    monkeypatch.setattr(app, '_platform_bundle_ready', lambda **_: True)
    monkeypatch.setenv('WOPALLY_MODEL_BASE_URL', 'https://api.wopally.cn/v1')
    monkeypatch.setenv('WOPALLY_WORKBENCH_API_KEY', 'test-only-provider-key')
    monkeypatch.setenv('WOPALLY_WORKBENCH_API_KEY_ID', '17')
    monkeypatch.setattr(app, 'wopally_urlopen', lambda *a, **kw: io.BytesIO(json.dumps(body).encode()))
    response = client.post('/api/material/internal/model', headers=auth_headers(), json={
        'job_id': JOB_ID, 'lease': LEASE, 'request_body': {'messages': [], 'stream': False},
    })
    assert response.status_code == 502
    assert [action for action, _ in calls if action != 'record_model_interaction'] == ['reserve']
    records = [args for action, args in calls if action == 'record_model_interaction']
    assert records[-1]['status'] == 'failed' and records[-1]['error_code'] == 'MODEL_EMPTY_RESULT'


def test_model_timeout_records_unknown_and_preserves_reservation(api, monkeypatch):
    client, _, _ = api
    calls = setup_proxy(monkeypatch, {
        'id': JOB_ID, 'project_id': PROJECT_ID, 'owner_id': OWNER_ID,
        'kind': 'outline', 'payload': {'paid': True, 'platform': True},
    })
    monkeypatch.setattr(app, '_platform_bundle_ready', lambda **_: True)
    monkeypatch.setenv('WOPALLY_MODEL_BASE_URL', 'https://api.wopally.cn/v1')
    monkeypatch.setenv('WOPALLY_WORKBENCH_API_KEY', 'test-only-provider-key')
    monkeypatch.setenv('WOPALLY_WORKBENCH_API_KEY_ID', '17')
    def timeout(*args, **kwargs):
        raise TimeoutError('response not received')
    monkeypatch.setattr(app, 'wopally_urlopen', timeout)
    response = client.post('/api/material/internal/model', headers=auth_headers(), json={
        'job_id': JOB_ID, 'lease': LEASE, 'request_body': {'messages': [], 'stream': False},
    })
    assert response.status_code == 502
    assert 'refund' not in [action for action, _ in calls]
    records = [args for action, args in calls if action == 'record_model_interaction']
    assert records[-1]['status'] == 'unknown'


def test_successful_model_result_survives_terminal_record_failure(api, monkeypatch):
    client, _, _ = api
    calls = setup_proxy(monkeypatch, {
        'id': JOB_ID, 'project_id': PROJECT_ID, 'owner_id': OWNER_ID,
        'kind': 'outline', 'payload': {'paid': True, 'platform': True},
    })
    from proposal.material_worker_proxy import MaterialWorkerBridgeError
    original = app.MaterialWorkerBridge.record_model_interaction
    def fail_terminal(self, request_id, model, input_text, output_text, status, error_code):
        if status == 'completed':
            raise MaterialWorkerBridgeError('interaction unavailable')
        return original(self, request_id, model, input_text, output_text, status, error_code)
    monkeypatch.setattr(app.MaterialWorkerBridge, 'record_model_interaction', fail_terminal)
    monkeypatch.setattr(app, '_platform_bundle_ready', lambda **_: True)
    monkeypatch.setenv('WOPALLY_MODEL_BASE_URL', 'https://api.wopally.cn/v1')
    monkeypatch.setenv('WOPALLY_WORKBENCH_API_KEY', 'test-only-provider-key')
    monkeypatch.setenv('WOPALLY_WORKBENCH_API_KEY_ID', '17')
    response_body = {'choices': [{'message': {'content': '有效结果'}}]}
    monkeypatch.setattr(app, 'wopally_urlopen', lambda *a, **kw: io.BytesIO(json.dumps(response_body).encode()))
    response = client.post('/api/material/internal/model', headers=auth_headers(), json={
        'job_id': JOB_ID, 'lease': LEASE, 'request_body': {'messages': [], 'stream': False},
    })
    assert response.status_code == 200 and response.json() == response_body
    assert 'refund' not in [action for action, _ in calls]


def test_model_interaction_failure_refunds_before_any_provider_request(api, monkeypatch):
    client, _, _ = api
    context = {"id": JOB_ID, "project_id": PROJECT_ID, "owner_id": OWNER_ID,
               "kind": "outline", "payload": {"paid": True, "platform": True}}
    calls = setup_proxy(monkeypatch, context)
    from proposal.material_worker_proxy import MaterialWorkerBridgeError
    def unavailable(*args, **kwargs):
        raise MaterialWorkerBridgeError("worker bridge unavailable")
    monkeypatch.setattr(app.MaterialWorkerBridge, 'record_model_interaction', unavailable)
    monkeypatch.setattr(app, '_platform_bundle_ready', lambda **_: True)
    monkeypatch.setenv('WOPALLY_MODEL_BASE_URL', 'https://api.wopally.cn/v1')
    monkeypatch.setenv('WOPALLY_WORKBENCH_API_KEY', 'test-only-provider-key')
    monkeypatch.setenv('WOPALLY_WORKBENCH_API_KEY_ID', '17')
    upstream = []
    monkeypatch.setattr(app, 'wopally_urlopen', lambda *a, **kw: upstream.append(True))
    response = client.post('/api/material/internal/model', headers=auth_headers(), json={
        'job_id': JOB_ID, 'lease': LEASE, 'request_body': {'messages': [], 'stream': False},
    })
    assert response.status_code == 409
    assert [action for action, _ in calls] == ['reserve', 'refund']
    assert not upstream


def test_platform_proxy_does_not_reserve_or_call_when_billing_is_not_ready(api, monkeypatch):
    client, _, _ = api
    calls = setup_proxy(monkeypatch, {
        "id": JOB_ID, "project_id": PROJECT_ID, "owner_id": OWNER_ID,
        "kind": "section", "payload": {"paid": True, "platform": True},
    })
    monkeypatch.delenv("MATERIAL_PLATFORM_JOBS_READY", raising=False)
    response = client.post("/api/material/internal/model", headers=auth_headers(), json={
        "job_id": JOB_ID, "lease": LEASE, "request_body": {"messages": []},
    })
    assert response.status_code == 503 and "账务" in response.json()["detail"]
    assert not calls


def test_platform_image_proxy_does_not_reserve_when_billing_is_not_ready(api, monkeypatch):
    client, _, _ = api
    image_path = f"{OWNER_ID}/{PROJECT_ID}/_material/{JOB_ID}-image.png"
    context = {"id": JOB_ID, "project_id": PROJECT_ID, "owner_id": OWNER_ID, "kind": "figure",
               "payload": {"paid": True, "platform": True,
                   "spec": {"id": "scene", "section_id": "method", "title": "示意",
                            "renderer": "gpt", "prompt": "无字抽象场景"},
                   "image_path": image_path,
                   "image_upload_url": f"https://storage.example.supabase.co/storage/v1/object/upload/sign/stardust-project-files/{image_path}?token=upload",
                   "image_download_url": f"https://storage.example.supabase.co/storage/v1/object/sign/stardust-project-files/{image_path}?token=download"}}
    calls = setup_proxy(monkeypatch, context)
    monkeypatch.setattr(app, "SUPABASE_URL", "https://storage.example.supabase.co")
    monkeypatch.delenv("MATERIAL_PLATFORM_JOBS_READY", raising=False)
    response = client.post("/api/material/internal/image", headers=auth_headers(), json={
        "job_id": JOB_ID, "lease": LEASE, "prompt": "无字背景图",
    })
    assert response.status_code == 503 and "账务" in response.json()["detail"]
    assert not calls


def test_byok_model_proxy_decrypts_only_inside_vercel(api, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_REVIEW_FALLBACK_KEY", "test-official")
    client, _, _ = api
    context = {
        "id": JOB_ID,
        "project_id": PROJECT_ID,
        "owner_id": OWNER_ID,
        "kind": "section",
        "payload": {
            "paid": True, "platform": False, "config_ciphertext": "opaque-ciphertext",
        },
    }
    calls = setup_proxy(monkeypatch, context)
    monkeypatch.setattr(app, "decrypt_config", lambda owner, cipher: {
        "provider": "openai_compatible", "model": "student-model",
        "base_url": "https://models.example/v1", "api_key": "private-user-key",
    })
    monkeypatch.setattr(app, "_agent_for_config", lambda cfg, **_: SimpleNamespace(
        model=cfg.model, base_url=cfg.base_url, api_key=cfg.api_key,
    ))
    upstream_requests = []

    def fake_open(request, timeout=45):
        upstream_requests.append(request)
        response = io.BytesIO(json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "BYOK 完成"}}],
        }).encode())
        response.status = 200
        response.headers = {}
        return response

    monkeypatch.setattr(app, "safe_urlopen", fake_open)
    response = client.post("/api/material/internal/model", headers=auth_headers(), json={
        "job_id": JOB_ID,
        "lease": LEASE,
        "request_body": {
            "model": "worker-proxy",
            "messages": [{"role": "user", "content": "写摘要"}],
            "stream": False,
        },
    })
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "BYOK 完成"
    assert response.headers.get("x-material-usage-request-id") is None
    assert upstream_requests[0].full_url == "https://models.example/v1/chat/completions"
    assert upstream_requests[0].get_header("Authorization") == "Bearer private-user-key"
    assert calls[0][0] == "authorize_byok"
    assert calls[0][1]["operation"] == "text"


def test_platform_image_proxy_uploads_using_job_scoped_signed_url(api, monkeypatch):
    client, _, _ = api
    image_path = f"{OWNER_ID}/{PROJECT_ID}/_material/{JOB_ID}-image.png"
    context = {
        "id": JOB_ID,
        "project_id": PROJECT_ID,
        "owner_id": OWNER_ID,
        "kind": "figure",
        "payload": {
            "paid": True,
            "platform": True,
            "spec": {
                "id": "scene", "section_id": "method", "title": "示意",
                "renderer": "gpt", "prompt": "无字抽象场景",
            },
            "image_path": image_path,
            "image_upload_url": f"https://storage.example.supabase.co/storage/v1/object/upload/sign/stardust-project-files/{image_path}?token=upload",
            "image_download_url": f"https://storage.example.supabase.co/storage/v1/object/sign/stardust-project-files/{image_path}?token=download",
        },
    }
    calls = setup_proxy(monkeypatch, context)
    monkeypatch.setattr(app, "SUPABASE_URL", "https://storage.example.supabase.co")
    monkeypatch.setattr(app, "_platform_bundle_ready", lambda **_: True)
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY_ID", "17")
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY", "fixture-image-key")
    monkeypatch.setattr(app, "generate_image_deferred", lambda prompt, meter, **_: (
        b"\x89PNG\r\n\x1a\n" + b"generated-image",
        meter.reserve("gpt-image-2", 2_000_000),
    ))
    upload_calls = []

    def fake_upload(request, timeout=20):
        upload_calls.append((request.full_url, request.data, request.get_method()))
        response = io.BytesIO(b"")
        response.status = 200
        response.headers = {}
        return response

    monkeypatch.setattr("proposal.supabase_http.supabase_urlopen", fake_upload)
    response = client.post("/api/material/internal/image", headers=auth_headers(), json={
        "job_id": JOB_ID, "lease": LEASE, "prompt": "无字背景图",
    })
    assert response.status_code == 200, response.text
    assert response.json()["download_url"] == context["payload"]["image_download_url"]
    assert response.json()["request_id"].startswith("o2x1_")
    assert upload_calls and upload_calls[0][2] == "PUT"
    assert image_path in urllib.parse.unquote(urllib.parse.urlsplit(upload_calls[0][0]).path)
    assert calls[0][0] == "reserve"


@pytest.mark.parametrize(("fault", "expected_keys", "status"), [
    ("success", [17], 200), ("confirmed", [17, 23], 200), ("unconfirmed", [17], 502),
    ("standby_timeout", [17, 23], 502), ("refund_pending", [17], 502),
    ("backup_rejected", [17, 23], 502), ("draft", [17], 502),
])
def test_review_routes_once_after_confirmed_refund(api, monkeypatch, fault, expected_keys, status):
    from proposal.workflow import CRITIC_SYSTEM_PROMPT, CriticResponse
    client, _, _ = api
    calls = setup_proxy(monkeypatch, {"id": JOB_ID, "project_id": PROJECT_ID, "owner_id": OWNER_ID,
                                     "kind": "section", "payload": {"paid": True, "platform": True}})
    monkeypatch.setattr(app, "_platform_bundle_ready", lambda **kw: True)
    for k, v in {"WOPALLY_MODEL_BASE_URL": "https://api.wopally.cn/v1",
                 "WOPALLY_WORKBENCH_API_KEY": "primary", "WOPALLY_WORKBENCH_API_KEY_ID": "17",
                 "WOPALLY_REVIEW_STANDBY_KEY": "backup", "WOPALLY_REVIEW_STANDBY_KEY_ID": "23"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(app.review_standby, "confirmed_routing_rejection", lambda *_: fault != "unconfirmed")
    def refund(self, request_id, reason):
        self.bridge.worker_rpc("refund", request_id=request_id)
        return {"status": "pending" if fault == "refund_pending" else "refunded"}
    monkeypatch.setattr(app.MaterialWorkerMeterStore, "refund_workbench_usage", refund)
    sent = []
    def send(req, **kw):
        auth = req.get_header("Authorization")
        sent.append(auth)
        if (auth == "Bearer primary" and fault != "success") or fault == "backup_rejected":
            raise urllib.error.HTTPError(req.full_url, 503, "unavailable", {}, io.BytesIO())
        if fault == "standby_timeout":
            raise TimeoutError()
        return io.BytesIO(b'{"choices":[{"message":{"content":"review"}}]}')
    monkeypatch.setattr(app, "wopally_urlopen", send)
    body = {"messages": [{"role": "system", "content": CRITIC_SYSTEM_PROMPT}, {"role": "user", "content": "test"}],
            "response_format": {"type": "json_schema", "json_schema": {
                "strict": True, "name": "structured_response", "schema": CriticResponse.model_json_schema()}}}
    if fault == "draft":
        body.pop("response_format")
    result = client.post("/api/material/internal/model", headers=auth_headers(), json={
        "job_id": JOB_ID, "lease": LEASE, "request_body": body})
    assert result.status_code == status
    reserves = [d for action, d in calls if action == "reserve"]
    assert [r["api_key_id"] for r in reserves] == expected_keys
    assert sent == ["Bearer primary", "Bearer backup"][:len(expected_keys)]
    if len(reserves) == 2:
        assert reserves[0]["request_id"] != reserves[1]["request_id"]
        assert [d["request_id"] for a, d in calls if a == "refund"] == [reserves[0]["request_id"]]
    if status == 200:
        assert result.headers["x-material-usage-request-id"] == reserves[-1]["request_id"]


@pytest.mark.parametrize("change", [{}, {"upstream_status_code": 503}, {"category": "upstream"},
    {"user_agent": "other"}, {"model": "another-model"}, {"error_body": "{}"}, {"id": 999}])
def test_review_requires_exact_gateway_error_record(monkeypatch, change):
    marker = "StardustWorkbench/test"
    row = dict(user_agent=marker, id=1, model="deepseek-v4-flash", stream=False, category="service_unavailable",
               inbound_endpoint="/v1/chat/completions", status_code=503,
               error_body=json.dumps({"error": {"type": "api_error", "message": "Service temporarily unavailable"}}))
    def read(self, path):
        if "?" in path:
            assert "api_key_id=17" in path
            return {"items": [row]}
        assert path.endswith("/1")
        return {**row, **change}
    monkeypatch.setattr(app.review_standby.WopallyClient, "_request", read)
    assert app.review_standby.confirmed_routing_rejection("test", 17, row["model"]) is (not change)


@pytest.mark.parametrize(("gateway_status", "kind", "critic"), [
    (429, "section", True), (429, "outline", False), (503, "section", True), (502, "section", False),
    ("read_timeout", "outline", False), (504, "plan", False),
])
def test_worker_fallback_requires_definite_primary_rejection(api, monkeypatch, gateway_status, kind, critic):
    from datetime import datetime, timezone
    from proposal.openai_adapter import build_request
    from proposal.workflow import AgenticWorkflowEngine, CriticResponse, ProjectBlackboard

    client, _, _ = api
    calls = []
    context = {
        "id": JOB_ID, "project_id": PROJECT_ID, "owner_id": OWNER_ID,
        "kind": kind, "payload": {"paid": True, "platform": True},
    }
    monkeypatch.setattr(app, "CLOUD_MODE", True)
    monkeypatch.setenv("MATERIAL_PLATFORM_JOBS_READY", "true")
    monkeypatch.setenv("STARDUST_BUSINESS_URL", "https://business.invalid")
    monkeypatch.setenv("STARDUST_BUSINESS_SECRET", "fixture-business-secret-for-worker-proof")
    monkeypatch.setenv("SUPABASE_URL", "https://ledger.invalid")
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "fixture-public")
    monkeypatch.setenv("WORKBENCH_BACKEND_SECRET", "fixture-backend")
    monkeypatch.setattr(app, "_platform_bundle_ready", lambda **kw: True)
    monkeypatch.setenv("WOPALLY_MODEL_BASE_URL", "https://api.wopally.cn/v1")
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY", "relay-test")
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY_ID", "17")
    monkeypatch.setenv("DEEPSEEK_REVIEW_FALLBACK_KEY", "official-test")
    monkeypatch.setattr(app.review_standby, "confirmed_routing_rejection",
                        lambda *_: pytest.fail("Known overload should not depend on asynchronous logs"))

    def gateway(req, **kwargs):
        assert req.get_header("Authorization") == "Bearer relay-test"
        calls.append(("primary", {"marker": req.get_header("User-agent")}))
        if gateway_status == "read_timeout":
            class Stalled(io.BytesIO):
                def read(self, *args):
                    raise TimeoutError()
            return Stalled()
        error = b'{"error":{"message":"Service temporarily unavailable","type":"api_error"}}'
        raise urllib.error.HTTPError(req.full_url, gateway_status, "busy", {}, io.BytesIO(error))

    def java(path, data, *, token):
        assert token == WORKER_SECRET and data["id"] == JOB_ID and data["lease"] == LEASE
        action = path.removeprefix("/v1/worker/")
        calls.append((action, data))
        if action == "context":
            return context
        if action == "interaction":
            return {"ok": True}
        assert data["proof"]
        if action == "switch":
            assert data["api_key_id"] == 17
            return True
        return {"status": {"reserve": "reserved", "settle": "settled"}[action]}

    def capture(req, *, timeout):
        assert req.full_url == "https://ledger.invalid/rest/v1/rpc/workbench_capture_direct_receipt"
        assert req.get_header("Authorization") == "Bearer fixture-public"
        data = json.loads(req.data)
        calls.append(("capture", data))
        return io.BytesIO(b'"saved"')

    def official(req, timeout):
        calls.append(("official", {}))
        assert gateway_status == 429
        assert req.full_url == "https://api.deepseek.com/chat/completions"
        assert req.get_header("Authorization") == "Bearer official-test"
        body = json.loads(req.data)
        assert body["model"] == "deepseek-flash"
        if critic:
            assert body["response_format"] == {"type": "json_object"}
            assert "JSON Schema" in body["messages"][0]["content"]
        else:
            assert "response_format" not in body and body["messages"][0]["content"] == "起草测试材料"
        assert 0 < timeout <= 45
        return io.BytesIO(json.dumps({
            "id": "test-receipt", "model": "deepseek-flash",
            "created": int(datetime(2026, 12, 2, 8, tzinfo=timezone.utc).timestamp()),
            "usage": {"prompt_cache_hit_tokens": 100, "prompt_cache_miss_tokens": 200,
                      "prompt_tokens": 300, "completion_tokens": 10, "total_tokens": 310},
            "choices": [{"message": {"content": '{"review":"fixture"}'}}],
        }).encode())

    monkeypatch.setattr(app, "wopally_urlopen", gateway)
    monkeypatch.setattr(app.cloud_business, "call", java)
    monkeypatch.setattr("proposal.direct_receipt_recovery.supabase_urlopen", capture)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: SimpleNamespace(open=official))
    messages = AgenticWorkflowEngine(lambda *_: "")._build_critic_prompt(
        "研究方法", "核实计划和证据", "计划匿名计数。", {}, ProjectBlackboard(project_name="测试"))
    body = build_request({"messages": messages, "format": CriticResponse.model_json_schema()},
                         default_model="deepseek-v4-flash", stream=False, platform_transport=True, metered=False)
    if not critic:
        body = {"messages": [{"role": "user", "content": "起草测试材料"}]}
    result = client.post("/api/material/internal/model", headers=auth_headers(),
                         json={"job_id": JOB_ID, "lease": LEASE, "request_body": body})
    sequence = [action for action, _ in calls]
    assert sequence[:4] == ["context", "reserve", "interaction", "primary"]
    request_id = calls[1][1]["request_id"]
    assert calls[1][1]["api_key_id"] == 17 and calls[2][1]["status"] == "started"
    assert calls[3][1]["marker"] == "StardustWorkbench/" + request_id
    if gateway_status != 429:
        assert result.status_code == 502
        assert sequence[4:] == ["interaction"]
        assert calls[-1][1]["status"] == "unknown" and calls[-1][1]["request_id"] == request_id
        return
    assert result.status_code == 200
    assert "x-material-usage-request-id" not in result.headers
    assert sequence[4:] == ["switch", "official", "capture", "settle", "interaction"]
    assert calls[4][1]["request_id"] == request_id
    assert calls[6][1] == {
        "p_request": request_id, "p_owner": OWNER_ID, "p_kind": "material", "p_job": JOB_ID,
        "p_backend": "fixture-backend", "p_worker": WORKER_SECRET, "p_review_only": False,
        "p_amount": 968, "p_provider": "deepseek_test-receipt",
    }
    settlement = calls[7][1]
    assert (settlement["request_id"], settlement["amount"], settlement["provider_id"]) == (
        request_id, 968, "deepseek_test-receipt",
    )
    assert calls[-1][1]["status"] == "completed" and calls[-1][1]["request_id"] == request_id


def test_java_insufficient_balance_stops_before_inference(api, monkeypatch):
    client, _, project = api
    setup_proxy(monkeypatch, {"id": JOB_ID, "project_id": project["id"], "owner_id": OWNER_ID,
                              "kind": "section", "payload": {"paid": True, "platform": True}})
    monkeypatch.setattr(app, "_platform_bundle_ready", lambda **_: True)
    monkeypatch.setenv("WOPALLY_MODEL_BASE_URL", "https://example.test/v1")
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY", "synthetic-key")
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY_ID", "17")

    def refused(_bridge, action, **_args):
        assert action == "reserve"
        raise app.MaterialWorkerBridgeError("worker operation unavailable", 402)

    monkeypatch.setattr(app.MaterialWorkerBridge, "worker_rpc", refused)
    monkeypatch.setattr(app, "wopally_urlopen", lambda *_a, **_kw: pytest.fail("unexpected model call"))
    response = client.post("/api/material/internal/model", headers=auth_headers(), json={
        "job_id": JOB_ID, "lease": LEASE, "request_body": {"messages": [], "stream": False},
    })
    assert response.status_code == 402
    assert "积分不足" in response.json()["detail"]
