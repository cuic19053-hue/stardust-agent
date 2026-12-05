"""Exercise direct Spring scheduler configuration with disposable Postgres/PostgREST.

Run with the same JDK, cached Docker images and STARDUST_TEST_CLOUD_JAR as
test_direct_receipts.py. pg_net records requests locally, including legacy URLs.
"""
import hashlib
import hmac
import json
import secrets
import sys
import threading
import uuid
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "server"), str(ROOT)]
from scripts.cloud_tracks_fixture import BACKEND, BUSINESS, OWNER, UID, VISITOR, Stack, expect, http

REVIEW = secrets.token_hex(32)
OPS = secrets.token_hex(32)
BILLING = secrets.token_hex(32)
SETTING = "STARDUST_SCHEDULER_PUBLIC_ORIGIN"
ORIGIN = "https://candidate.example.org:8443"
LEGACY = "https://agent.stardust.website"
REVIEW_CONFIG = "/api/admin/configure-review-scheduler"
BILLING_CONFIG = "/api/admin/configure-reconcile-scheduler"
REVIEW_TICK = "/api/reviews/internal/tick"
BILLING_TICK = "/api/admin/reconcile-usage"
REVIEW_AUTH = {"X-Review-Ops-Token": OPS}
BILLING_AUTH = {"X-Billing-Probe-Token": BILLING}


class SchedulerStack(Stack):
    def __init__(self, upgrade):
        super().__init__()
        self.upgrade = upgrade

    def schema(self):
        super().schema(before_scheduler=self.prepare_scheduler)

    def prepare_scheduler(self):
        self.sql(f"update public.workbench_backend_capability set secret_hash=sha256(convert_to('{BACKEND}','UTF8'))")
        self.sql(f"""insert into billing_private.worker_capability(secret_hash)
                     values(sha256(convert_to('{BILLING}','UTF8')))""")
        if self.upgrade:
            self.legacy_configure()

    def legacy_configure(self):
        self.sql(f"""set role anon;
            select public.proposal_review_configure('{BACKEND}','{REVIEW}',true);
            select public.billing_reconciliation_scheduler('{BACKEND}','{BILLING}')""")

    def jobs(self):
        return self.sql("select jobname, jobid from cron.job order by jobname")


class ReviewEngine(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.headers["X-Stardust-Engine"] == BUSINESS
        if self.path == "/internal/direct/engine-capabilities":
            result = {"preset_enabled": False}
        else:
            assert self.path == "/internal/direct/review-tick"
            result = {"delivery_id": body["delivery_id"]}
        reply = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)


def state(stack):
    return stack.sql("""select enabled, worker_hash is null, callback_origin,
        (select count(*) from cron.job),(select count(*) from vault.secrets),
        (select count(*) from net.requests) from review_private.config""")


def missing_origin(stack):
    before = state(stack)
    assert not stack.jobs()
    for endpoint, body, auth in [(REVIEW_CONFIG, {"enabled": True}, REVIEW_AUTH), (BILLING_CONFIG, {}, BILLING_AUTH)]:
        expect(http(stack.port, endpoint, body), 403)
        forged = {**auth, "Forwarded": "host=candidate.example.org;proto=https",
                  "X-Forwarded-Host": "candidate.example.org", "X-Forwarded-Proto": "https"}
        assert SETTING in expect(http(stack.port, endpoint, body, forged), 503)["detail"]
    assert state(stack) == before
    # A missing or invalid origin passed straight to the direct RPC must also fail closed.
    for origin in (None, "http://candidate.example.org", "https://user@candidate.example.org",
                   "https://127.0.0.1", "https://worker.local", ORIGIN + "/path", ORIGIN + "?q", ORIGIN + "#x"):
        for rpc, args in [
            ("proposal_review_configure_direct", dict(p_backend=BACKEND, p_worker=REVIEW, p_enabled=True)),
            ("billing_reconciliation_scheduler_direct", dict(p_backend_secret=BACKEND, p_worker_secret=BILLING)),
        ]:
            error = expect(http(stack.restport, "/rpc/" + rpc, {**args, "p_origin": origin}), 400)
            assert error["code"] == "22023"
    assert state(stack) == before
    assert expect(http(stack.port, REVIEW_CONFIG, {"enabled": False}, REVIEW_AUTH))["enabled"] is False
    print("PASS missing direct origin refuses both schedulers, no DB writes, review can still be disabled")


