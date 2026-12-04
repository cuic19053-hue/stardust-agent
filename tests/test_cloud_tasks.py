"""Cloud task routing and the atomic admission contract with isolated data."""
import hashlib
import hmac
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
from proposal import cloud_business
from proposal.material_jobs import MaterialJobs, section_evidence_available
from proposal.material_worker_proxy import MaterialWorkerBridge
import material_worker

# Reuse the disposable --network=none Postgres fixture and authority migration setup.
from test_material_postgres import SUBMIT_SECRET, UID, OTHER, as_user, hardened_sql, sql, worker

JOB = "a" * 32
LEASE = "b" * 32
REQUEST = "o2x1_" + "c" * 32


def test_job_bound_money_proof_and_scoped_worker_transport(monkeypatch):
    monkeypatch.setenv("STARDUST_BUSINESS_URL", "https://fixture.invalid")
    monkeypatch.setenv("STARDUST_BUSINESS_SECRET", "v" * 32)
    bridge = MaterialWorkerBridge.__new__(MaterialWorkerBridge)
    bridge.secret, bridge.job_id, bridge.lease = "w" * 32, JOB, LEASE
    call = Mock(return_value={"status": "settled"})
    monkeypatch.setattr(cloud_business, "call", call)
    assert bridge.worker_rpc("settle", request_id=REQUEST, amount=0, provider_id="receipt-1")["status"] == "settled"
    path, body = call.call_args.args
    assert path == "/v1/worker/settle" and call.call_args.kwargs == {"token": "w" * 32}
    message = "\n".join(("material-meter-v1", "settle", JOB, LEASE, REQUEST, "0", "receipt-1")).encode()
    assert body["proof"] == hmac.new(b"v" * 32, message, hashlib.sha256).hexdigest()
    assert "p_secret" not in body and "owner_id" not in body


def test_user_identity_retry_and_402(monkeypatch):
    monkeypatch.setenv("STARDUST_BUSINESS_URL", "https://fixture.invalid")
    store = Mock()
    store._identity.return_value = {"user_id": "account", "access_token": "raw-token"}
    queue = MaterialJobs(store)
    snap = {"job_id": JOB, "owner_id": "account", "project": {"owner_id": "account", "state": {}}}
    call = Mock(side_effect=cloud_business.CloudBusinessError(402))
    monkeypatch.setattr(cloud_business, "call", call)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as caught:
        queue.submit("project", "section", "method", snap, "text-key")
    assert (caught.value.status_code, caught.value.detail) == (402, "积分不足")
    path, body = call.call_args.args
    assert path == "/v1/tasks/submit" and call.call_args.kwargs == {"token": "raw-token"}
    assert "owner_id" not in body["payload"] and "owner_id" not in body["payload"]["project"]
    store._rest.assert_not_called()
    call.side_effect = None
    queue.apply({"id": JOB, "project_id": "project", "payload": {**snap, "base_revision": 1}}, {})
    assert call.call_args.args[0] == "/v1/tasks/apply"


def test_scoped_worker_routes_legacy_results_to_existing_rpc(monkeypatch):
    monkeypatch.setenv("STARDUST_BUSINESS_URL", "https://fixture.invalid")
    call = Mock()
    monkeypatch.setattr(cloud_business, "call", call)
    worker = object.__new__(material_worker.CloudQueue)
    worker.secret, worker.url, worker.key = "w" * 32, "https://fixture.invalid", "public"
    import io
    from proposal import supabase_http
    legacy = Mock(return_value=io.BytesIO(b'{"ok":true}'))
    monkeypatch.setattr(supabase_http, "supabase_urlopen", legacy)
    worker.call("claim")
    assert call.call_args.args == ("/v1/worker/claim", {})
    for skill in ("innovation_research", "challenge-cup"):
        job = {"id": JOB, "lease": LEASE, "payload": {"project": {"state": {"skill_id": skill}}}}
        worker.call("finish", job, status="completed", result={"new_field": 1})
    assert call.call_count == 2 and call.call_args.args[0] == "/v1/worker/finish"
    assert json.loads(legacy.call_args.args[0].data)["p_args"]["result"] == {"new_field": 1}


