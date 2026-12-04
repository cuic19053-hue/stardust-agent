"""Lost-response recovery through the real material RPCs and credit ledger."""
import json
import os
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from test_java_submission_capability import CAPABILITY, JAVA, MIGRATIONS, prerequisites
from test_material_postgres import OTHER, SUBMIT_SECRET, UID, as_user, hardened_call, hardened_sql, sql, worker


RECOVERY = (MIGRATIONS / "20261205023200_innovation_request_recovery.sql").read_text()
WRAPPER = "public.material_jobs_api(text,jsonb,text)"


@pytest.fixture(autouse=True)
def hosted_postgres(monkeypatch):
    # The full pytest job runs before CI's separate, file-listed SQL suite.
    if os.environ.get("GITHUB_ACTIONS") == "true" and "RUN_POSTGRES_POLICY_TESTS" not in os.environ:
        image = "postgres:15-alpine"
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True, timeout=10).returncode:
            subprocess.run(["docker", "pull", image], check=True, timeout=120)
        monkeypatch.setenv("RUN_POSTGRES_POLICY_TESTS", "1")


def admission(args, secret=JAVA, required=200000):
    payload = json.dumps(args).replace("'", "''")
    return f"select public.material_admit_innovation_job('{payload}','{secret}',{required})"


def args_for(key, revision, *, kind="section", target="abstract"):
    model = kind == "section"
    return {"project_id": "p", "id": uuid.uuid4().hex, "kind": kind, "target": target, "idempotency": key,
            "payload": {"owner_id": UID, "project": {"id": "p", "state": {"skill_id": "innovation-research"}},
                        "base_revision": revision, "platform": model, "paid": model}}


def test_concurrent_receipts_recover_one_debit(hardened_sql):
    run = hardened_sql
    run("create role service_role")
    for name in ("20261011173308_workbench_credit_ledger.sql", "20261122065513_restrict_worker_to_trusted_material_jobs.sql",
                 "20261204141022_retain_replaced_section_text.sql", "20261205023000_innovation_task_admission.sql"):
        run((MIGRATIONS / name).read_text())
    run(CAPABILITY)
    # Preserve customized ACLs (including a revoke) and all attributes except the replaced body.
    run(f"create role receipt_reader; grant execute on function {WRAPPER} to receipt_reader; "
        f"revoke execute on function {WRAPPER} from authenticated")
    attributes = ("select to_jsonb(p)-'prosrc'-'proargdefaults',pg_get_function_arguments(p.oid) "
                  f"from pg_proc p where p.oid='{WRAPPER}'::regprocedure")
    before = run(attributes)
    run(RECOVERY)
    assert run(attributes) == before
    run(as_user("select public.material_jobs_api('list','{\"project_id\":\"p\"}')"), ok=False)
    run(f"grant execute on function {WRAPPER} to authenticated")
    run(f"insert into material_private.java_submission_capability values(true,sha256(convert_to('{JAVA}','UTF8')));"
        f"select workbench_grant_payment_credits('{UID}','request-recovery-wallet',200000);")
    run("""update public.projects set state_json='{"outline_confirmed":true}',
           outline_json='[{"id":"abstract"}]' where id='p'""")
    revision = int(run("select material_revision from projects where id='p'"))

    def submit(key, rev=revision, **kw):
        args = args_for(key, rev, **kw)
        return json.loads(run(as_user(admission(args, required=200000 if args["payload"]["paid"] else 0))))

    def find(key):
        return hardened_call(run, "find", {"project_id": "p", "idempotency": key}, secret=None)

    older = submit("export", kind="export", target="")
    gate = Barrier(2)

    def race(key):
        gate.wait(5)
        return submit(key)

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(race, ["A", "B"])
    job_id = first["id"]
    assert first == second
    assert not {"idempotency", "trusted_submission", "lease", "calls", "payload"} & first.keys()
    canonical = run(f"select idempotency from material_jobs where id='{job_id}'")
    alias = "B" if canonical == "A" else "A"
    assert run("select request_key from material_private.innovation_request_aliases") == alias
    assert find(alias) == find(canonical) == first
    # Exact keys have priority even when the retry's target matches an older active job.
    for key in [canonical, alias]:
        assert submit(key, kind="export", target="") == first
    hardened_call(run, "cancel", {"project_id": "p", "id": older["id"]}, secret=None)

    claim = worker(run, "claim")
    assert claim["id"] == job_id
    usage_id = "o2x1_" + uuid.uuid4().hex
    assert worker(run, "reserve", claim, request_id=usage_id, model="deepseek-v4-flash", api_key_id=17)["status"] == "reserved"
    assert worker(run, "settle", claim, request_id=usage_id, amount=983, provider_id="fixture_receipt")["status"] == "settled"
    worker(run, "finish", claim, status="completed", result={"section_id": "abstract", "content": "synthetic draft"})
    run("update projects set title='edited' where id='p'")
    current = int(run("select material_revision from projects where id='p'"))
    assert current > revision
    final = hardened_call(run, "get", {"project_id": "p", "id": job_id}, secret=None)
    assert final["status"] == "completed"
    assert find(alias) == submit(alias) == submit(canonical) == final
    assert submit("C", current) == {"insufficient_credits": True}
    assert find("C") is None and worker(run, "claim") is None
    assert run(f"select balance_micro_cny,total_spent_micro_cny from workbench_credit_wallets where user_id='{UID}'") == "199017|983"
    assert run("select count(*) from workbench_usage_events") == "1"
    run(f"select workbench_grant_payment_credits('{UID}','intentional-new-job',1000)")
    new = submit("C", current)
    assert new["id"] != job_id and new["status"] == "pending"
    assert submit(alias) == final
    assert find("C") == new
    run(f"delete from material_jobs where id='{job_id}'")
    assert find(alias) is None
    assert run("select count(*) from material_private.innovation_request_aliases") == "0"