def dispatch(stack, origin):
    project, run = uuid.uuid4().hex, uuid.uuid4().hex
    stack.sql(f"""insert into projects(id,owner_id) values('{project}','{UID}');
        insert into review_private.runs(id,project_id,owner_id,key_hash,request_hash,fingerprint,snapshot,mode,model,graph_version,status)
        values('{run}','{project}','{UID}','key','req','fp','{{}}','rules','','proposal-review-cloud-v2','pending')""")
    for job in ("stardust-proposal-review", "stardust-billing-reconcile"):
        command = stack.sql(f"select command from cron.job where jobname='{job}'")
        assert REVIEW not in command and BILLING not in command
        stack.sql(command)
    rows = [json.loads(row) for row in stack.sql(
        "select row_to_json(q) from (select * from net.requests order by id desc limit 2) q order by id").splitlines()]
    assert [row["url"] for row in rows] == [origin + REVIEW_TICK, origin + BILLING_TICK]
    review, billing = rows
    for row in rows:
        assert BILLING not in str(row) and REVIEW not in str(row)
    def signature(key, data):
        return hmac.new(key.encode(), data.encode(), hashlib.sha256).hexdigest()
    delivery = review["body"]["delivery_id"]
    assert stack.sql(f"select run_id from review_private.deliveries where id='{delivery}'") == run
    rh, bh = review["headers"], billing["headers"]
    assert rh["x-review-signature"] == signature(REVIEW, f"stardust-review:{delivery}:{rh['x-review-timestamp']}")
    assert bh["x-billing-scheduler-signature"] == signature(BILLING, "stardust-billing-tick:" + bh["x-billing-scheduler-timestamp"])
    # Deliver the saved body/headers over loopback, never to the captured destinations.
    assert expect(http(stack.port, REVIEW_TICK, review["body"], rh))["delivery_id"] == delivery
    expect(http(stack.port, REVIEW_TICK, review["body"], {**rh, "x-review-signature": "bad"}), 403)
    expect(http(stack.port, BILLING_TICK, billing["body"], bh))
    assert stack.sql(f"select count(*) from billing_private.scheduler_ticks where tick={int(bh['x-billing-scheduler-timestamp'])}") == "1"
    expect(http(stack.port, BILLING_TICK, billing["body"], {**bh, "x-billing-scheduler-signature": "bad"}), 403)
    stack.sql(f"update review_private.runs set status='completed' where id='{run}'")


def direct_submission(stack, *, ready):
    auth = {"Authorization": "Bearer " + OWNER}
    caps = expect(http(stack.port, "/api/reviews/capabilities", headers=auth))
    assert caps["enabled"] is ready
    project = uuid.uuid4().hex
    stack.sql(f"""insert into projects(id,owner_id,sections_json)
        values('{project}','{UID}','{{"intro":"Fixture draft"}}')""")
    path = f"/api/projects/{project}/reviews"
    fp = expect(http(stack.port, path, headers=auth))["current_fingerprint"]
    body = {"mode": "rules", "idempotency_key": "fixture", "fingerprint": fp}
    expect(http(stack.port, path, body, {"Authorization": "Bearer " + VISITOR}), 404)
    count = stack.sql("select count(*) from net.requests")
    if ready:
        run = expect(http(stack.port, path, body, auth), 202)["id"]
        assert stack.sql("select url from net.requests order by id desc limit 1") == ORIGIN + REVIEW_TICK
        assert int(stack.sql("select count(*) from net.requests")) == int(count) + 1
        stack.sql(f"update review_private.runs set status='completed' where id='{run}'")
    else:
        expect(http(stack.port, path, body, auth), 503)
        assert stack.sql(f"select count(*) from review_private.runs where project_id='{project}'") == "0"
        assert stack.sql("select count(*) from net.requests") == count


def configured(stack):
    jobs = stack.jobs()
    assert len(jobs.splitlines()) == 2
    dispatch(stack, LEGACY)  # An already enabled queue survives the migration.
    direct_submission(stack, ready=False)
    for _ in range(2):
        expect(http(stack.port, REVIEW_CONFIG, {"enabled": True}, REVIEW_AUTH))
        expect(http(stack.port, BILLING_CONFIG, {}, BILLING_AUTH))
    assert stack.jobs() == jobs
    dispatch(stack, ORIGIN)
    direct_submission(stack, ready=True)
    stack.legacy_configure()
    assert stack.jobs() == jobs
    dispatch(stack, LEGACY)
    direct_submission(stack, ready=False)
    print("PASS upgrade, both signed callbacks, direct submission binding and legacy reconfiguration")


def main():
    for enable in (False, True):
        with ExitStack() as resources:
            engine = resources.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), ReviewEngine))
            thread = threading.Thread(target=engine.serve_forever, daemon=True)
            thread.start()
            resources.callback(thread.join)
            resources.callback(engine.shutdown)
            env = {"REVIEW_CONFIGURE_SECRET": OPS, "REVIEW_WORKER_SECRET": REVIEW,
                   "CLOUD_REVIEW_ENABLED": "true", "BILLING_DIAGNOSTIC_TOKEN": BILLING}
            if enable:
                env[SETTING] = ORIGIN + "/"
            stack = SchedulerStack(upgrade=enable)
            stack.start(resources, engine_port=engine.server_port, direct_env=env)
            if enable:
                configured(stack)
            else:
                missing_origin(stack)


if __name__ == "__main__":
    main()
