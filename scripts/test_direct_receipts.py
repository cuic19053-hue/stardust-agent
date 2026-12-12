"""Offline receipt delivery and reconciliation through Spring, PostgREST and PostgreSQL.

Build cloud-business/pom.xml with Maven, put JDK 17+ on PATH and cache the Docker
images named in cloud_tracks_fixture.py. With Chromium (CHROME_BIN) and the test
dependencies installed, run python scripts/test_direct_receipts.py. An isolated
build can be selected with STARDUST_TEST_CLOUD_JAR.
Uses the Python engine-only receipt writer. All provider values and credentials
are synthetic. No model, payment provider or remote database is contacted.
"""
import json
import os
import secrets
import shutil
import socket
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import httpx
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "server"), str(ROOT)]
from proposal import cloud_business
from proposal.direct_receipt_recovery import capture_cloud
from scripts.cloud_tracks_fixture import (
    BACKEND, BUSINESS, JAVA_SUBMIT, OTHER, OWNER, UID, VISITOR, WORKER, WORKER_TRANSPORT,
    RegisteredUserStack, expect, http,
)
from scripts.test_rag_postgrest import jwt

MODEL = "deepseek-v4-flash"
CREDIT = 1_000_000
REVIEW_WORKER = secrets.token_hex(32)
OPERATOR = secrets.token_hex(32)
DASHBOARD = secrets.token_hex(24)


@dataclass
class Charge:
    kind: str
    owner: str
    token: str
    amount: int

    def __post_init__(self):
        self.job = "" if self.kind == "user" else uuid.uuid4().hex
        self.lease = "" if not self.job else uuid.uuid4().hex
        self.request = "o2x1_" + uuid.uuid4().hex
        self.provider = "deepseek_fixture_" + uuid.uuid4().hex
        self.worker = {"material": WORKER, "review": REVIEW_WORKER}.get(self.kind, "")

    @property
    def path(self):
        return "/v1/engine/receipt" if not self.job else "/v1/worker/receipt/" + self.kind

    def capture(self):
        return capture_cloud("", "", self.owner, self.request, self.amount, self.provider, False,
                             token=self.token if not self.job else None, kind=self.kind,
                             job=self.job, worker=self.worker)

    def body(self):
        body = dict(request_id=self.request, amount=self.amount, provider_id=self.provider, review_only=False)
        if self.job:
            body.update(id=self.job, owner=self.owner)
        return body

    def reserve(self, db):
        # Seed only the already-admitted job/lease. Real meter RPCs allocate and bind its request.
        project = uuid.uuid4().hex
        db(f"insert into projects(id, owner_id) values('{project}', '{self.owner}')")
        args = dict(id=self.job, lease=self.lease, request_id=self.request, api_key_id=17, model=MODEL)
        if self.kind == "material":
            db(f"""insert into material_jobs(id,project_id,owner_id,kind,target,idempotency,payload,
                       status,lease,lease_until,trusted_submission)
                   values('{self.job}','{project}','{self.owner}','outline','outline','fixture',
                       '{{"paid":true,"platform":true}}','running','{self.lease}',now()+interval '1 minute',true)""")
            def meter(action):
                return json.loads(db(f"""set role anon; select material_java_worker_meter(
                    '{WORKER}','{JAVA_SUBMIT}','{action}','{json.dumps(args)}')"""))
            assert meter("reserve")["status"] == "reserved"
            assert meter("switch") is True
            table = "material_jobs"
        else:
            if self.kind == "review":
                db(f"""insert into review_private.runs(id,project_id,owner_id,key_hash,request_hash,
                           fingerprint,snapshot,mode,model,graph_version,status,lease,lease_until,model_state)
                       values('{self.job}','{project}','{self.owner}','key','request','fingerprint','{{}}',
                           'model','{MODEL}','proposal-review-cloud-v3','running','{self.lease}',
                           now()+interval '1 minute','started')""")
                result = db(f"""set role anon; select proposal_review_worker('{REVIEW_WORKER}',
                           'reserve','{json.dumps(args)}')""")
                table = "review_private.runs"
            else:
                result = db(f"select workbench_reserve_usage('{self.owner}','{self.request}','{MODEL}',200000,17)")
            assert json.loads(result)["status"] == "reserved"
            kind = self.kind if self.job else ""
            caller = "set role anon;" if self.job else (
                f"""set role authenticated; set request.jwt.claims='{{"sub":"{self.owner}"}}';""")
            assert db(f"""{caller} select workbench_switch_to_direct('{BACKEND}','{self.owner}','{self.request}',
                          17,'{kind}','{self.job}','{self.lease}')""") == "t"
        if self.kind == "review":
            # The active chapter advances before the delayed receipt for its predecessor arrives.
            for action, extra in [("model_result", {"result": {}}), ("model_begin", {"part": 1})]:
                db(f"""set role anon; select proposal_review_worker('{self.worker}','{action}',
                       '{json.dumps({**args, **extra})}')""")
            assert db(f"""select r.usage_request_id is null and p.usage_request_id='{self.request}'
                          from review_private.runs r join review_private.model_parts p on p.run_id=r.id
                          where r.id='{self.job}' and p.part=0""") == "t"
        if self.job:
            db(f"update {table} set lease_until=now()-interval '1 minute' where id='{self.job}'")


