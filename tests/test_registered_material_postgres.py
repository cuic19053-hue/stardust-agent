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


def test_purchase_coverage_for_job_generation_and_standalone_images(previous_release):
    run = previous_release
    run(SCOPE)
    for suffix in ("workbench_backend_capability", "workbench_free_chats_policy",
                   "workbench_nonblocking_reconciliation", "workbench_direct_fallback",
                   "java_user_meter_capability", "java_material_worker_meter",
                   "prepare_purchase_entitlements", "grant_purchase_entitlements",
                   "meter_purchased_project_generation", "deliver_purchased_entitlements", "purchase_order_lifecycle"):
        run(next(MIGRATIONS.glob("*_" + suffix + ".sql")).read_text())
    capability = "b" * 64
    run(f"insert into purchase_private.backend_capability(secret_hash) values (sha256(convert_to('{capability}','UTF8')))")

    def transaction():
        return "o2x1_" + uuid.uuid4().hex

    def image(project, request, uid=UID, secret=JAVA, ok=True):
        result = run(as_user(f"select public.workbench_reserve_project_image('{secret}',"
                             f"'{project}','{request}',17)", uid), ok=ok)
        return json.loads(result) if result else None

    def backend(action, args, *, uid=UID, secret=capability, ok=True):
        data = json.dumps(args)
        command = f"select public.workbench_purchase_backend('{secret}', '{action}', '{data}')"
        return run(as_user(command, uid) if uid else "set role anon; " + command, ok=ok)

    def order(action, args, *, uid=None, secret=capability, ok=True):
        data = json.dumps(args)
        command = f"select public.workbench_purchase_order_backend('{secret}', '{action}', '{data}')"
        result = run(as_user(command, uid) if uid else "set role anon; " + command, ok=ok)
        return json.loads(result) if result else None

    def open_order(key, product, *, uid=UID, project=None, ok=True):
        return order("create", dict(request_key=key, product=product, project_id=project), uid=uid, ok=ok)

    def confirm(item, receipt, amount, *, secret=capability, ok=True):
        return order("confirm_payment", dict(order_id=item["id"], payment_id=receipt, amount_fen=amount),
                     secret=secret, ok=ok)

    def request_refund(item, ok=True):
        return order("request_refund", dict(order_id=item["id"]), ok=ok)

    def refund(item, receipt, amount, *, payment_id=None, ok=True):
        return order("confirm_refund", dict(order_id=item["id"], refund_request_id=item["refund_request_id"],
                     payment_id=payment_id or item["payment_id"], refund_id=receipt, amount_fen=amount), ok=ok)

    def workspace(action, project=None, *, uid=UID, ok=True):
        arg = "null" if project is None else f"'{project}'"
        result = run(as_user(f"select public.workbench_shared_workspace('{action}',{arg})", uid), ok=ok)
        return json.loads(result) if result else None

    def state(uid=UID):
        return json.loads(run(as_user("select public.workbench_purchase_entitlements()", uid)))

    def wallet():
        return run(f"select balance_micro_cny || '|' || total_spent_micro_cny "
                   f"from workbench_credit_wallets where user_id='{UID}'")

    run(f"select workbench_grant_payment_credits('{UID}','purchase-coverage-fixture',3000000)")
    image("other", transaction(), ok=False)
    image("p", transaction(), secret="invalid", ok=False)
    run(as_user(f"select purchase_private.reserve_project_usage('{UID}','p','{transaction()}',"
                "'gpt-image-2',2000000,17)"), ok=False)
    standard = transaction()
    assert not image("p", standard).get("purchase_covered")
    assert wallet() == "1000000|0"
    run(f"select workbench_refund_usage('{standard}','provider_error')")
    assert wallet() == "3000000|0"

    backend("check", {}, uid=None, secret="bad", ok=False)
    assert backend("check", {}, uid=None) == "ready"
    assert order("check", {})["status"] == "ready"
    order("check", {}, secret="bad", ok=False)
    open_order("other-project", "complete_project", project="other", ok=False)
    open_order("unrecognized", "wrong", ok=False)
    with ThreadPoolExecutor(max_workers=2) as pool:
        one, retry = list(pool.map(lambda _: open_order("one", "complete_project", project="p"), range(2)))
    assert one == retry and one["status"] == "pending_payment" and one["price_fen"] == 990
    open_order("one", "five_projects", ok=False)
    run(as_user(f"select public.workbench_purchase_order('{one['id']}')", OTHER), ok=False)
    assert json.loads(run(as_user("select public.workbench_purchase_orders()"))) == [one]
    assert run("select count(*) from purchase_private.entitlements") == "0"
    request_refund(one, ok=False)
    confirm(one, "payment-one", 989, ok=False)
    confirm(one, "payment-one", 990, secret="wrong", ok=False)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: confirm(one, "payment-one", 990), range(2)))
    assert results[0] == results[1] and results[0]["status"] == "paid"
    confirm(one, "payment-different", 990, ok=False)
    paid_image = transaction()
    assert image("p", paid_image)["purchase_covered"]
    image("p", paid_image, ok=False)
    assert wallet() == "3000000|0"
    settle = f"select workbench_settle_usage('{paid_image}',2500000,'provider_image')"
    assert json.loads(run(settle))["status"] == "settled"
    assert json.loads(run(settle))["duplicate"]
    run(f"select workbench_settle_usage('{paid_image}',1,'provider_image')", ok=False)
    assert run(f"select actual_micro_cny || '|' || purchase_provider_cost_micro_cny "
               f"from workbench_usage_events where request_id='{paid_image}'") == "0|2500000"
    assert wallet() == "3000000|0"

    run("""update projects set state_json='{"skill_id":"challenge-cup","outline_confirmed":true}',
           outline_json='[{"id":"abstract"}]' where id='p'""")
    hardened_call(run, "submit", new_task(run, "challenge-cup", "included-text"))
    job = worker(run, "claim")

    def meter(action, request, **fields):
        data = json.dumps({"id": job["id"], "lease": job["lease"], "request_id": request, **fields})
        output = run(f"set role anon; select public.material_java_worker_meter('worker-test-secret','{JAVA}',"
                     f"'{action}','{data}')")
        return json.loads(output)

    included_text = transaction()
    assert meter("reserve", included_text, model="deepseek-v4-flash", api_key_id=17)["purchase_covered"]
    assert meter("settle", included_text, amount=220000, provider_id="provider_text")["status"] == "settled"
    worker(run, "finish", job, status="completed", result={})
    assert wallet() == "3000000|0"

    pack = open_order("pack", "five_projects")
    assert pack["status"] == "pending_payment" and pack["price_fen"] == 3990
    assert state()["available_projects"] == 0
    confirm(pack, "payment-one", 3990, ok=False)
    assert confirm(pack, "payment-pack", 3990)["status"] == "paid"
    assert state()["five_projects_purchased"] and state()["available_projects"] == 5
    run(f"insert into projects(id,owner_id) values('extra','{UID}')")
    first = transaction()
    assert image("extra", first)["purchase_covered"]
    assert image("extra", transaction())["purchase_covered"]
    assert state()["available_projects"] == 4
    assert run("select count(*) from purchase_private.project_bindings where project_id='extra'") == "1"
    assert json.loads(run(f"select workbench_refund_usage('{first}','provider_error')"))["purchase_covered"]
    assert wallet() == "3000000|0"

    one_refund = request_refund(one)
    assert one_refund["status"] == "refund_pending"
    assert one_refund == request_refund(one)
    assert run("select status from purchase_private.entitlements where payment_event_id='alipay:payment-one'") == "active"
    refund(one_refund, "refund-one", 989, ok=False)
    refund(one_refund, "refund-one", 990, payment_id="payment-pack", ok=False)
    assert refund(one_refund, "refund-one", 990)["status"] == "refunded"
    assert refund(one_refund, "refund-one", 990)["status"] == "refunded"
    refund(one_refund, "different-refund", 990, ok=False)
    assert confirm(one, "payment-one", 990)["status"] == "refunded"
    assert refund(request_refund(pack), "refund-pack", 3990)["status"] == "refunded"
    assert state()["available_projects"] == 0
    assert not image("extra", transaction()).get("purchase_covered")

    lifetime = open_order("lifetime", "shared_lifetime", uid=OTHER)
    assert lifetime["status"] == "pending_payment" and lifetime["price_fen"] == 19990
    assert confirm(lifetime, "payment-lifetime", 19990)["status"] == "paid"
    assert image("other", transaction(), uid=OTHER)["purchase_covered"]
    assert run(f"select count(*) from workbench_credit_transactions where user_id='{OTHER}'") == "0"
    second = open_order("lifetime-second", "shared_lifetime")
    assert confirm(second, "payment-lifetime-second", 19990)["status"] == "paid"
    workspace("publish", "other", ok=False)
    assert workspace("publish", "p")["published"]
    assert workspace("read", "p", uid=OTHER)["sections"]["abstract"] == "old"
    run("update projects set sections_json='{\"abstract\":\"unpublished revision\"}' where id='p'")
    assert workspace("read", "p", uid=OTHER)["sections"]["abstract"] == "old"
    assert refund(request_refund(second), "refund-lifetime-second", 19990)["status"] == "refunded"
    workspace("list", ok=False)
    workspace("read", "p", ok=False)
    image("other", transaction(), uid=UID, ok=False)
    assert workspace("read", "p", uid=OTHER)["title"]
    assert workspace("withdraw", "p")["withdrawn"]
    assert workspace("list", uid=OTHER)["items"] == []

    run(f"insert into projects(id,owner_id) values('transient','{UID}')")
    unavailable = open_order("transient", "complete_project", project="transient")
    run("delete from public.projects where id='transient'")
    assert confirm(unavailable, "payment-transient", 990)["status"] == "fulfillment_failed"
    assert run("select count(*) from purchase_private.entitlements where payment_event_id='alipay:payment-transient'") == "0"
    assert refund(request_refund(unavailable), "refund-transient", 990)["status"] == "refunded"

    run(next(MIGRATIONS.glob("*_redeem_single_project_cards.sql")).read_text())
    card = run("select purchase_private.issue_single_project_card()")
    redeemed = run(as_user(f"select public.workbench_redeem_single_project_card('{card}','p')"))
    assert json.loads(redeemed) == {"project_id": "p", "duplicate": False}
    assert image("p", transaction())["purchase_covered"]
    hardened_call(run, "submit", new_task(run, "challenge-cup", "card-text"))
    job = worker(run, "claim")
    assert meter("reserve", transaction(), model="deepseek-v4-flash", api_key_id=17)["purchase_covered"]

    assert run(f"select purchase_private.refund_single_project_card('{card}','storefront-card-refund')") == "refunded"
    run(f"select workbench_grant_payment_credits('{UID}','card-refund-meter-fixture',10000000)")
    assert not image("p", transaction()).get("purchase_covered")
    assert not meter("reserve", transaction(), model="deepseek-v4-flash", api_key_id=17).get("purchase_covered")


