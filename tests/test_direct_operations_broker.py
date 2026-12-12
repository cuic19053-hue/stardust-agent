import base64
import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from proposal import cloud_business, direct_operations_broker as broker
from proposal.supabase_store import request_identity

PID, JOB = "1" * 32, "2" * 32
OWNER = "22222222-2222-2222-2222-222222222222"
BACKEND, WORKER, MATERIAL, SERVICE, OPS = [c * 64 for c in "bwmsq"]
PREFIX = "/internal/direct/ops-"


@pytest.fixture
def ctx(monkeypatch):
    for key, value in {
        "STARDUST_ENGINE_ONLY": "true", "STARDUST_CREDENTIAL_BROKER": "true",
        "STARDUST_BUSINESS_SECRET": SERVICE, "STARDUST_BUSINESS_URL": "http://127.0.0.1:1",
        "SUPABASE_URL": "https://fixture.invalid", "SUPABASE_PUBLISHABLE_KEY": "publishable",
        "REVIEW_WORKER_SECRET": WORKER, "REVIEW_CONFIGURE_SECRET": OPS, "WORKBENCH_BACKEND_SECRET": BACKEND,
        "STARDUST_SCHEDULER_PUBLIC_ORIGIN": "https://java.fixture.org", "CLOUD_REVIEW_ENABLED": "true",
        "MATERIAL_SUBMIT_SECRET": MATERIAL, "MATERIAL_PIPELINE_ENABLED": "true", "MATERIAL_HARDENED_READY": "true",
    }.items():
        monkeypatch.setenv(key, value)
    rest = Mock(return_value=[{"owner_id": OWNER, "id": PID}])
    store = SimpleNamespace(_rest=rest)
    post = Mock()
    monkeypatch.setattr(broker, "_post", post)
    monkeypatch.setattr(cloud_business._client, "post", Mock(side_effect=AssertionError("unexpected Java callback")))
    platform_ready = Mock(return_value=False)
    app = FastAPI()
    app.include_router(broker.operations_router(lambda: store, platform_ready))
    auth = request_identity.set({"user_id": OWNER, "access_token": "jwt"})
    try:
        with TestClient(app, headers={"X-Stardust-Engine": SERVICE, "Authorization": "Bearer jwt"}) as web:
            yield SimpleNamespace(web=web, rest=rest, post=post, store=store, platform_ready=platform_ready)
    finally:
        request_identity.reset(auth)


def test_material_projects_only_completed_owned_results(ctx):
    ctx.post.return_value = {
        "id": JOB, "owner_id": OWNER, "project_id": PID, "kind": "export", "target": "", "status": "completed",
        "lease": "worker-lease", "calls": ["private"], "result": {"ok": True}, "payload": {
            "base_revision": 7, "config_ciphertext": "encrypted", "upload_url": "signed",
            "project": {"id": PID, "state": {"last_model_config": {"api_key": "secret"}}},
            "documents": [], "messages": [],
        },
    }
    body = {"id": JOB, "project_id": PID}
    result = ctx.web.post(PREFIX + "material-result", json=body)
    assert result.status_code == 200
    assert result.json()["payload"] == {"base_revision": 7, "project": {"id": PID, "state": {}},
                                       "documents": [], "messages": []}
    for private in ("worker-lease", "encrypted", "signed", "private", "secret"):
        assert private not in result.text
    ctx.post.assert_called_once_with("jwt", "rpc/material_jobs_api",
                                     {"p_secret": MATERIAL, "p_action": "raw", "p_args": body})
    ctx.post.return_value["owner_id"] = "other"
    assert ctx.web.post(PREFIX + "material-result", json=body).status_code == 404
    ctx.post.return_value.update(owner_id=OWNER, status="running")
    assert ctx.web.post(PREFIX + "material-result", json=body).status_code == 409


def test_large_material_result_reassembles_and_detects_changes(ctx):
    ctx.post.return_value = {"id": JOB, "project_id": PID, "owner_id": OWNER, "kind": "section",
                             "target": "chapter", "status": "completed", "payload": {"base_revision": 2},
                             "result": {"content": "a" * 2_600_000}}
    body = {"project_id": PID, "id": JOB}
    first = ctx.web.post(PREFIX + "material-result", json=body).json()
    part = base64.b64decode(first["page"])
    next_page = {**body, "digest": first["digest"], "offset": len(part)}
    second = ctx.web.post(PREFIX + "material-result", json=next_page).json()
    data = part + base64.b64decode(second["page"])
    assert len(data) == first["size"] and hashlib.sha256(data).hexdigest() == first["digest"]
    assert json.loads(data)["result"] == ctx.post.return_value["result"]
    ctx.post.return_value["result"]["applied"] = True
    assert ctx.web.post(PREFIX + "material-result", json=next_page).status_code == 409