def test_alias_scope_and_rpc_revokes(hardened_sql):
    run = hardened_sql
    prerequisites(run)
    run(CAPABILITY)
    run(RECOVERY)
    run(f"insert into material_private.java_submission_capability values(true,sha256(convert_to('{JAVA}','UTF8')))")
    args = args_for("first", 0, kind="export", target="")
    submitted = json.loads(run(as_user(admission(args, required=0))))
    args["idempotency"] = "secondary"
    retry = admission(args, required=0)
    assert json.loads(run(as_user(retry))) == submitted
    lookup = "select public.material_jobs_api('find','{\"project_id\":\"p\",\"idempotency\":\"secondary\"}')"
    assert json.loads(run(as_user(lookup))) == submitted
    for role in ["anon", "authenticated"]:
        assert run(f"select has_table_privilege('{role}','material_private.innovation_request_aliases','select,insert,update,delete')") == "f"
    run(as_user(admission(args, secret="wrong", required=0)), ok=False)
    run(as_user(lookup, OTHER), ok=False)
    run(as_user(retry, OTHER), ok=False)
    for routine in [WRAPPER, "material_private.jobs_api(text,jsonb,text)",
                    "public.material_admit_innovation_job(jsonb,text,bigint)", "material_private.innovation_admission(jsonb,text,bigint)"]:
        run(f"revoke execute on function {routine} from authenticated")
        run(as_user(retry), ok=False)
        run(as_user(f"select material_private.innovation_request_receipt('innovation_submit','{json.dumps(args)}','{JAVA}')"), ok=False)
        run(f"grant execute on function {routine} to authenticated")
    for change in ["update projects set state_json='{\"skill_id\":\"challenge-cup\"}' where id='p'",
                   "update material_jobs set trusted_submission=false",
                   """update material_jobs set payload=jsonb_set(payload,'{project,state,skill_id}','"challenge-cup"')"""]:
        # Independent transactions model a changed track or an ineligible stored receipt.
        # Owner-only fixture writes use a separate session from the public RPC.
        run(change)
        assert run(as_user(lookup)) == ""
        run(as_user(retry), ok=False)
        run(f"""update projects set state_json='{{}}' where id='p'; update material_jobs set trusted_submission=true,
                payload=jsonb_set(payload,'{{project,state}}','{{}}') where id='{submitted["id"]}'""")


def test_existing_nonpilot_jobs_keep_their_rpc_contract(hardened_sql):
    run = hardened_sql
    prerequisites(run)
    run(CAPABILITY)
    run("""update projects set state_json='{"skill_id":"challenge-cup"}' where id='p'""")
    rev = int(run("select material_revision from projects where id='p'"))
    args = args_for("legacy", rev, kind="export", target="")
    args["payload"]["project"]["state"] = {"skill_id": "challenge-cup"}
    legacy = hardened_call(run, "submit", args, secret=SUBMIT_SECRET)
    ids = {"project_id": "p", "id": legacy["id"]}
    raw = hardened_call(run, "raw", ids, secret=SUBMIT_SECRET)
    # An existing scoped reader may have EXECUTE independently of authenticated.
    run(f"create role existing_reader; grant usage on schema material_private to existing_reader; "
        f"grant execute on function {WRAPPER},material_private.jobs_api(text,jsonb,text) to existing_reader")
    prefix = f"set role existing_reader; set request.jwt.claim.sub='{UID}'; "
    missing = prefix + """select public.material_jobs_api('find','{"project_id":"p","idempotency":"missing"}')"""
    assert run(missing) == ""
    run(RECOVERY)
    assert hardened_call(run, "raw", ids, secret=SUBMIT_SECRET) == raw
    assert hardened_call(run, "get", ids, secret=None) == legacy
    assert hardened_call(run, "find", {"project_id": "p", "idempotency": "legacy"}, secret=None) == legacy
    assert hardened_call(run, "submit", args, secret=SUBMIT_SECRET) == legacy
    assert run(missing) == ""
    assert json.loads(run(prefix + f"select public.material_jobs_api('get','{json.dumps(ids)}')")) == legacy
    assert run("select count(*) from material_private.innovation_request_aliases") == "0"


def test_recovery_rejects_changed_public_wrapper(hardened_sql):
    run = hardened_sql
    prerequisites(run)
    run(CAPABILITY)
    run(f"alter function {WRAPPER} strict")
    run(RECOVERY, ok=False)
    assert run("select to_regclass('material_private.innovation_request_aliases') is null") == "t"
