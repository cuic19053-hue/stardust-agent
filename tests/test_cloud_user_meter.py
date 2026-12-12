"""User JWT metering through the real local Spring service and isolated PostgreSQL."""
import os
import ssl
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
from proposal import cloud_business
from proposal.storage import InsufficientCreditsError
from proposal.supabase_store import SupabaseStore, request_identity
from proposal.workbench_metering import WorkbenchMeter

TEXT = "deepseek-v4-flash"
REQUEST = "o2x1_" + "a" * 32


def test_java_outage_and_missing_jwt_cannot_use_local_ledger_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("STARDUST_BUSINESS_URL", "https://fixture.invalid")
    store = SupabaseStore("https://fixture.invalid", "public", tmp_path, service_role_key="unused")
    monkeypatch.setattr(store, "_service_rpc", lambda *_: pytest.fail("legacy write"))
    monkeypatch.setattr(store, "_rest", lambda *args, **kwargs: pytest.fail("legacy read"))
    monkeypatch.setattr("proposal.supabase_store.switch_cloud_hold", lambda *_: pytest.fail("legacy switch"))

    def unavailable(*args, **kwargs):
        raise cloud_business.CloudBusinessError(503)

    monkeypatch.setattr(cloud_business, "call", unavailable)
    operations = [lambda: store.consume_free_chat("owner"), lambda: store.refund_free_chat("owner"),
                  lambda: store.reserve_workbench_usage("owner", REQUEST, TEXT, 200000, 17),
                  lambda: store.settle_workbench_usage(REQUEST, 0, "receipt"),
                  lambda: store.refund_workbench_usage(REQUEST),
                  lambda: store.switch_workbench_to_direct("owner", REQUEST, 17)]
    for identity, error in [(None, PermissionError),
                            ({"user_id": "owner", "access_token": "jwt"}, cloud_business.CloudBusinessError)]:
        token = request_identity.set(identity)
        try:
            for op in operations:
                with pytest.raises(error):
                    op()
        finally:
            request_identity.reset(token)