@contextmanager
def withheld_response(stack, path, *, forward):
    """Hold one loopback response until the client deadline, optionally after a real commit."""
    observed = []
    release = threading.Event()
    reached = threading.Event()

    class Delay(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == path
            if forward:
                headers = {k: self.headers[k] for k in ("Authorization", "X-Stardust-Business",
                           "X-Billing-Probe-Token", "X-Billing-Scheduler-Mode") if k in self.headers}
                observed.append(http(stack.port, path, body, headers))
            reached.set()
            release.wait(timeout=12)

    with ThreadingHTTPServer(("127.0.0.1", 0), Delay) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", observed
            assert reached.wait(25), "timeout fixture did not finish forwarding"
        finally:
            release.set()
            server.shutdown()
            thread.join()


def assert_capture_timeout(stack, c, forward):
    with withheld_response(stack, c.path, forward=forward) as (url, observed):
        # Use the real engine writer and HTTP transport, shortening only the client read deadline.
        with patch.dict(os.environ, {"STARDUST_BUSINESS_URL": url}), httpx.Client(timeout=1, trust_env=False) as client:
            with patch.object(cloud_business, "_client", client):
                try:
                    c.capture()
                except cloud_business.CloudBusinessError as exc:
                    assert exc.status == 503
                else:
                    raise AssertionError("receipt unexpectedly acknowledged")
    assert observed == ([(200, "saved")] if forward else [])


def browser_admin_request(stack, user, token):
    origin = f"http://127.0.0.1:{stack.port}"
    # Reconstruct the existing SDK session for this newly seeded account.
    storage_key = "sb-127-auth-token"
    session = {"access_token": token, "refresh_token": "fixture-refresh", "token_type": "bearer",
               "expires_in": 600, "expires_at": int(time.time()) + 600,
               "user": {"id": user, "email": "offline-fresh@example.edu.cn", "aud": "authenticated"}}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROME_BIN") or shutil.which("google-chrome"),
                                     args=["--disable-background-networking", "--proxy-server=http://127.0.0.1:9"])
        try:
            context = browser.new_context(service_workers="block", storage_state={"cookies": [], "origins": [
                {"origin": origin, "localStorage": [{"name": storage_key, "value": json.dumps(session)}]}]})
            context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/")
                          else route.abort())
            page = context.new_page()
            with page.expect_response(lambda r: r.url == origin + "/api/user/balance" and r.status == 200):
                page.goto(origin)
            # Invoke the page's registered refresh handler even when its dialog is hidden.
            with page.expect_response(origin + "/api/admin/usage-details") as response:
                page.locator("#refreshUsageBtn").dispatch_event("click")
            assert response.value.status == 403
            headers = response.value.request.all_headers()
            assert headers.get("authorization") == "Bearer " + token and "x-admin-token" not in headers
        finally:
            browser.close()