def test_membership_flag_enforces_project_admission_and_trial_budget(previous_release):
    run = previous_release
    run(SCOPE)
    for suffix in ("workbench_backend_capability", "workbench_free_chats_policy",
                   "workbench_nonblocking_reconciliation", "workbench_direct_fallback",
                   "java_user_meter_capability", "java_material_worker_meter",
                   "prepare_purchase_entitlements", "grant_purchase_entitlements",
                   "meter_purchased_project_generation", "deliver_purchased_entitlements"):
        run(next(MIGRATIONS.glob(f"*_{suffix}.sql")).read_text())
    # Install the existing receipt and capability functions without loading the
    # separate journal schema. This fixture exercises the production meter RPCs.
    receipts = (MIGRATIONS / "20261205023600_java_user_meter_receipts.sql").read_text()
    run(receipts.split("-- Old Python instances", 1)[0] + "commit;")
    run(next(MIGRATIONS.glob("*_membership_checkout.sql")).read_text())

    def reserve(project, ok=True):
        return run(as_user(f"select workbench_reserve_project_text('{JAVA}','{project}',"
                           f"'o2x1_{uuid.uuid4().hex}','deepseek-v4-flash',17)"), ok=ok)

    def trial(operation, refund=False):
        return run(as_user(f"select workbench_java_trial('{operation}',{str(refund).lower()},'{JAVA}')"))

    assert run(as_user("select workbench_membership_project_admission('p')")) == "t"
    run("update purchase_private.membership_runtime set enabled=true,trial_daily_micro_cny=200000")
    assert run(as_user("select workbench_membership_project_admission('p')")) == "f"
    reserve("p", ok=False)
    assert run("select count(*) from workbench_usage_events") == "0"
    run(f"select purchase_private.grant_payment('paid-p','{UID}','complete_project',990,'p',null)")
    assert run(as_user("select workbench_membership_project_admission('p')")) == "t"
    assert json.loads(reserve("p"))["purchase_covered"] is True
    assert json.loads(run(as_user("select workbench_purchase_entitlements('p')")))["membership_tier"] == "complete_project"

    run(f"insert into workbench_credit_wallets(user_id,free_chat_count) values('{UID}',3) "
        "on conflict(user_id) do update set free_chat_count=3")
    first, second = uuid.uuid4().hex, uuid.uuid4().hex
    assert trial(first) == "2"
    assert trial(first) == "2"
    assert trial(second) == "-1"
    assert run(as_user(f"select workbench_membership_finish_trial('{first}','{JAVA}')")) == "t"
    assert trial(second) == "-1"  # Daily capacity is still reserved.
    assert trial(first, True) == "3"
    assert trial(first, True) == "3"
    assert trial(second) == "2"
    assert run("select allocated_micro_cny from purchase_private.trial_budget_days") == "200000"