def test_bounded_settlement_and_switch_keep_the_user_token(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDUST_BUSINESS_URL", "https://fixture.invalid")
    monkeypatch.setenv("STARDUST_BUSINESS_SECRET", "primary-fixture-credential-at-least-32")
    monkeypatch.setenv("BILLING_BACKGROUND_RECONCILIATION", "true")
    store = SupabaseStore("https://unused.invalid", "public", tmp_path, service_role_key="")
    observed = []

    def reply(request):
        assert request.headers["Authorization"] == "Bearer fixture-jwt"
        observed.append((request.url.path, request.extensions["timeout"]["read"]))
        body = True if request.url.path.endswith("/switch") else {"status": "settled", "duplicate": False}
        return httpx.Response(200, json=body)

    token = request_identity.set({"user_id": "owner", "access_token": "fixture-jwt"})
    try:
        with httpx.Client(transport=httpx.MockTransport(reply)) as client:
            monkeypatch.setattr(cloud_business, "_client", client)
            assert store.settle_workbench_usage(REQUEST, 0, "row")["status"] == "settled"
            assert store.switch_workbench_to_direct("owner", REQUEST, 17)
            assert observed == [("/v1/accounts/meter/settle", 2), ("/v1/accounts/meter/switch", 4)]
    finally:
        request_identity.reset(token)


def verify_journal_trial(store, owner, project_id, stack):
    from proposal.agent_chat_api import trial_operation
    from proposal.agent_journal import AgentJournal, active_journal

    journal = AgentJournal(store, project_id, "trial-attempt", "preset", "合成问题")
    task = journal.rpc("open", **journal.request, snapshot={"project": {"id": project_id}, "history": []},
                       input_digest="d" * 64)
    journal.task_id = task["id"]
    token = active_journal.set(journal)
    try:
        assert trial_operation(store, owner) == 0
        row = stack.sql(f"select result,trial_operation_id from agent_private.operations "
                        f"where turn_id='{journal.task_id}' and kind='trial'")
        count, operation = row.split("|")
        assert count == "0"
        journal.index = 0
        assert trial_operation(store, owner) == 0  # Replays the historical integer shape.
        idx, _ = journal.begin("model", {})
        journal.reject_model(idx)
        assert store.refund_free_chat(owner, uuid.UUID(operation).hex) == 1
        journal.index = 0
        assert trial_operation(store, owner) == 0  # Definite rejection permits a fresh allocation.
        idx, _ = journal.begin("model", {})
        journal.reject_model(idx)
        journal.index = 0
        # An allocation written by an older Python instance has no operation ID.
        legacy = journal.execute("trial", {}, lambda: store._service_rpc(
            "workbench_consume_free_chat", {"p_user_id": owner}))
        assert legacy == 0
        journal.index = 0
        assert trial_operation(store, owner) == 0
        idx, _ = journal.begin("model", {})
        journal.reject_model(idx)
        assert stack.sql(f"select free_chat_count from workbench_credit_wallets where user_id='{owner}'") == "1"
    finally:
        active_journal.reset(token)


@pytest.mark.skipif(os.environ.get("RUN_CLOUD_USER_METER_TESTS") != "1",
                    reason="Requires the locally built jar and cached PostgreSQL/PostgREST Docker images")
def test_user_meter_with_real_spring_and_ledger(tmp_path, monkeypatch):
    from scripts.cloud_tracks_fixture import BACKEND, JAVA_SUBMIT, OTHER, OWNER, UID, VISITOR, WORKER_TRANSPORT, local

    from proposal import supabase_http

    with local() as stack, patch.dict(os.environ, stack.env), httpx.Client(
        verify=ssl.create_default_context(cafile=stack.env["SSL_CERT_FILE"]), trust_env=False
    ) as db_http:
        monkeypatch.setattr(supabase_http, "_client", db_http)
        store = SupabaseStore(stack.storage, stack.env["SUPABASE_PUBLISHABLE_KEY"], tmp_path, service_role_key="")
        meter = WorkbenchMeter(store, UID, 17)
        calls = []
        send = cloud_business.call

        def capture(path, args, **kwargs):
            calls.append((path.removeprefix("/v1/"), args))
            return send(path, args, **kwargs)

        monkeypatch.setattr(cloud_business, "call", capture)
        token = request_identity.set({"user_id": UID, "access_token": OWNER})
        try:
            stack.sql(f"update auth.users set created_at='2026-10-19' where id='{UID}'; "
                      f"update workbench_credit_wallets set free_chat_count=3 where user_id='{UID}';")
            ops = [uuid.uuid4().hex for _ in range(4)]

            def twice(call):
                with ThreadPoolExecutor(2) as pool:
                    futures = [pool.submit(copy_context().run, call) for _ in range(2)]
                    return [f.result() for f in futures]

            assert twice(lambda: store.consume_free_chat(UID, ops[0])) == [2, 2]
            assert [store.consume_free_chat(UID, op) for op in ops[1:]] == [1, 0, -1]
            for missing in (ops[3], uuid.uuid4().hex):
                with pytest.raises(cloud_business.CloudBusinessError) as unmatched:
                    store.refund_free_chat(UID, missing)
                assert unmatched.value.status == 409
            assert twice(lambda: store.refund_free_chat(UID, ops[0])) == [1, 1]
            assert stack.sql(f"select free_chat_count from workbench_credit_wallets where user_id='{UID}'") == "1"
            path, command = calls[-1]
            assert stack.java(path, command, token=VISITOR)[0] == 403
            assert stack.java(path, command, service=WORKER_TRANSPORT)[0] == 403
            assert stack.java(path, {**command, "user_id": OTHER})[0] == 422
            with pytest.raises(InsufficientCreditsError):
                meter.reserve(TEXT)

            status, project = stack.java("projects/create", {"title": "计量集成"})
            assert status == 200 and store.backend_secret == BACKEND
            project_id = project["project"]["id"]
            verify_journal_trial(store, UID, project_id, stack)
            assert store.consume_free_chat(UID) == store.consume_free_chat(UID) == 0
            assert store.refund_free_chat(UID) == store.refund_free_chat(UID) == 1
            with pytest.raises(cloud_business.CloudBusinessError) as released:
                store.consume_free_chat(UID)
            assert released.value.status == 409

            stack.sql(f"select workbench_grant_payment_credits('{UID}','fixture-ledger-credit',3000000)")
            assert store.refund_free_chat(UID, ops[1]) == 0
            assert store.consume_free_chat(UID, uuid.uuid4().hex) == -1

            reservation = store.reserve_workbench_usage(UID, REQUEST, TEXT, 200000, 17)
            assert reservation["reservation_id"] and reservation["balance_micro_cny"] == 2800000
            with pytest.raises(cloud_business.CloudBusinessError) as repeat:
                store.reserve_workbench_usage(UID, REQUEST, TEXT, 200000, 17)
            assert repeat.value.status == 409
            with pytest.raises(cloud_business.CloudBusinessError):
                store.reserve_workbench_usage(UID, REQUEST, TEXT, 1, 17)
            assert not store.switch_workbench_to_direct(UID, REQUEST, 18)
            assert store.switch_workbench_to_direct(UID, REQUEST, 17)
            assert not store.switch_workbench_to_direct(UID, REQUEST, 17)
            with pytest.raises(cloud_business.CloudBusinessError):
                store.settle_workbench_usage(REQUEST, 0, "wrong_provider")
            receipts = twice(lambda: store.settle_workbench_usage(REQUEST, 2500, "deepseek_fixture"))
            assert sorted(r["duplicate"] for r in receipts) == [False, True]
            assert all(r["status"] == "settled" and r["balance_micro_cny"] == 2997500 for r in receipts)
            assert store.settle_workbench_usage(REQUEST, 2500, "deepseek_fixture")["duplicate"]
            path, command = calls[-1]
            assert stack.java(path, {**command, "actual_micro_cny": 0})[0] == 403
            assert stack.java(path, {**command, "provider_request_id": "deepseek_other"})[0] == 403
            assert stack.java(path, command, service=WORKER_TRANSPORT)[0] == 403

            for amount, provider in [(2501, "deepseek_fixture"), (2500, "deepseek_other")]:
                with pytest.raises(cloud_business.CloudBusinessError) as conflict:
                    store.settle_workbench_usage(REQUEST, amount, provider)
                assert conflict.value.status == 409 and "deepseek_" not in str(conflict.value)
            assert stack.sql(f"select actual_micro_cny,provider_request_id from workbench_usage_events "
                             f"where request_id='{REQUEST}'") == "2500|deepseek_fixture"

            image = meter.reserve("gpt-image-2", 2000000)
            assert stack.sql(f"select reserved_micro_cny from workbench_usage_events where request_id='{image}'") == "2000000"
            # Valid service proof and a different verified session still cannot settle or refund this hold.
            other_token = request_identity.set({"user_id": OTHER, "access_token": VISITOR})
            try:
                for fn in [lambda: store.settle_workbench_usage(image, 1, "row"), lambda: meter.refund(image)]:
                    with pytest.raises(cloud_business.CloudBusinessError) as rejected:
                        fn()
                    assert rejected.value.status == 403
            finally:
                request_identity.reset(other_token)
            assert meter.refund(image)["balance_micro_cny"] == 2997500
            assert meter.refund(image)["duplicate"]

            for legacy in ["a" * 32, "m12_" + "b" * 32, "o90v1_" + "c" * 32]:
                stack.sql(f"select workbench_reserve_usage('{UID}','{legacy}','{TEXT}',200000,17)")
                monkeypatch.setattr(meter.usage, "find", lambda *_: (200001, "provider_row"))
                review = meter.settle(legacy, TEXT)
                assert review["status"] == "needs_review" and review["actual_micro_cny"] == 200001

                assert store.settle_workbench_usage(legacy, 200001, "provider_row")["duplicate"]
                with pytest.raises(cloud_business.CloudBusinessError) as conflict:
                    store.settle_workbench_usage(legacy, 200001, "another_receipt")
                assert conflict.value.status == 409

            project_meter = WorkbenchMeter(store, UID, 17, project_id)
            paid = project_meter.reserve(TEXT, input_text="合成问题")
            project_meter.complete_interaction(paid, TEXT, "合成回答")
            monkeypatch.setattr(project_meter.usage, "find", lambda *_: (100, "fixture_project_receipt"))
            assert project_meter.settle(paid, TEXT)["status"] == "settled"
            row, = store.list_workbench_interactions(project_id)
            assert (row["request_id"], row["status"], row["input_text"], row["output_text"]) == (
                paid, "completed", "合成问题", "合成回答")

            # The Java key cannot use the generic backend gate, even with a valid user JWT.
            def sql_denied(sql, role="authenticated"):
                with pytest.raises(RuntimeError):
                    stack.sql(f"set role {role}; set request.jwt.claims='{{\"sub\":\"{UID}\"}}'; " + sql)
            sql_denied(f"select public.workbench_backend_get_intent(gen_random_uuid(),'{UID}','{JAVA_SUBMIT}')")
            sql_denied(f"select public.workbench_switch_to_direct('{JAVA_SUBMIT}','{UID}',"
                       f"'{REQUEST}',17,'','','')", role="anon")
            for owner, kind in [(OTHER, ""), (UID, "material"), (UID, "review")]:
                sql_denied(f"select public.workbench_switch_to_direct('{JAVA_SUBMIT}','{owner}',"
                           f"'{REQUEST}',17,'{kind}','','')")
            # A rolling deploy may still have a Python caller with the original narrow capability.
            assert stack.sql(f"set role authenticated; set request.jwt.claims='{{\"sub\":\"{UID}\"}}'; "
                             f"select public.workbench_backend_consume_free_chat('{UID}','{BACKEND}')") == "-1"
            # Revoke on the existing public RPC remains effective after migration.
            stack.sql("revoke execute on function public.workbench_backend_refund_usage(text,text,text) from authenticated")
            with pytest.raises(cloud_business.CloudBusinessError) as revoked:
                meter.refund(image)
            assert revoked.value.status == 403
        finally:
            request_identity.reset(token)


def test_legacy_interactive_switch_uses_owner_session(monkeypatch, tmp_path):
    import io
    from proposal import deepseek_fallback

    monkeypatch.setenv("SUPABASE_URL", "https://fixture.invalid")
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "public")
    monkeypatch.setenv("WORKBENCH_BACKEND_SECRET", "fixture-backend")
    monkeypatch.setattr(cloud_business, "enabled", lambda: False)
    store = SupabaseStore("https://fixture.invalid", "public", tmp_path, service_role_key="")
    with patch.object(deepseek_fallback, "supabase_urlopen", return_value=io.BytesIO(b"true")) as send:
        token = request_identity.set({"user_id": "owner", "access_token": "fixture-user"})
        try:
            assert store.switch_workbench_to_direct("owner", REQUEST, 7)
            assert send.call_args.args[0].get_header("Authorization") == "Bearer fixture-user"
            with pytest.raises(PermissionError):
                deepseek_fallback.switch_cloud_hold("owner", REQUEST, 7)
            with pytest.raises(PermissionError):
                store.switch_workbench_to_direct("other", REQUEST, 7)
            assert send.call_count == 1
        finally:
            request_identity.reset(token)


