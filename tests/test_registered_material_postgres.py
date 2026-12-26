"""Forward upgrade from the deployed pilot schema, only in the isolated PostgreSQL fixture."""
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from test_innovation_request_recovery import RECOVERY, admission, args_for
from test_java_submission_capability import CAPABILITY, JAVA, MIGRATIONS
from test_material_postgres import OTHER, ROOT, SUBMIT_SECRET, UID, as_user, hardened_call, hardened_sql, sql, worker

SCOPE = (MIGRATIONS / "20261205023300_registered_material_task_scope.sql").read_text()
CATALOGUE = [item["name"] for item in json.loads((ROOT / "index.json").read_text())["skills"]]


@pytest.fixture
def previous_release(hardened_sql):
    run = hardened_sql
    run("create role service_role")
    for migration in ("20261011173308_workbench_credit_ledger.sql", "20261122065513_restrict_worker_to_trusted_material_jobs.sql",
                      "20261204141022_retain_replaced_section_text.sql", "20261205023000_innovation_task_admission.sql"):
        run((MIGRATIONS / migration).read_text())
    run(CAPABILITY)
    run(RECOVERY)
    run(f"insert into material_private.java_submission_capability values(true,sha256(convert_to('{JAVA}','UTF8')))")
    return run


def new_task(run, skill, key, kind="section"):
    revision = int(run("select material_revision from projects where id='p'"))
    args = args_for(key, revision, kind=kind, target="abstract" if kind == "section" else "")
    args["payload"]["project"]["state"] = {"skill_id": skill}
    args["payload"]["business_runtime"] = "spring-boot"
    return args


def apply_job(run, job_id, fields, **kw):
    args = json.dumps({"project_id": "p", "id": job_id, "fields": fields})
    result = run(as_user(f"select public.material_apply_innovation_job('{args}','{JAVA}')"), **kw)
    return json.loads(result) if result else None


def test_registered_concurrent_submit_claim_and_apply(previous_release):
    run = previous_release
    run(SCOPE)
    run("""update projects set state_json='{"skill_id":" CHALLENGE_CUP ", "outline_confirmed":true}',
           outline_json='[{"id":"abstract"}]' where id='p'""")
    a, b = (new_task(run, "challenge-cup", k) for k in ("first", "retry"))
    run(f"select workbench_grant_payment_credits('{OTHER}','other-wallet',200000)")
    assert json.loads(run(as_user(admission(a)))) == {"insufficient_credits": True}
    assert worker(run, "claim") is None
    run(f"select workbench_grant_payment_credits('{UID}','owner-wallet',200000)")
    gate = Barrier(2)

    def race(args):
        gate.wait(5)
        return json.loads(run(as_user(admission(args))))

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(race, [a, b])
    assert first == second and first["status"] == "pending"
    assert run("select count(*) from material_jobs") == "1"
    job = worker(run, "claim")
    assert job["id"] == first["id"] and job["payload"]["business_runtime"] == "spring-boot"
    assert worker(run, "claim") is None
    usage = "o2x1_" + uuid.uuid4().hex
    reserve = json.dumps({"id": job["id"], "lease": job["lease"], "request_id": usage,
                          "model": "deepseek-v4-flash", "api_key_id": 17})
    reserve_once = f"set role anon; select public.material_worker_reserve_once('worker-test-secret','{reserve}')"
    assert json.loads(run(reserve_once))["status"] == "reserved"
    run(reserve_once, ok=False)
    assert worker(run, "settle", job, request_id=usage, amount=900, provider_id="local-fixture")["status"] == "settled"
    worker(run, "finish", job, status="completed", result={"content": "draft"})
    for args in [a, b]:
        assert json.loads(run(as_user(admission(args))))["id"] == job["id"]
        lookup = {"project_id": "p", "idempotency": args["idempotency"]}
        assert hardened_call(run, "find", lookup, secret=None)["id"] == job["id"]
        assert hardened_call(run, "find", {**lookup, "skill_id": "challenge-cup"}, secret=None)["id"] == job["id"]
        hardened_call(run, "find", {**lookup, "skill_id": "grant-application"}, secret=None, ok=False)
    apply_job(run, job["id"], {"state": {"skill_id": "internet-plus"}}, ok=False)
    assert apply_job(run, job["id"], {"sections": {"abstract": "draft"}})["applied"]
    assert apply_job(run, job["id"], {})["applied"]
    assert run("select sections_json->>'abstract' from projects where id='p'") == "draft"
    assert run("select source from material_revisions order by id").splitlines() == ["before_replacement", "ai_generated"]
    assert run(f"select balance_micro_cny,total_spent_micro_cny from workbench_credit_wallets where user_id='{UID}'") == "199100|900"