def test_confirmed_first_hold_refusal_is_terminal_without_replay(monkeypatch):
    worker = Mock(spec=["call"])
    job = {"id": JOB, "lease": LEASE, "project_id": JOB, "payload": {"paid": True, "platform": True}}
    worker.call.return_value = job

    def refuse(job, workspace, checkpoint, local_store, queue):
        checkpoint("model_request")
        raise material_worker.MaterialBalanceRejected("积分不足，本次模型请求未发送。")
    monkeypatch.setattr(material_worker, "execute", refuse)
    for calls, status in (([], "failed"), (["previous"], "needs_review")):
        job["calls"] = calls
        assert material_worker.run_one(queue=worker)
        assert worker.call.call_args.kwargs["status"] == status
        assert worker.call.call_args.kwargs["result"]["http_status"] == 402


def test_postgres_admission_preserves_replay_before_funds_and_new_jobs(hardened_sql):
    run = hardened_sql
    run("create table public.workbench_credit_wallets(user_id uuid primary key,balance_micro_cny bigint);")
    run((ROOT / "supabase/migrations/20261205023000_innovation_task_admission.sql").read_text())
    run("update public.projects set state_json='" + json.dumps({"outline_confirmed": True}) +
        "',outline_json='" + json.dumps([{"id": "method"}]) + "' where id='p';")
    args = {"id": JOB, "project_id": "p", "target": "method", "kind": "section", "idempotency": "old-key",
            "payload": {"paid": True, "platform": True, "base_revision": 0, "owner_id": UID, "project": {"id": "p"}}}

    args["payload"]["base_revision"] = int(run("select material_revision from public.projects where id='p'"))

    def submit(hold, *, owner=UID, secret=SUBMIT_SECRET, ok=True):
        raw = run(as_user(f"select public.material_admit_innovation_job('{json.dumps(args)}','{secret}',{hold});", owner), ok=ok)
        return json.loads(raw) if ok else None

    submit(200000, owner=OTHER, ok=False)
    submit(200000, secret="wrong", ok=False)
    assert submit(200000) == {"insufficient_credits": True}
    assert run("select count(*) from public.material_jobs;") == "0"
    run(f"insert into public.workbench_credit_wallets values('{UID}',200000);")
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:
        receipts = list(pool.map(lambda _: submit(200000), range(4)))
    assert len({job["id"] for job in receipts}) == 1
    first = receipts[0]
    assert first["id"] == JOB and run("select balance_micro_cny from public.workbench_credit_wallets;") == "200000"
    run("update public.workbench_credit_wallets set balance_micro_cny=0;")
    assert submit(200000)["id"] == JOB
    args.update(id="d" * 32, idempotency="different")
    assert submit(200000)["id"] == JOB
    run("update public.material_jobs set status='failed';")
    assert submit(200000) == {"insufficient_credits": True}
    args["target"] = ""
    args["kind"] = "export"
    args["payload"].update(paid=False, platform=False)
    assert submit(0)["status"] == "pending"


def test_postgres_duplicate_hold_rolls_back_job_slot(hardened_sql):
    run = hardened_sql
    run("create table public.workbench_credit_wallets(user_id uuid primary key,balance_micro_cny bigint);")
    run((ROOT / "supabase/migrations/20261205023000_innovation_task_admission.sql").read_text())
    from test_material_postgres import hardened_submit
    hardened_submit(run)
    job = worker(run, "claim")
    run("""create table public.test_receipts(id text primary key);
        create or replace function public.workbench_reserve_usage(uuid,text,text,bigint,bigint)
        returns jsonb language plpgsql as $$
        begin
          insert into public.test_receipts values($2) on conflict do nothing;
          return jsonb_build_object('status','reserved','duplicate',not found);
        end $$;""")
    args = json.dumps({"id": job["id"], "lease": job["lease"], "request_id": REQUEST,
                       "model": "deepseek-v4-flash", "api_key_id": 1})
    reserve = f"set role anon; select public.material_worker_reserve_once('worker-test-secret','{args}');"
    assert json.loads(run(reserve))["duplicate"] is False
    run(reserve, ok=False)
    assert json.loads(run(f"select calls from public.material_jobs where id='{JOB}';")) == [REQUEST]