def test_cleanup_contracts_and_owner_fence(ctx):
    body = {"project_id": PID, "offset": 500}
    safe = {"output_path": f"{OWNER}/{PID}/_material/{JOB}.zip", "image_path": None}
    ctx.post.return_value = [safe]
    assert ctx.web.post(PREFIX + "material-cleanup", json=body).json() == [safe]
    ctx.post.assert_called_once_with("jwt", "rpc/material_jobs_api", {"p_action": "cleanup_paths",
                                     "p_secret": MATERIAL, "p_args": {**body, "limit": 500}})
    ctx.post.return_value = [{**safe, "output_path": f"another/{PID}/_material/{JOB}.zip"}]
    assert ctx.web.post(PREFIX + "material-cleanup", json=body).status_code == 502
    ctx.rest.return_value = []
    ctx.post.reset_mock()
    assert ctx.web.post(PREFIX + "material-cleanup", json=body).status_code == 404
    ctx.post.assert_not_called()


def test_service_user_and_fixed_operation_boundary(ctx, monkeypatch):
    route = PREFIX + "material-cleanup"
    body = {"project_id": PID, "offset": 0}
    assert ctx.web.post(route, json=body, headers={"X-Stardust-Engine": ""}).status_code == 403
    assert ctx.web.post(route, json=body, headers={"Authorization": "Bearer other"}).status_code == 401
    assert ctx.web.post(route, json={**body, "p_action": "raw"}).status_code == 422
    assert ctx.web.post(route + "?resource=xxx", json=body).status_code == 422
    assert ctx.web.post(PREFIX + "journal-delete", json=body).status_code == 404
    ctx.post.assert_not_called()
    monkeypatch.setenv("STARDUST_CREDENTIAL_BROKER", "false")
    assert ctx.web.post(route, json=body).status_code == 404
    assert broker.local_worker_call("/v1/worker/receipt/review", {}, WORKER) is broker.NOT_HANDLED


def test_review_retry_preserves_key_graph_parent_and_origin(ctx):
    args = {"project_id": PID, "fingerprint": "0" * 64, "key": "saved:key",
            "mode": "rules", "parent_id": JOB, "origin": "section_generation", "graph_version": "proposal-review-cloud-v2"}
    result = {"id": JOB, "status": "pending"}
    ctx.post.return_value = result
    for _ in range(2):
        assert ctx.web.post(PREFIX + "review-followup", json=args).json() == result
        ctx.post.assert_called_with("jwt", "rpc/proposal_review_submit_direct", {"p_args": args,
                                    "p_secret": BACKEND, "p_worker": WORKER, "p_origin": "https://java.fixture.org"})
    assert ctx.web.post(PREFIX + "review-followup", json={**args, "mode": "model"}).status_code == 422
    args.update(mode="model", origin="manual")
    assert ctx.web.post(PREFIX + "review-submit", json=args).status_code == 503
    ctx.platform_ready.return_value = True
    assert ctx.web.post(PREFIX + "review-submit", json=args).json() == result


def test_worker_and_operator_proofs_verified_before_side_effects(ctx, monkeypatch):
    from proposal import cloud_review
    ctx.post.return_value = None

    def claim(_store, delivery_id):
        assert cloud_business.call("/v1/worker/review-engine/claim", {"delivery_id": delivery_id}, token=WORKER) is None
        return {"status": "idle"}

    delivery = Mock(side_effect=claim)
    monkeypatch.setattr(cloud_review, "run_delivery", delivery)
    now = str(int(time.time()))
    sig = hmac.digest(WORKER.encode(), f"stardust-review:{OWNER}:{now}".encode(), "sha256").hex()
    args = {"delivery_id": OWNER, "timestamp": now, "signature": sig}
    tick = PREFIX + "review-tick"
    assert ctx.web.post(tick, json={**args, "signature": "f" * 64}).status_code == 403
    assert ctx.web.post(tick, json={**args, "timestamp": "1000000000"}).status_code == 403
    delivery.assert_not_called()
    assert ctx.web.post(tick, json=args).json() == {"status": "idle"}
    delivery.assert_called_once_with(ctx.store, OWNER)
    ctx.post.reset_mock()
    configure = PREFIX + "review-configure"
    assert ctx.web.post(configure, json={"enabled": True}).status_code == 403
    admin = {"Authorization": "Bearer " + OPS}
    assert ctx.web.post(configure, json={"enabled": True, "origin": "https://other.invalid"}, headers=admin).status_code == 422
    ctx.post.return_value = {"enabled": True, "job_id": 1}
    assert ctx.web.post(configure, json={"enabled": True}, headers=admin).json() == ctx.post.return_value
    ctx.post.assert_called_once_with(None, "rpc/proposal_review_configure_direct", {"p_backend": BACKEND,
                                    "p_worker": WORKER, "p_enabled": True, "p_origin": "https://java.fixture.org"})


