"""Exercise the real migration and RPC ACLs on disposable, network-isolated PostgreSQL."""
import json

from test_material_postgres import OTHER, ROOT, SUBMIT_SECRET, UID, as_user, hardened_sql, sql

JAVA = "isolated-java-fixture-capability-0123456789"
MIGRATIONS = ROOT / "supabase/migrations"
CAPABILITY = (MIGRATIONS / "20261205023100_java_submission_capability.sql").read_text()
ARGS = {
    "project_id": "p", "id": "1" * 32, "kind": "outline", "target": "", "idempotency": "pilot-first",
    "payload": {"project": {"id": "p", "state": {}}, "owner_id": UID,
                "base_revision": 0, "paid": True, "platform": True},
}


def prerequisites(run):
    run("create table public.workbench_credit_wallets(user_id uuid primary key,balance_micro_cny bigint);")
    run((MIGRATIONS / "20261204141022_retain_replaced_section_text.sql").read_text())
    run((MIGRATIONS / "20261205023000_innovation_task_admission.sql").read_text())


def admit(args=ARGS, key=JAVA, reserve=200000):
    return f"select public.material_admit_innovation_job('{json.dumps(args)}','{key}',{reserve});"


def apply(key=JAVA, *, dedicated=True):
    fn = "material_apply_innovation_job" if dedicated else "material_apply"
    args = {"project_id": "p", "id": ARGS["id"], "fields": {}}
    return f"select public.{fn}('{json.dumps(args)}','{key}');"


def test_java_capability_scope_balances_and_existing_rpc_revokes(hardened_sql):
    run = hardened_sql
    prerequisites(run)
    legacy = "select pg_get_functiondef(oid), proacl from pg_proc where oid=" \
             "'material_private.submission_authorized(text)'::regprocedure"
    before = run(legacy)
    run(CAPABILITY)
    assert run(legacy) == before
    assert run("select count(*) from material_private.java_submission_capability") == "0"
    run(as_user(admit()), ok=False)
    assert json.loads(run(as_user(admit(key=SUBMIT_SECRET)))) == {"insufficient_credits": True}
    run(f"insert into material_private.java_submission_capability(secret_hash) values (sha256(convert_to('{JAVA}','UTF8')))")
    for role in ["anon", "authenticated"]:
        run(f"set role {role}; select 1 from material_private.java_submission_capability;", ok=False)
        run(f"set role {role}; delete from material_private.java_submission_capability;", ok=False)
        run(f"set role {role}; select material_private.java_submission_authorized('fixture');", ok=False)
    for statement in [admit(), apply()]:
        run("set role anon; " + statement, ok=False)
        run("set role authenticated; " + statement, ok=False)
        run(as_user(statement, OTHER), ok=False)
    run(as_user(admit(key="wrong")), ok=False)
    run(as_user(admit(key="worker-test-secret")), ok=False)
    run("set role anon; select public.material_worker_rpc('" + JAVA + "','claim','{}');", ok=False)
    for action in ("raw", "submit", "cleanup_paths", "applied"):
        run(as_user(f"select public.material_jobs_api('{action}','{json.dumps(ARGS)}','{JAVA}')"), ok=False)

    # The other account's funded wallet cannot satisfy this caller's admission.
    run(f"insert into public.workbench_credit_wallets values('{OTHER}',200000);")
    assert json.loads(run(as_user(admit()))) == {"insufficient_credits": True}
    assert run("select count(*) from public.material_jobs") == "0"
    run(f"insert into public.workbench_credit_wallets values('{UID}',200000);")
    stale = {**ARGS, "payload": {**ARGS["payload"], "base_revision": 1}}
    assert json.loads(run(as_user(admit(stale)))) == {"conflict": True}
    for fn in ["public.material_jobs_api(text,jsonb,text)", "material_private.jobs_api(text,jsonb,text)",
               "material_private.innovation_admission(jsonb,text,bigint)"]:
        run(f"revoke execute on function {fn} from authenticated")
        run(as_user(admit()), ok=False)
        run(f"grant execute on function {fn} to authenticated")

    receipt = json.loads(run(as_user(admit())))
    assert receipt["id"] == ARGS["id"] and "payload" not in receipt
    assert run(f"select balance_micro_cny from public.workbench_credit_wallets where user_id='{UID}'") == "200000"
    run(f"update public.workbench_credit_wallets set balance_micro_cny=0 where user_id='{UID}'")
    assert json.loads(run(as_user(admit(key=SUBMIT_SECRET))))["id"] == ARGS["id"]
    assert json.loads(run(as_user(admit())))["id"] == ARGS["id"]
    run(as_user(apply()), ok=False)  # Pending is ineligible.
    run("update public.material_jobs set status='completed'")
    run(as_user(apply(dedicated=False)), ok=False)
    run(as_user(apply(key="wrong")), ok=False)
    for fn in ["public.material_apply(jsonb,text)", "material_private.apply_job(jsonb,text)"]:
        run(f"revoke execute on function {fn} from authenticated")
        run(as_user(apply()), ok=False)
        run(f"grant execute on function {fn} to authenticated")
    run("update public.material_jobs set trusted_submission=false")
    run(as_user(apply()), ok=False)
    run("update public.material_jobs set trusted_submission=true")
    run("""update public.projects set state_json='{"skill_id":"challenge-cup"}' where id='p'""")
    run(as_user(admit()), ok=False)
    run(as_user(apply()), ok=False)
    run("""update public.projects set state_json='{"skill_id":"innovation_research"}' where id='p';
           update public.material_jobs set payload=jsonb_set(payload,'{project,state,skill_id}','"challenge-cup"');""")
    run(as_user(admit()), ok=False)
    run(as_user(apply()), ok=False)
    run("update public.material_jobs set payload=payload #- '{project,state,skill_id}';")
    assert json.loads(run(as_user(apply())))["applied"] is True
    assert json.loads(run(as_user(apply(key=SUBMIT_SECRET, dedicated=False))))["applied"] is True
    assert run("select count(*) from public.material_jobs") == "1"
    # A direct scoped command must honor revocation of the dedicated public route.
    run("revoke execute on function public.material_admit_innovation_job(jsonb,text,bigint) from authenticated;")
    run(as_user(f"select material_private.innovation_admission('{json.dumps(ARGS)}','{JAVA}',200000);"), ok=False)
    marked = {**ARGS, "required_micro_cny": 200000}
    run(as_user(f"select public.material_jobs_api('innovation_submit','{json.dumps(marked)}','{JAVA}');"), ok=False)
    run("revoke execute on function public.material_apply_innovation_job(jsonb,text) from authenticated;")
    marked = {"project_id": "p", "id": ARGS["id"], "_innovation_apply": True}
    run(as_user(f"select public.material_apply('{json.dumps(marked)}','{JAVA}');"), ok=False)