def admin_access(stack):
    fresh = str(uuid.uuid4())
    stack.sql(f"insert into auth.users(id,email) values('{fresh}','offline-fresh@example.edu.cn')")
    token = jwt(fresh)
    session = {"Authorization": "Bearer " + token}
    report = "/api/admin/usage-details"
    wallet = expect(http(stack.port, "/api/user/balance", headers=session))
    assert (wallet["user_id"], wallet["billing_mode"], wallet["free_chats_remaining"]) == (fresh, "trial", 3)
    expect(http(stack.port, report, headers={"X-Admin-Token": DASHBOARD}), 401)
    expect(http(stack.port, report, headers=session), 403)
    expect(http(stack.port, report, headers={**session, "X-Admin-Token": "invalid"}), 403)
    projects = {}
    for user, label in [(fresh, "mine"), (OTHER, "foreign")]:
        project = uuid.uuid4().hex
        projects[label] = project
        stack.sql(f"""insert into projects(id,owner_id,title) values('{project}','{user}','{label}');
                      insert into token_usages(project_id,model,total_tokens) values('{project}','fixture',23);
                      insert into workbench_model_interactions(request_id,user_id,project_id,model,output_text,status)
                        values('o2x1_{uuid.uuid4().hex}','{user}','{project}','fixture','{label}','completed')""")
    for endpoint in ("usage", "token-stats", "model-interactions"):
        expect(http(stack.port, f"/api/projects/{projects['foreign']}/{endpoint}", headers=session), 404)
        data = expect(http(stack.port, f"/api/projects/{projects['mine']}/{endpoint}", headers=session))
        if endpoint == "model-interactions":
            assert [row["output_text"] for row in data["items"]] == ["mine"]
        else:
            assert (data["project_id"], data["stats"]["grand_total_tokens"]) == (projects["mine"], 23)
    stats = expect(http(stack.port, "/api/token-stats", headers=session))["stats"]
    assert (stats["grand_total_tokens"], stats["call_count"]) == (23, 1)
    result = expect(http(stack.port, report, headers={**session, "X-Admin-Token": DASHBOARD}))
    assert result["stats"]["grand_total_tokens"] == 23 and result["stats"]["call_count"] == 1
    assert [row["project_title"] for row in result["logs"]] == ["mine"]
    browser_admin_request(stack, fresh, token)
    print("PASS fresh-user browser report 403; HTTP 401 / 403 / 403 / 200, owner-scoped report", flush=True)
    return fresh, token


def scoped_capture(stack, c, previous_provider):
    creds = {"X-Stardust-Business": BUSINESS, "Authorization": "Bearer " + (c.worker or c.token)}
    def post(body, headers):
        return http(stack.port, c.path, body, headers)
    expect(post(c.body(), {"Authorization": creds["Authorization"]}), 403)
    if c.job:
        # PostgREST maps SQLSTATE 42501 on the anonymous capability channel to HTTP 401.
        expect(post({**c.body(), "owner": UID}, creds), 401)
        expect(post({**c.body(), "id": uuid.uuid4().hex}, creds), 401)
        expect(post(c.body(), {**creds, "Authorization": "Bearer wrong-worker"}), 401)
        expect(post(c.body(), {**creds, "X-Stardust-Business": WORKER_TRANSPORT}), 403)
    else:
        expect(post(c.body(), {**creds, "Authorization": "Bearer " + VISITOR}), 403)
    count = f"select count(*) from billing_private.direct_receipts where request_id='{c.request}'"
    if previous_provider:
        assert expect(post({**c.body(), "provider_id": previous_provider}, creds)) == "conflict"
    assert stack.sql(count) == "0"
    assert_capture_timeout(stack, c, False)
    assert stack.sql(count) == "0"
    assert_capture_timeout(stack, c, True)
    with ThreadPoolExecutor(2) as pool:
        retries = [pool.submit(c.capture) for _ in range(2)]
        assert [f.result() for f in retries] == ["saved", "saved"]
    for change in ({"amount": c.amount + 1}, {"provider_id": "deepseek_other"}, {"review_only": True}):
        assert expect(post({**c.body(), **change}, creds)) == "conflict"
    assert stack.sql(count) == "1"
    assert stack.sql(f"""select e.user_id,d.actual_micro_cny,d.provider_id,e.status from billing_private.direct_receipts d
        join workbench_usage_events e using(request_id) where d.request_id='{c.request}'""") == f"{c.owner}|{c.amount}|{c.provider}|reserved"
    print(f"PASS {c.path}: two timeout timings, owner binding, conflicts and concurrent retry", flush=True)


