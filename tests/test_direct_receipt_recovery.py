"""Official receipt handoff, crashes and lease replay using only disposable stores."""
from concurrent.futures import ThreadPoolExecutor
import json
import uuid

import pytest

from server.proposal.billing_reconcile import run_once
from server.proposal.official_pricing import direct_flash_receipt
from server.proposal.storage import Store
from server.proposal.workbench_metering import WorkbenchMeter
from cloud_review_postgres_cases import BACKEND, WORKER, advance, cloud_db, delivery, submit, worker
from test_material_postgres import UID, OTHER, ROOT, hardened_sql, hardened_submit, sql, worker as material_worker


def test_new_review_model_migration_keeps_old_runs_and_acl(cloud_db):
    db = cloud_db
    old = submit(db, mode="model", key="old-review")
    assert old["model"] == "deepseek-v4-flash"
    signature = "review_private.user_api(text,jsonb,text)"
    acl = db(f"select proacl::text from pg_proc where oid='{signature}'::regprocedure")
    migration = next((ROOT / "supabase/migrations").glob("*_use_flash_v41_for_new_reviews.sql"))
    db(migration.read_text())
    assert db(f"select proacl::text from pg_proc where oid='{signature}'::regprocedure") == acl
    assert db(f"select model from review_private.runs where id='{old['id']}'") == "deepseek-v4-flash"
    new = submit(db, mode="model", key="new-review")
    assert new["model"] == "deepseek-v4.1-flash"
    from server.proposal.cloud_review import ReviewMeterStore
    seen = []
    def model_factory(rpc):
        def call(run, _content, _schema):
            selected = run["model"]
            seen.append(selected)
            meter = WorkbenchMeter(ReviewMeterStore(rpc), UID, 692, "p")
            meter.usage.find = lambda *_: (1234, "synthetic_" + selected.replace(".", "_"))
            request = meter.reserve(selected)
            meter.complete_interaction(request, selected, '{"issues": []}')
            meter.settle(request, selected)
            return {"content": '{"issues": []}', "metrics": {"eval_count": 10}}
        return call
    assert advance(db, model_factory)["status"] == "completed"
    assert seen == ["deepseek-v4-flash", "deepseek-v4.1-flash"]
    assert db("select count(*) from workbench_usage_events where status='settled'") == "2"