def test_drift_blocks_every_ddl_change(hardened_sql):
    run = hardened_sql
    prerequisites(run)
    run("""do $$ begin execute replace(pg_get_functiondef(
      'material_private.jobs_api(text,jsonb,text)'::regprocedure),
      'unsupported type','unreviewed upstream change'); end $$;""")
    run(CAPABILITY, ok=False)
    assert run("select to_regclass('material_private.java_submission_capability') is null") == "t"


def test_java_apply_keeps_december_revision_history_order(hardened_sql):
    run = hardened_sql
    prerequisites(run)
    run(CAPABILITY)
    run(f"insert into material_private.java_submission_capability(secret_hash) values (sha256(convert_to('{JAVA}','UTF8')))")
    run("""update public.projects set state_json='{"outline_confirmed":true}',
           outline_json='[{"id":"abstract"}]' where id='p'""")
    revision = int(run("select material_revision from public.projects where id='p'"))
    args = {**ARGS, "kind": "section", "target": "abstract",
            "payload": {**ARGS["payload"], "platform": False, "base_revision": revision}}
    assert json.loads(run(as_user(admit(args, reserve=0))))["status"] == "pending"
    run("""update public.material_jobs set status='completed',result='{"content":"new"}'""")
    args = {"project_id": "p", "id": ARGS["id"], "fields": {"sections": {"abstract": "new"}}}
    apply_section = as_user(f"select public.material_apply_innovation_job('{json.dumps(args)}','{JAVA}');")
    assert json.loads(run(apply_section))["applied"] is True
    assert json.loads(run(apply_section))["applied"] is True
    history = run(as_user("select source from public.material_revisions where project_id='p' order by id"))
    assert history.splitlines() == ["before_replacement", "ai_generated"]