def test_journal_fencing_and_receipt_conflicts_are_preserved(ctx):
    turn = {"project_id": PID, "id": JOB, "lease": "e" * 64, "idx": 0, "kind": "model", "request_hash": "f" * 64}
    ctx.post.return_value = {"conflict": "unresolved previous operation"}
    assert ctx.web.post(PREFIX + "journal-begin", json=turn).json() == ctx.post.return_value
    ctx.post.assert_called_once_with("jwt", "rpc/proposal_agent_turn", {
        "p_secret": BACKEND, "p_action": "begin", "p_args": turn})
    assert ctx.web.post(PREFIX + "journal-begin", json={**turn, "lease": None}).status_code == 422
    args = {"request_id": "o2x1_" + JOB, "amount": 32, "provider_id": "deepseek_fixture", "review_only": True}
    ctx.post.return_value = "conflict"
    assert ctx.web.post(PREFIX + "user-receipt", json=args).json() == "conflict"
    assert ctx.post.call_args.args[0] == "jwt" and ctx.post.call_args.args[2]["p_owner"] == OWNER
    assert ctx.web.post(PREFIX + "user-receipt", json={**args, "owner": OWNER}).status_code == 422


def test_worker_calls_are_local_and_preserve_null_claim_and_leases(ctx):
    prefix = "/v1/worker/review-engine/"
    ctx.post.return_value = None
    with pytest.raises(cloud_business.CloudBusinessError) as exc:
        broker.local_worker_call(prefix + "claim", {"delivery_id": OWNER}, "wrong")
    assert exc.value.status == 403
    ctx.post.assert_not_called()
    with pytest.raises(cloud_business.CloudBusinessError) as exc:
        cloud_business.call(prefix + "claim", {"delivery_id": OWNER}, token=WORKER)
    assert exc.value.status == 403
    ctx.post.assert_not_called()
    with pytest.raises(cloud_business.CloudBusinessError):
        broker.local_worker_call(prefix + "finish", {"id": JOB}, WORKER)
    args = {"id": JOB, "lease": "3" * 32}
    ctx.post.return_value = {"ok": True}
    assert broker.local_worker_call(prefix + "finish", args, WORKER) == {"ok": True}
    ctx.post.assert_called_with(None, "rpc/proposal_review_worker",
                                {"p_secret": WORKER, "p_action": "finish", "p_args": args})
    ctx.post.return_value = "saved"
    receipt = {"id": JOB, "owner": OWNER, "request_id": "o2x1_" + JOB,
               "amount": 0, "provider_id": "deepseek_fixture", "review_only": False}
    assert broker.local_worker_call("/v1/worker/receipt/material", receipt, MATERIAL) == "saved"
    params = ctx.post.call_args.args[2]
    assert params["p_job"] == JOB and params["p_worker"] == MATERIAL and params["p_kind"] == "material"
    assert broker.local_worker_call("/v1/session", {}, "jwt") is broker.NOT_HANDLED


def test_stream_journal_executes_on_authenticated_engine_without_callback(ctx):
    from proposal.agent_journal import AgentJournal, JournalConflict

    turn = AgentJournal(ctx.store, PID, "request-key", "profile", "test")
    turn.task_id = JOB
    ctx.post.return_value = {"cached": False}
    idx, operation = turn.begin("model", {"message": "test"})
    assert idx == 0 and operation == {"cached": False}
    token, rpc, command = ctx.post.call_args.args
    assert (token, rpc) == ("jwt", "rpc/proposal_agent_turn")
    assert command["p_args"]["lease"] == turn.lease
    assert command["p_args"]["project_id"] == PID
    ctx.post.return_value = {"conflict": "lease expired"}
    with pytest.raises(JournalConflict, match="lease expired"):
        turn.record(idx, {"type": "response"})
    ctx.rest.return_value = []
    ctx.post.reset_mock()
    with pytest.raises(cloud_business.CloudBusinessError) as denied:
        turn.suspend()
    assert denied.value.status == 404
    ctx.post.assert_not_called()