def test_skill_identity_and_paused_capabilities(previous_release):
    run = previous_release
    worker_rpc = "material_private.worker_rpc(text,text,jsonb)"
    run(f"revoke execute on function {worker_rpc} from anon")
    run(SCOPE)
    assert run(f"select has_function_privilege('anon','{worker_rpc}','execute')") == "f"
    tracks = json.dumps(CATALOGUE)
    assert json.loads(run(f"""select jsonb_agg(material_private.registered_material_skill(jsonb_build_object('skill_id',id))
                              order by id) from jsonb_array_elements_text('{tracks}') c(id)""")) == sorted(CATALOGUE)
    assert run("select material_private.registered_material_skill('{}')") == "innovation-research"
    for state in (None, [], "bad", {"skill_id": None}, {"skill_id": ""}, {"skill_id": {}}, {"skill_id": "unknown"}):
        assert run(f"select material_private.registered_material_skill('{json.dumps(state)}') is null") == "t"
    run("""update projects set state_json='{"skill_id":"grant-application"}' where id='p'""")
    args = new_task(run, "grant-application", "new", "export")
    submit = admission(args, required=0)
    run(as_user(submit, OTHER), ok=False)
    run("set role anon; " + submit, ok=False)
    run(as_user(admission(args, secret="wrong", required=0)), ok=False)
    for forged in ["challenge-cup", "unknown"]:
        args["payload"]["project"]["state"]["skill_id"] = forged
        run(as_user(admission(args, required=0)), ok=False)
    args["payload"]["project"]["state"]["skill_id"] = "grant-application"
    args["payload"]["owner_id"] = OTHER
    run(as_user(admission(args, required=0)), ok=False)
    args["payload"]["owner_id"] = UID
    args["payload"]["project"]["owner_id"] = OTHER
    run(as_user(admission(args, required=0)), ok=False)
    assert run("select count(*) from material_jobs") == "0"
    job = json.loads(run(as_user(submit)))
    assert job["status"] == "pending"
    run(as_user(f"select public.material_jobs_api('raw','{json.dumps({'project_id':'p','id':job['id']})}','{JAVA}')"), ok=False)
    run("set role anon; select public.material_worker_rpc('worker-test-secret','claim','{}')", ok=False)
    run(f"grant execute on function {worker_rpc} to anon")
    for skill in ("unsupported", "challenge-cup"):
        run(f"""update projects set state_json=jsonb_build_object('skill_id','{skill}') where id='p'""")
        assert worker(run, "claim") is None
        run(as_user(submit), ok=False)
        run(f"update material_jobs set status='completed' where id='{job['id']}'")
        apply_job(run, job["id"], {}, ok=False)
        run(f"update material_jobs set status='pending' where id='{job['id']}'")
    run("""update projects set state_json='{"skill_id":"grant-application"}' where id='p'""")
    run("update material_jobs set trusted_submission=false")
    run(as_user(submit), ok=False)
    assert worker(run, "claim") is None


def test_personal_free_admission_cannot_authorize_a_platform_call(previous_release):
    run = previous_release
    run(SCOPE)
    run("""update projects set state_json='{"skill_id":"national-scholarship","outline_confirmed":true}',
           outline_json='[{"id":"abstract"}]' where id='p'""")
    args = new_task(run, "national-scholarship", "missing-material")
    # A client holding only a user JWT cannot choose its admission amount.
    run(as_user(admission(args, secret="", required=0)), ok=False)
    assert json.loads(run(as_user(admission(args, required=200000)))) == {"insufficient_credits": True}
    assert json.loads(run(as_user(admission(args, required=0))))["id"] == args["id"]
    job = worker(run, "claim")
    assert job["id"] == args["id"]
    reserve_args = json.dumps({"id": job["id"], "lease": job["lease"], "request_id": "o2x1_" + uuid.uuid4().hex,
                               "model": "deepseek-v4-flash", "api_key_id": 17})
    run(f"set role anon; select public.material_worker_reserve_once('worker-test-secret','{reserve_args}')", ok=False)
    assert run("select count(*) from workbench_usage_events") == "0"
    assert run("select calls from material_jobs") == "[]"