def reconcile(stack, charges):
    path = "/api/admin/reconcile-usage"
    headers = {"X-Billing-Probe-Token": OPERATOR, "X-Billing-Scheduler-Mode": "background"}
    # Advance only these fixture holds beyond the worker's two-minute grace period.
    stack.sql("update workbench_usage_events set created_at=now()-interval '3 minutes'")
    with withheld_response(stack, path, forward=True) as (url, observed):
        with httpx.Client(timeout=1, trust_env=False) as client:
            try:
                client.post(url + path, headers=headers, json={})
            except httpx.ReadTimeout:
                pass
            else:
                raise AssertionError("expected lost reconciliation acknowledgement")
    assert len(observed) == 1 and observed[0][0] == 200 and observed[0][1]["processed"] == len(charges), observed
    assert expect(http(stack.port, path, {}, headers))["processed"] == 0
    for c in charges:
        assert c.capture() == "saved"
        assert stack.sql(f"""select user_id,status,actual_micro_cny,provider_request_id from workbench_usage_events
                             where request_id='{c.request}'""") == f"{c.owner}|settled|{c.amount}|{c.provider}"
        assert stack.sql(f"""select balance_micro_cny,total_spent_micro_cny from workbench_credit_wallets
                             where user_id='{c.owner}'""") == f"{CREDIT-c.amount}|{c.amount}"
        assert stack.sql(f"""select kind,count(*),sum(delta_micro_cny) from workbench_credit_transactions
                             where user_id='{c.owner}' and request_id='{c.request}' group by kind order by kind"""
                        ).splitlines() == ["usage_reserve|1|-200000", f"usage_settle|1|{200000-c.amount}"]
    print("PASS reconciliation committed before timeout; replay idle, each of three wallets charged exactly once", flush=True)


def main():
    with ExitStack() as resources:
        sock = resources.enter_context(socket.socket())
        sock.bind(("127.0.0.1", 0))
        stack = RegisteredUserStack()
        stack.start(resources, engine_port=sock.getsockname()[1],
                    direct_env={"ADMIN_DASHBOARD_TOKEN": DASHBOARD, "BILLING_DIAGNOSTIC_TOKEN": OPERATOR})
        fresh, token = admin_access(stack)
        stack.sql(f"""update review_private.config set worker_hash=sha256(convert_to('{REVIEW_WORKER}','UTF8')), enabled=true;
                      insert into billing_private.worker_capability(secret_hash) values(sha256(convert_to('{OPERATOR}','UTF8')))""")
        charges = [Charge("user", UID, OWNER, 127), Charge("material", OTHER, VISITOR, 231),
                   Charge("review", fresh, token, 313)]
        runtime = {k: os.environ[k] for k in ("PATH", "HOME", "DOCKER_CONTEXT", "DOCKER_HOST") if k in os.environ}
        runtime.update(STARDUST_ENGINE_ONLY="true", STARDUST_BUSINESS_URL=f"http://127.0.0.1:{stack.port}",
                       STARDUST_BUSINESS_SECRET=BUSINESS)
        with patch.dict(os.environ, runtime, clear=True), httpx.Client(timeout=10, trust_env=False) as client:
            with patch.object(cloud_business, "_client", client):
                previous_provider = None
                for c in charges:
                    stack.sql(f"select workbench_grant_payment_credits('{c.owner}','fixture-{c.kind}',{CREDIT})")
                    c.reserve(stack.sql)
                    scoped_capture(stack, c, previous_provider)
                    previous_provider = c.provider
                reconcile(stack, charges)


if __name__ == "__main__":
    main()