@pytest.mark.skipif(os.environ.get("RUN_CLOUD_USER_METER_TESTS") != "1", reason="Disposable local ledger")
def test_switch_grants_and_redeemed_voucher_shape():
    import json
    from scripts.cloud_tracks_fixture import BACKEND, OTHER, UID, local

    with local() as stack:
        sql = stack.sql
        mine = f"""set role authenticated; set request.jwt.claims='{{"sub":"{UID}"}}'; """
        other = f"""set role authenticated; set request.jwt.claims='{{"sub":"{OTHER}"}}'; """
        sql(f"select public.workbench_grant_payment_credits('{UID}','fixture-switch-credit',1000000)")
        sql(f"select public.workbench_reserve_usage('{UID}','{REQUEST}','{TEXT}',200000,17)")
        switch = f"select public.workbench_switch_to_direct('{BACKEND}','{UID}','{REQUEST}',17,"
        for prefix, tail in [("set role anon; ", "'','',''"), (other, "'','',''"),
                             (mine, "'review','job','lease'"), (mine, "'','job',''")]:
            with pytest.raises(RuntimeError):
                sql(prefix + switch + tail + ")")
        assert sql(mine + switch + "'','','')") == "t"
        assert sql(mine + switch + "'','','')") == "f"
        assert sql("select count(*) from workbench_usage_events where direct_fallback") == "1"
        digest = "decode(repeat('ab',32),'hex')"
        sql(f"""insert into workbench_vouchers(id,batch_id,code_hash,face_value_micro_cny,status,provider_code_ciphertext)
                values(gen_random_uuid(),gen_random_uuid(),{digest},1000000,'active',decode('aa','hex'))""")
        lookup = f"select public.workbench_backend_lookup_paired_voucher({digest},'{BACKEND}')"
        assert json.loads(sql(mine + lookup))["provider_code_ciphertext"] == "aa"
        sql(f"update workbench_vouchers set status='redeemed',redeemed_by='{UID}' where code_hash={digest}")
        for prefix, expected in [(mine, True), (other, False)]:
            assert json.loads(sql(prefix + lookup)) == {"status": "redeemed", "redeemed_by_me": expected}
        assert json.loads(sql(f"set role service_role; select workbench_lookup_paired_voucher({digest})")) == {
            "status": "redeemed", "redeemed_by_me": None}