def test_upgrade_keeps_unmarked_legacy_job_and_live_lease(previous_release):
    run = previous_release
    run("""update projects set state_json='{"skill_id":"national-scholarship"}' where id='p'""")
    held = new_task(run, "national-scholarship", "old-section")
    pending = new_task(run, "national-scholarship", "old-export", "export")
    for args in [held, pending]:
        del args["payload"]["business_runtime"]
        hardened_call(run, "submit", args, secret=SUBMIT_SECRET)
    leased = worker(run, "claim")
    assert leased["id"] == held["id"]
    run(SCOPE)
    assert worker(run, "heartbeat", leased)["ok"]
    worker(run, "finish", leased, status="completed", result={"content": "legacy"})
    run("update projects set title='student edit' where id='p'")
    args = {"project_id": "p", "id": leased["id"], "fields": {"sections": {"abstract": "legacy"}}}
    result = json.loads(run(as_user(f"select public.material_apply('{json.dumps(args)}','{SUBMIT_SECRET}')")))
    assert result["conflict_status"] == "user_edit_preserved"
    assert run("select sections_json->>'abstract' from projects where id='p'") == "old"
    job = worker(run, "claim")
    assert job["id"] == pending["id"] and "business_runtime" not in job["payload"]
    worker(run, "finish", job, status="completed", result={})


def test_scope_migration_is_atomic_on_function_drift(previous_release):
    run = previous_release
    run("""do $$ begin execute replace(pg_get_functiondef('material_private.worker_rpc(text,text,jsonb)'::regprocedure),
           'worker capability rejected','local customized worker'); end $$""")
    run(SCOPE, ok=False)
    assert run("select to_regprocedure('material_private.registered_material_skill(jsonb)') is null") == "t"


def test_material_meter_upgrade_preserves_inflight_hold_and_worker_lifecycle(previous_release):
    run = previous_release
    run(SCOPE)
    for suffix in ("workbench_backend_capability", "workbench_free_chats_policy",
                   "workbench_nonblocking_reconciliation", "workbench_direct_fallback", "java_user_meter_capability"):
        run(next(MIGRATIONS.glob("*_" + suffix + ".sql")).read_text())
    run(f"select workbench_grant_payment_credits('{UID}','material-meter-fixture',1000000)")
    run("""update projects set state_json='{"skill_id":"challenge-cup","outline_confirmed":true}',
           outline_json='[{"id":"abstract"}]' where id='p'""")
    args = new_task(run, "challenge-cup", "inflight")
    # The job and its first charge predate the new DB command, including any runtime marker.
    del args["payload"]["business_runtime"]
    hardened_call(run, "submit", args)
    job = worker(run, "claim")
    model = {"model": "deepseek-v4-flash", "api_key_id": 17}
    original = "o90v1_" + uuid.uuid4().hex
    assert worker(run, "reserve", job, request_id=original, **model)["status"] == "reserved"
    run((MIGRATIONS / "20261205023500_java_material_worker_meter.sql").read_text())

    def meter(action, req, *, java=JAVA, ok=True, **extra):
        data = json.dumps({"id": job["id"], "lease": job["lease"], "request_id": req, **extra})
        result = run(f"set role anon; select public.material_java_worker_meter('worker-test-secret','{java}',"
                     f"'{action}','{data}')", ok=ok)
        return json.loads(result) if result else None

    assert worker(run, "heartbeat", job)["ok"]
    # Ordinary worker transport and the scoped SQL role retain their lifecycle permissions only.
    old = json.dumps({"id": job["id"], "lease": job["lease"], "request_id": original, "amount": 1234,
                      "provider_id": "original_row"})
    run(f"set role anon; select public.material_worker_rpc('worker-test-secret','settle','{old}')", ok=False)
    run(f"set role anon; select public.material_worker_reserve_once('worker-test-secret','{old}')", ok=False)
    meter("settle", original, java="", amount=1234, provider_id="original_row", ok=False)
    assert meter("settle", original, amount=1234, provider_id="original_row")["status"] == "settled"
    assert meter("settle", original, amount=1234, provider_id="original_row")["duplicate"]
    direct = "o2x1_" + uuid.uuid4().hex
    assert meter("reserve", direct, **model)["status"] == "reserved"
    meter("reserve", direct, **model, ok=False)
    assert meter("switch", direct, api_key_id=17) is True
    assert meter("switch", direct, api_key_id=17) is False
    assert meter("settle", direct, amount=2300, provider_id="deepseek_fixture")["status"] == "settled"
    refundable = "o2x1_" + uuid.uuid4().hex
    assert meter("reserve", refundable, **model)["status"] == "reserved"
    assert meter("refund", refundable, reason="provider_failed")["status"] == "refunded"
    assert json.loads(run("select calls from material_jobs")) == [original, direct, refundable]
    assert run(f"select balance_micro_cny,total_spent_micro_cny from workbench_credit_wallets where user_id='{UID}'") == "996466|3534"
    # Operational pauses continue to apply to the new route.
    run("revoke execute on function public.material_worker_rpc(text,text,jsonb) from anon")
    meter("refund", refundable, reason="provider_failed", ok=False)
    run("grant execute on function public.material_worker_rpc(text,text,jsonb) to anon")
    assert worker(run, "finish", job, status="completed", result={"content": "fixture"})["ok"]
    meter("settle", original, amount=1234, provider_id="original_row", ok=False)

    # An unprovisioned, non-Java deployment still completes its original trusted workflow.
    run("delete from material_private.java_submission_capability")
    args["id"] = uuid.uuid4().hex
    args["idempotency"] = "non-java"
    hardened_call(run, "submit", args)
    legacy = worker(run, "claim")
    request = "o2x1_" + uuid.uuid4().hex
    assert worker(run, "reserve", legacy, request_id=request, **model)["status"] == "reserved"
    assert worker(run, "refund", legacy, request_id=request, reason="provider_failed")["status"] == "refunded"