MODEL = "deepseek-v4-flash"
OFFICIAL = {
    "id": "offline-fixture", "model": "deepseek-flash", "created": 1796198400,
    "usage": {"prompt_tokens": 30, "completion_tokens": 5, "total_tokens": 35,
              "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 30},
    "choices": [{"message": {"content": "private response text"}}],
}


@pytest.mark.parametrize("commit_before_timeout", (True, False))
def test_direct_receipt_survives_two_failed_settlements_and_restart(tmp_path, monkeypatch, caplog, commit_before_timeout):
    from fastapi.testclient import TestClient
    import server.app as app

    store = Store(tmp_path)
    store.grant_workbench_payment_credits("owner", "offline-fixture", 1_000_000)
    meter = WorkbenchMeter(store, "owner", 7)
    request = meter.reserve(MODEL)
    assert store.switch_workbench_to_direct("owner", request, 7)
    amount, provider = direct_flash_receipt(OFFICIAL)
    original = store.settle_workbench_usage
    calls = []

    def unavailable(*args):
        calls.append(args)
        if commit_before_timeout:
            original(*args)
        raise TimeoutError()

    monkeypatch.setattr(store, "settle_workbench_usage", unavailable)
    meter.settle_direct(request, OFFICIAL)
    assert calls == [(request, amount, provider)] * 2
    assert request in caplog.text and provider not in caplog.text and "private response text" not in caplog.text
    restarted = Store(tmp_path)
    with restarted.connect() as db:
        assert tuple(db.execute("select * from workbench_direct_receipts").fetchone()) == (
            request, provider, amount, 0,
        )
    assert restarted.capture_direct_receipt("owner", request, amount, provider, False) == "saved"
    assert restarted.capture_direct_receipt("owner", request, amount + 1, provider, False) == "conflict"
    with pytest.raises(PermissionError):
        restarted.capture_direct_receipt("other", request, amount, provider, False)
    restarted.replay_direct_receipts("other")
    if not commit_before_timeout:
        assert len(restarted.pending_workbench_usage("owner")) == 1

    monkeypatch.setattr(app, "store", restarted)
    monkeypatch.setattr(app, "CLOUD_MODE", False)
    monkeypatch.setattr(app, "_platform_bundle_ready", lambda: False)
    monkeypatch.setattr(app, "_current_user_id", lambda _: "owner")
    with TestClient(app.app) as client:
        assert client.get("/api/user/balance").status_code == 200
        assert client.get("/api/user/balance").status_code == 200
    assert not restarted.pending_workbench_usage("owner")
    assert restarted.get_workbench_credit_balance("owner")["balance_micro_cny"] == 1_000_000 - amount
    assert [t["kind"] for t in restarted.get_workbench_credit_transactions("owner")].count("usage_settle") == 1


def test_unacknowledged_receipt_write_alerts_without_guessing(tmp_path, monkeypatch, caplog):
    store = Store(tmp_path)
    meter = WorkbenchMeter(store, "owner", 7)
    store.grant_workbench_payment_credits("owner", "offline-fixture", 1_000_000)
    request = meter.reserve(MODEL)
    assert store.switch_workbench_to_direct("owner", request, 7)
    attempts = []
    def unavailable(*args):
        attempts.append(args)
        raise TimeoutError()
    monkeypatch.setattr(store, "capture_direct_receipt", unavailable)
    meter.settle_direct(request, OFFICIAL)
    assert len(attempts) == 2
    assert request in caplog.text and "DIRECT_RECEIPT_WRITE_UNCONFIRMED" in caplog.text
    assert len(store.pending_workbench_usage("owner")) == 1
    assert store.get_workbench_credit_balance("owner")["total_spent_micro_cny"] == 0


@pytest.fixture
def recovery_db(cloud_db, hardened_sql):
    for suffix in ("workbench_direct_fallback", "billing_reconciliation_worker", "direct_receipt_recovery"):
        cloud_db(next((ROOT / "supabase/migrations").glob("*_" + suffix + ".sql")).read_text())
    cloud_db(f"insert into billing_private.worker_capability(secret_hash) values(sha256(convert_to('{WORKER}','UTF8')))")
    return cloud_db


def capture(db, request, *, amount=127, provider="deepseek_fixture", review=False, kind="user",
            job="", credential="", backend=BACKEND, caller=UID, ok=True):
    context = f"set role authenticated; set request.jwt.claim.sub='{caller}';" if caller else "set role anon;"
    return db(context + f"select public.workbench_capture_direct_receipt('{backend}','{UID}','{request}',"
              f"'{provider}',{amount},{str(review).lower()},'{kind}','{job}','{credential}');", ok=ok)


def reconcile(db, action, args=None, *, ok=True, secret=WORKER, backend=BACKEND):
    raw = db(f"set role anon; select public.billing_reconciliation_worker('{backend}','{secret}',"
             f"'{action}','{json.dumps(args or {})}');", ok=ok)
    return json.loads(raw) if ok else None


def reserve_direct(db, request):
    db(f"select public.workbench_reserve_usage('{UID}','{request}','{MODEL}',200000,7)")
    assert db(f"select public.workbench_switch_to_direct('{BACKEND}','{UID}','{request}',7,'','','')") == "t"
    db(f"update workbench_usage_events set created_at=now()-interval '2 hours' where request_id='{request}'")


def test_real_worker_replays_only_immutable_receipt_under_current_lease(recovery_db):
    db = recovery_db
    request = "o2x1_" + uuid.uuid4().hex
    reserve_direct(db, request)
    capture(db, request, caller=None, ok=False)
    capture(db, request, caller=OTHER, ok=False)
    capture(db, request, backend="wrong", ok=False)
    for role in ("anon", "authenticated", "service_role"):
        db(f"set role {role}; select * from billing_private.direct_receipts", ok=False)
        db(f"set role {role}; delete from billing_private.direct_receipts", ok=False)
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert list(pool.map(lambda _: capture(db, request), range(3))) == ["saved"] * 3
    assert capture(db, request, amount=128) == "conflict"
    assert capture(db, request, provider="deepseek_different") == "conflict"
    assert capture(db, request, review=True) == "conflict"
    db("""create function public.settlement_offline() returns trigger language plpgsql as $$
          begin raise exception 'injected ledger outage'; end $$;
          create trigger settlement_offline before update of status on public.workbench_usage_events
          for each row when (new.status='settled') execute function public.settlement_offline();""")
    for _ in range(2):
        db(f"select public.workbench_settle_usage('{request}',127,'deepseek_fixture')", ok=False)
    assert db("select count(*) from billing_private.direct_receipts") == "1"
    assert db("select total_spent_micro_cny from workbench_credit_wallets") == "0"

    job = reconcile(db, "claim")
    args = {"request_id": request, "lease_id": job["lease_id"]}
    reconcile(db, "replay_direct", args, secret="wrong", ok=False)
    reconcile(db, "replay_direct", args, backend="wrong", ok=False)
    assert reconcile(db, "replay_direct", {**args, "lease_id": str(uuid.uuid4())})["status"] == "lease_expired"
    reconcile(db, "replay_direct", args, ok=False)
    assert reconcile(db, "alerts")["alert_count"] == 1
    assert reconcile(db, "alerts")["alert_count"] == 0
    db("drop trigger settlement_offline on public.workbench_usage_events")
    db("update billing_private.reconciliation_queue set lease_expires_at=now()-interval '1 second'")
    assert reconcile(db, "replay_direct", args)["status"] == "lease_expired"
    calls = []
    def rpc(_store, action, values=None):
        calls.append(action)
        if action == "replay_direct":
            # The worker must derive both fields from the immutable row.
            values = {**values, "actual_micro_cny": 42, "provider_request_id": "deepseek_other"}
        return reconcile(db, action, values)
    assert run_once(None, rpc, lookup=lambda *_: pytest.fail("external lookup")) == {"status": "settled", "alert_count": 0}
    assert calls == ["claim", "replay_direct", "alerts"]
    assert reconcile(db, "claim")["status"] == "idle"
    assert reconcile(db, "replay_direct", args)["status"] == "lease_expired"
    assert db("select total_spent_micro_cny from workbench_credit_wallets") == "127"
    assert db("select count(*) from workbench_credit_transactions where kind='usage_settle'") == "1"

    other = "o2x1_" + uuid.uuid4().hex
    reserve_direct(db, other)
    assert capture(db, other) == "conflict"  # cannot bind provider ID to another reservation
    assert capture(db, other, provider="deepseek_unusable", review=True) == "saved"
    job = reconcile(db, "claim")
    assert reconcile(db, "replay_direct", {"lease_id": job["lease_id"], "request_id": other})["status"] == "deferred"
    assert db(f"select last_result from billing_private.reconciliation_queue where request_id='{other}'") == "manual_review_required"
    assert db("select total_spent_micro_cny from workbench_credit_wallets") == "127"


def test_receipt_writer_is_bound_to_authorized_material_and_review_calls(recovery_db):
    db = recovery_db
    request = "o2x1_" + uuid.uuid4().hex
    revision = int(db("select material_revision from projects where id='p'"))
    material = hardened_submit(db, kind="outline", target="outline",
                               payload={"paid": True, "platform": True, "base_revision": revision})
    lease = material_worker(db, "claim")
    material_worker(db, "reserve", lease, request_id=request, api_key_id=7, model=MODEL)
    assert db(f"select public.workbench_switch_to_direct('{BACKEND}','{UID}','{request}',7,"
              f"'material','{material['id']}','{lease['lease']}')") == "t"
    scope = dict(kind="material", job=material["id"], credential="worker-test-secret", caller=None)
    capture(db, request, **{**scope, "backend": "worker-test-secret"}, ok=False)
    capture(db, request, **{**scope, "credential": "wrong"}, ok=False)
    capture(db, request, **{**scope, "job": "wrong"}, ok=False)
    assert capture(db, request, **scope) == "saved"

    review = submit(db, mode="model")
    lease = worker(db, "claim", delivery_id=delivery(db))
    worker(db, "model_begin", lease)
    review_request = "o2x1_" + uuid.uuid4().hex
    worker(db, "reserve", lease, request_id=review_request, model=MODEL, api_key_id=7)
    scope = dict(kind="review", job=review["id"], credential=WORKER, caller=None, provider="deepseek_review")
    capture(db, review_request, **scope, ok=False)  # relay hold cannot accept a direct receipt
    assert db(f"select public.workbench_switch_to_direct('{BACKEND}','{UID}','{review_request}',7,"
              f"'review','{review['id']}','{lease['lease']}')") == "t"
    capture(db, request, **scope, ok=False)
    capture(db, review_request, **{**scope, "credential": "wrong"}, ok=False)
    assert capture(db, review_request, **scope) == "saved"