def test_evidence_admission_uses_frozen_query_and_source_consent():
    snapshot = {"project": {"outline": [{"id": "method", "title": "技术路线"}], "discipline": "计算机"},
                "documents": [{"id": "doc", "confirmed": True, "confirmation_origin": "user", "kind": "source"}],
                "chunks": [{"document_id": "doc", "content": "已确认的技术路线"}], "messages": []}
    assert section_evidence_available(snapshot, "method")
    snapshot["private_retrieval"] = {"query": "技术路线 计算机", "result": {"results": []}}
    assert not section_evidence_available(snapshot, "method")
    snapshot["private_retrieval"]["result"]["results"] = [{}]
    assert section_evidence_available(snapshot, "method")
    snapshot["messages"].append({"role": "user", "content": "不要使用材料"})
    assert not section_evidence_available(snapshot, "method")


def test_dedicated_java_capability_admit_and_apply_without_raw_access(hardened_sql):
    run = hardened_sql
    key = "new-independent-test-submission-capability"
    run("create table public.workbench_credit_wallets(user_id uuid primary key,balance_micro_cny bigint);")
    migrations = ROOT / "supabase/migrations"
    for name in ("20261204141022_retain_replaced_section_text.sql",
                 "20261205023000_innovation_task_admission.sql", "20261205023100_java_submission_capability.sql"):
        run((migrations / name).read_text())
    run(f"insert into material_private.java_submission_capability values(true,sha256(convert_to('{key}','UTF8')));")
    run("""update public.projects set state_json='{"outline_confirmed":true}',
        outline_json='[{"id":"method"}]' where id='p';""")
    rev = int(run("select material_revision from public.projects where id='p';"))
    args = {"id": JOB, "project_id": "p", "kind": "section", "target": "method", "idempotency": "first",
            "payload": {"owner_id": UID, "project": {"id": "p", "state": {}}, "base_revision": rev,
                        "platform": True, "paid": True}}
    admit = f"select public.material_admit_innovation_job('{json.dumps(args)}','{key}',200000);"
    assert json.loads(run(as_user(admit))) == {"insufficient_credits": True}
    run(f"insert into public.workbench_credit_wallets values('{UID}',200000);")
    assert json.loads(run(as_user(admit)))["id"] == JOB
    ids = json.dumps({"project_id": "p", "id": JOB})
    run(as_user(f"select public.material_jobs_api('raw','{ids}','{key}');"), ok=False)
    claim = worker(run, "claim")
    worker(run, "finish", claim, status="completed", result={"content": "synthetic result"})
    apply = json.dumps({"project_id": "p", "id": JOB, "revision": rev, "fields": {"sections": {"method": "synthetic result"}}})
    for _ in range(2):
        assert json.loads(run(as_user(f"select public.material_apply_innovation_job('{apply}','{key}');")))["applied"]
    assert run(f"select count(*) from public.material_revisions where job_id='{JOB}';") == "1"


def test_generic_edge_payment_response_cannot_claim_zero_charge():
    import httpx
    job = {"payload": {"platform": True}}
    material_worker.MaterialBalanceRejected.check(httpx.Response(402, content=b"edge billing"), job)
    material_worker.MaterialBalanceRejected.check(httpx.Response(409, json={"detail":"积分不足"}), job)
    material_worker.MaterialBalanceRejected.check(httpx.Response(402, json={"detail": "费用待核对"}), job)
    for detail in ("积分不足", "积分不足，本次模型请求未发送。"):
        with pytest.raises(material_worker.MaterialBalanceRejected):
            material_worker.MaterialBalanceRejected.check(httpx.Response(402, json={"detail": detail}), job)