def test_flash_v41_migration_preserves_old_holds_and_scoped_permissions(previous_release):
    run = previous_release
    for name in ("20261113090000_workbench_model_interactions.sql",
                 "20261122083113_restore_worker_interaction_capability.sql"):
        run((MIGRATIONS / name).read_text())
    run(SCOPE)
    for suffix in ("workbench_backend_capability", "workbench_free_chats_policy",
                   "workbench_nonblocking_reconciliation", "workbench_direct_fallback", "java_user_meter_capability"):
        run(next(MIGRATIONS.glob("*_" + suffix + ".sql")).read_text())
    run((MIGRATIONS / "20261205023500_java_material_worker_meter.sql").read_text())
    run(f"select workbench_grant_payment_credits('{UID}','flash-fixture',1000000)")
    run("""update projects set state_json='{"skill_id":"challenge-cup","outline_confirmed":true}',
           outline_json='[{"id":"abstract"}]' where id='p'""")
    hardened_call(run, "submit", new_task(run, "challenge-cup", "flash-upgrade"))
    job = worker(run, "claim")
    def meter(action, request, *, ok=True, **extra):
        data = json.dumps({"id": job["id"], "lease": job["lease"], "request_id": request, **extra})
        output = run(f"set role anon; select public.material_java_worker_meter('worker-test-secret','{JAVA}',"
                     f"'{action}','{data}')", ok=ok)
        return json.loads(output) if output else None
    old = "o2x1_" + uuid.uuid4().hex
    assert meter("reserve", old, model="deepseek-v4-flash", api_key_id=17)["status"] == "reserved"
    new = "o2x1_" + uuid.uuid4().hex
    meter("reserve", new, model="deepseek-v4.1-flash", api_key_id=17, ok=False)
    acl_before = run("select proacl::text from pg_proc where oid='material_private.java_worker_meter(text,text,text,jsonb)'::regprocedure")
    definition = run("select pg_get_functiondef('material_private.java_worker_meter(text,text,text,jsonb)'::regprocedure)")
    drifted = definition.replace("and model='deepseek-v4-flash') or", "and model='unexpected') or")
    assert drifted != definition
    run(drifted)
    migration = next(MIGRATIONS.glob("*_add_flash_v41_metering.sql")).read_text()
    run(migration, ok=False)
    assert "deepseek-v4.1-flash" not in run("select prosrc from pg_proc where oid='material_private.worker_rpc(text,text,jsonb)'::regprocedure")
    run(definition)
    run(migration)
    assert run("select proacl::text from pg_proc where oid='material_private.java_worker_meter(text,text,text,jsonb)'::regprocedure") == acl_before
    assert meter("settle", old, amount=1234, provider_id="old_receipt")["status"] == "settled"
    assert meter("reserve", new, model="deepseek-v4.1-flash", api_key_id=17)["status"] == "reserved"
    run(f"set role anon; select material_private.record_model_interaction('worker-test-secret','{job['id']}',"
        f"'{job['lease']}','{new}','deepseek-v4.1-flash','input','','started',null)")
    meter("reserve", "o2x1_" + uuid.uuid4().hex, model="gpt-image-2", api_key_id=17, ok=False)
    assert meter("settle", new, amount=1234, provider_id="new_receipt")["status"] == "settled"
