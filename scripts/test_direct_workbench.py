#!/usr/bin/env python3
"""Direct Spring browser API acceptance, against a disposable migrated PostgreSQL.

Build cloud-business/pom.xml with Maven, put JDK 17+ on PATH and cache the two
Docker images named in cloud_tracks_fixture.py. From the project environment run
    python scripts/test_direct_workbench.py
Use --broker for the five-credential JVM and saved-account BYOK relay.
Use --track ID for a focused run, or --audit-only to print Spring's URL matrix.
The signed storage gateway, GoTrue user lookup and model reply are synthetic.
The engine serves its own registered operations and the Python worker renders Word.
"""
import argparse
import base64
import hashlib
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import ExitStack, closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
from docx import Document

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "server"), str(ROOT)]
from scripts.cloud_tracks_fixture import BUSINESS, FIXTURE_USERS, OTHER, OWNER, UID, VISITOR, WORKER, WORKER_TRANSPORT, local
from scripts.direct_workbench_routes import audit

WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
BYOK = {"provider": "openai_compatible", "base_url": "https://provider.invalid/v1",
        "api_key": "fixture-only", "model": "fixture-model"}


# Only synthetic credentials and an intercepted provider transport are used.
ACCOUNT_MODELS = {
    UID: {"provider": "openai_compatible", "model": "deepseek-chat", "base_url": "https://api.deepseek.com/v1",
          "api_key": "fixture-owner-" + uuid.uuid4().hex},
    OTHER: {"provider": "openai_compatible", "model": "deepseek-reasoner", "base_url": "https://api.deepseek.com/v1",
            "api_key": "fixture-visitor-" + uuid.uuid4().hex},
}


def check_response(response, status=200):
    assert response.status_code == status, (response.request.method, response.request.url.path,
                                           response.status_code, response.text[:220])
    return response.json()


def denied(response):
    assert response.status_code in (403, 404), (response.request.url.path, response.status_code)


@contextmanager
def engine(stack, sock):
    """Exercise the real engine over HTTP, rejecting legacy business paths at the boundary."""
    import uvicorn
    from starlette.responses import JSONResponse

    allowed_ports = {stack.port, stack.restport, sock.getsockname()[1], urlsplit(stack.storage).port,
                     urlsplit(stack.env["MATERIAL_API_URL"]).port}
    resolve = socket.getaddrinfo

    def local_address(host, port, *args, **kwargs):
        if host != "127.0.0.1" or int(port) not in allowed_ports:
            raise RuntimeError("Off-fixture destination blocked")
        return resolve(host, port, *args, **kwargs)

    host_env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR", "DOCKER_CONTEXT", "DOCKER_HOST")
                if k in os.environ}
    settings = {**host_env, **stack.env, "NO_PROXY": "*", "STARDUST_ENGINE_ONLY": "true",
                "WORKBENCH_MODEL_BUNDLE_READY": "true", "WORKBENCH_MODEL_BUNDLE_PAUSED": "false",
                "WOPALLY_MODEL_BASE_URL": "https://model.invalid/v1", "WOPALLY_WORKBENCH_API_KEY": "fixture-only",
                "WOPALLY_SERVICE_ACCESS_TOKEN": "fixture-only"}
    with patch.dict(os.environ, settings, clear=True), patch.object(socket, "getaddrinfo", local_address):
        import app
        calls, violations = [], []
        allowed_tokens = {None, *(header.encode() for header in FIXTURE_USERS)}

        async def guarded(scope, receive, send):
            if scope["type"] == "http":
                path = scope["path"]
                headers = dict(scope["headers"])
                match = re.fullmatch(r"/internal/direct/([a-z][a-z-]*)", path)
                operation = match[1] if match else None
                if path == "/internal/direct/ai/route":
                    operation = "ai/route"
                token = headers.get(b"authorization")
                method = scope["method"]
                service = headers.get(b"x-stardust-engine") == BUSINESS.encode()
                if stack.broker and path == "/api/material/internal/model":
                    operation = "worker-model"
                    valid = method == "POST" and token == ("Bearer " + WORKER).encode()
                elif stack.broker and path == "/internal/direct/business/billing-balance":
                    operation = "billing-balance"
                    valid = service and method == "GET" and token in allowed_tokens and token is not None
                else:
                    valid = (operation and method == "POST" and service and token in allowed_tokens
                             and (token is not None or not operation.startswith(
                                 ("material-", "document-", "ops-", "chapter-", "account-"))))
                if not valid:
                    violations.append(path)
                    await JSONResponse({"detail": "Invalid Spring-to-engine request"}, 502)(scope, receive, send)
                    return
                calls.append(operation)
                async def observed(event):
                    if event["type"] == "http.response.start" and event["status"] >= 400:
                        stack.diagnostics.append((path, event["status"]))
                    await send(event)
                await app.app(scope, receive, observed)
                return
            await app.app(scope, receive, send)

        server = uvicorn.Server(uvicorn.Config(guarded, host="127.0.0.1", http="h11", log_level="error",
                                               access_log=False, lifespan="off", timeout_keep_alive=120))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(150):
                if server.started:
                    break
                if not thread.is_alive():
                    raise RuntimeError("Direct engine stopped during startup")
                time.sleep(.05)
            if not server.started:
                raise RuntimeError("Direct engine did not start")
            yield calls, violations
        finally:
            server.should_exit = True
            thread.join(8)
            assert not thread.is_alive(), "Direct engine did not shut down"


def check_identity(stack, owner, foreign, public):
    assert check_response(public.get("/health"))["service"] == "stardust-cloud-business"
    config = check_response(public.get("/api/config"))
    assert config["direct_spring"] is True and config["cloud_mode"] is True
    for endpoint in ("/", "/static/app.js"):
        asset = public.get(endpoint)
        assert asset.status_code == 200 and len(asset.content) > 1000, endpoint
    for token in (None, "invalid-jwt"):
        headers = {"Authorization": "Bearer " + token} if token else {}
        assert public.get("/api/projects", headers=headers).status_code == 401
    # A valid browser JWT cannot invoke internal service commands.
    denied(owner.post("/v1/session", json={}))
    assert check_response(owner.post("/v1/session", headers={"X-Stardust-Business": BUSINESS}, json={}))["id"] == UID
    stack.sql(f"select workbench_grant_payment_credits('{OTHER}','fixture-credit',300000)")
    for web, user, balance in ((owner, UID, 0), (foreign, OTHER, 3)):
        wallet = check_response(web.get("/api/user/balance"))
        assert (wallet["user_id"], wallet["credits"], wallet["total_consumed"]) == (user, balance, 0), wallet


def check_quota(stack, owner, foreign):
    # Outline generation always requires model credit. Both HTTP and the DB must
    # show rejection, without running a provider or recording a job or debit.
    for web, funded in ((owner, False), (foreign, True)):
        project = check_response(web.post("/api/projects", json={"title": "隔离额度验收", "skill_id": "challenge-cup"}))
        pid = project["id"]
        assert re.fullmatch("[a-f0-9]{32}", pid)
        key = uuid.uuid4().hex
        path = f"/api/projects/{pid}/material/jobs"
        args = {"kind": "outline", "target": "", "revision": project["material_revision"],
                "llm_config": {"provider": "preset"}, "confirm_paid": True, "idempotency_key": key}
        count_sql = f"select count(*) from material_jobs where project_id='{pid}' and idempotency='{key}'"
        if funded:
            # Race two independent connections, as after a client timeout. Only
            # test admission and cancellation. This job never reaches inference.
            with ThreadPoolExecutor(2) as pool:
                futures = [pool.submit(web.post, path, json=args) for _ in range(2)]
                ids = [check_response(f.result(), 202)["id"] for f in futures]
            assert ids[0] == ids[1] and stack.sql(count_sql) == "1"
            assert check_response(web.post(f"{path}/{ids[0]}/cancel"))["status"] == "cancelled"
        else:
            response = web.post(path, json=args)
            assert response.status_code == 402, (path, response.status_code, response.text[:220])
            assert stack.sql(count_sql) == "0"


def check_route(owner, public, calls):
    for web in (public, owner):
        before = len(calls)
        route = check_response(web.post("/api/route", json={"query": "国家奖学金申请"}))
        assert "national-scholarship" in {item["id"] for item in route["candidates"]}, route
        assert calls[before:] == ["ai/route"], calls[before:]


def check_retired_engine_paths():
    # Exercise production ASGI middleware directly so the recording guard cannot
    # satisfy these negative checks by rejecting a request on the engine's behalf.
    import app
    from starlette.testclient import TestClient

    project = "/api/projects/" + "a" * 32
    old_routes = [
        ("POST", "/api/route"), ("GET", "/api/projects"), ("POST", project + "/chat"),
        ("GET", "/api/user/balance"), ("POST", project + "/material/jobs"),
        ("GET", project + "/material/jobs/" + "b" * 32 + "/files/proposal.docx"),
    ]
    with closing(TestClient(app.app)) as engine_api:
        private = "/internal/direct/ai/route"
        assert engine_api.post(private, json={"query": "奖学金"}).status_code == 403
        headers = {"Authorization": "Bearer " + OWNER, "X-Stardust-Engine": BUSINESS}
        for method, path in old_routes:
            response = engine_api.request(method, path, headers=headers)
            assert response.status_code == 404, (method, path, response.status_code)


def run_worker():
    if os.environ.get("STARDUST_CREDENTIAL_BROKER") == "true":
        # A separate process avoids changing the live engine's signing secret while the
        # worker calls its relay. It receives no backend, account encryption or model key.
        env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG", "SSL_CERT_FILE", "SUPABASE_URL",
               "SUPABASE_PUBLISHABLE_KEY", "MATERIAL_WORKER_SECRET", "STARDUST_AI_ENGINE_URL", "STARDUST_BUSINESS_URL")
               if k in os.environ}
        env.update(STARDUST_BUSINESS_SECRET=WORKER_TRANSPORT, NO_PROXY="*", PYTHONDONTWRITEBYTECODE="1")
        subprocess.run([sys.executable, str(ROOT / "server/material_worker.py"), "--once"], cwd=ROOT,
                       env=env, timeout=180, check=True)
        return
    import material_worker
    with patch.dict(os.environ, {"STARDUST_BUSINESS_SECRET": WORKER_TRANSPORT}):
        assert material_worker.run_one(queue=material_worker.CloudQueue())


def saved_accounts(stack, owner, foreign):
    profiles = {}
    path = "/api/user/llm-config"
    for client, uid in ((owner, UID), (foreign, OTHER)):
        assert check_response(client.get(path)) == {"config": None}
        assert check_response(client.post(path, json=ACCOUNT_MODELS[uid])) == {"saved": True}
    for client, uid in ((owner, UID), (foreign, OTHER)):
        response = client.get(path)
        config = check_response(response)["config"]
        assert config["has_api_key"] and config["model"] == ACCOUNT_MODELS[uid]["model"]
        assert all(entry["api_key"] not in response.text for entry in ACCOUNT_MODELS.values())
        profiles[uid] = config
    assert stack.sql("select count(distinct ciphertext) from user_model_configs") == "2"
    return profiles


def simulated_job(account, completion, calls):
    if account is None:
        from proposal.agent import OllamaAgent

        def reply(agent, endpoint, body, **kwargs):
            assert endpoint == "/api/chat"
            calls.append("legacy")
            return {"message": {"content": completion(body["messages"], bool(body.get("format")))}}
        with patch.object(OllamaAgent, "_post", autospec=True, side_effect=reply):
            run_worker()
        return

    import app

    def provider(request, timeout):
        assert request.full_url == account["base_url"] + "/chat/completions"
        assert request.get_header("Authorization") == "Bearer " + account["api_key"], "Wrong tenant's model credential"
        body = json.loads(request.data)
        assert body["model"] == account["model"] and not body.get("stream")
        content = completion(body["messages"], bool(body.get("response_format")))
        calls.append(body["model"])
        response = io.BytesIO(json.dumps({"choices": [{"message": {"role": "assistant", "content": content}}],
                                         "model": body["model"], "usage": {"prompt_tokens": 9, "completion_tokens": 7,
                                                                         "total_tokens": 16}}).encode())
        response.status, response.headers = 200, {}
        return response

    with patch.object(app, "safe_urlopen", provider):
        run_worker()


def generate_outline(owner, base, latest, label, recommended, account, config):

    path = base + "/material/jobs"
    args = {"kind": "outline", "target": "", "revision": latest["material_revision"],
            "idempotency_key": uuid.uuid4().hex, "confirm_paid": True, "llm_config": config}
    job = check_response(owner.post(path, json=args), 202)
    assert job["project_id"] == latest["id"] and job["kind"] == "outline"
    suggestion = [{"id": item["id"], "title": item["title"]} for item in recommended[:15]]
    if account is None:
        suggestion.append({"id": "fixture_section", "title": "验收校对"})

    def completion(messages, structured):
        assert label in messages[-1]["content"]
        return json.dumps({"outline": suggestion}, ensure_ascii=False)

    calls = []
    simulated_job(account, completion, calls)
    assert len(calls) == 1, calls
    final = check_response(owner.get(f"{path}/{job['id']}"))
    assert final["status"] == "completed" and final["result"]["outline"] == suggestion, final.get("error")
    return final["result"]["outline"]


def draft_section(owner, base, revision, section, project_title, source_note, sample, account, config):
    from proposal.workflow import REVIEW_WEIGHTS

    path = base + "/material/jobs"
    job = check_response(owner.post(path, json={"kind": "section", "target": section["id"], "revision": revision,
        "idempotency_key": uuid.uuid4().hex, "confirm_paid": True, "llm_config": config}), 202)
    review = {"overall_score": 85, "passed": True, "dimensions": [
        {"name": name, "score": 85, "weight": weight, "comment": "验收"} for name, weight in REVIEW_WEIGHTS.items()],
        "strengths": [], "weaknesses": [], "actionable_revisions": [], "user_action_required": [], "blocking_issues": []}

    stages = []

    def completion(messages, structured):
        assert messages[-1]["role"] == "user"
        prompt = messages[-1]["content"]
        for expected in (project_title, section["title"], source_note):
            assert expected in prompt, ("Missing section context", expected)
        if structured:
            assert sample in prompt, "Reviewer did not receive the complete generated chapter"
            stages.append("review")
            return json.dumps(review)
        assert section["id"] in prompt
        stages.append("draft")
        return sample

    calls = []
    simulated_job(account, completion, calls)
    assert len(calls) == 2, calls
    job_path = f"{path}/{job['id']}"
    final = check_response(owner.get(job_path))
    assert final["status"] == "completed", final.get("error")
    assert stages == ["draft", "review"], stages
    result = final["result"]
    assert (result["section_id"], result["title"], result["content"]) == (section["id"], section["title"], sample)
    assert result["blocks"] == [{"type": "paragraph", "text": p} for p in sample.split("\n\n")]
    card = result["review_card"]
    assert (card["review_status"], card["passed"], card["score"]) == ("completed", True, 85)
    assert not check_response(owner.get(base))["sections"].get(section["id"])
    applied = check_response(owner.post(job_path + "/apply", json={}))
    assert applied["applied"] and not applied.get("conflict_status")
    replay = check_response(owner.post(job_path + "/apply", json={}))
    assert replay["applied"] and replay["material_revision"] == applied["material_revision"]
    assert check_response(owner.get(base))["sections"][section["id"]] == sample
    return applied["material_revision"]


def check_track(stack, owner, foreign, track, account=None, config=None):
    config = config or BYOK
    label = track["name"]
    project = check_response(owner.post("/api/projects", json={
        "title": "隔离验收 " + label, "school": "验收大学", "skill_id": track["id"], "has_template": False,
        **({"initial_request": "挑战杯社会调查" if track["id"] == "challenge-cup" else label} if account else {}),
    }))
    pid = project["id"]
    assert re.fullmatch("[a-f0-9]{32}", pid) and project["state"]["skill_id"] == track["id"]
    base = f"/api/projects/{pid}"
    latest = check_response(owner.get(base))
    assert latest["title"] == project["title"] and latest["state"]["skill_id"] == track["id"]
    denied(foreign.get(base))
    denied(foreign.patch(base, json={"title": "越权修改"}))
    assert not any(p["id"] == pid for p in check_response(foreign.get("/api/projects"))["projects"])
    recommended = check_response(owner.get(base + "/outline/recommend"))["outline"]
    assert recommended and all(item["id"] and item["title"] for item in recommended)
    outline = generate_outline(owner, base, latest, label, recommended, account, config)
    if account:
        from scripts.test_cloud_all_tracks import FOCUS, CONTENT_TITLE
        target = FOCUS.get(track["id"], "content" if track["id"] in CONTENT_TITLE else "application")
        section = next(item for item in outline if item["id"] == target)
        if track["id"] in CONTENT_TITLE:
            section["title"] = CONTENT_TITLE[track["id"]]
    else:
        section = outline[-1]
    rev = check_response(owner.put(base + "/outline", json={
        "outline": outline, "base_outline": latest["outline"],
    }))["material_revision"]
    source_note = f"{label}的访谈记录需要核对"
    facts = check_response(owner.put(base + "/facts/form", json={
        "expected_revision": rev, "project": {}, "facts": {"problem": source_note, "method": "逐项核对访谈记录",
                                                        "major": "教育学", "experience": "我参与整理访谈记录。"}}))
    draft = (f"{source_note}。我参与整理访谈记录，准备逐项对照原文，标出需要回访的表述。\n\n"
             "核对时，我会把原话和整理意见分开记录。遇到含义不清的地方，将请受访者确认后再写入材料。")
    rev = draft_section(owner, base, facts["material_revision"], section, project["title"], source_note, draft, account, config)
    text = draft + f" 校验编号 {pid}。"
    saved = check_response(owner.put(base + "/sections/" + section["id"], json={
        "content": text, "expected_revision": rev, "base_content": draft,
    }))
    project = check_response(owner.get(base))
    assert project["sections"][section["id"]] == text and project["title"] == latest["title"]
    assert project["material_revision"] == saved["material_revision"]
    assert project["material"]["enabled"] is True
    material = base + "/material"
    context = check_response(owner.get(material))
    assert context["worker_ready"] is True and context["context"]["revision"] == project["material_revision"]

    key = uuid.uuid4().hex
    args = {"kind": "export", "target": "", "revision": project["material_revision"],
            "confirm_paid": False, "llm_config": None, "allow_empty_draft": False, "idempotency_key": key}
    denied(foreign.post(material + "/jobs", json=args))
    job = check_response(owner.post(material + "/jobs", json=args), 202)
    jid = job["id"]
    assert re.fullmatch("[a-f0-9]{32}", jid) and job["status"] == "pending" and job["project_id"] == pid
    assert check_response(owner.post(material + "/jobs", json=args), 202)["id"] == jid
    recovery = material + "/exports/by-request/" + key
    assert check_response(owner.get(recovery))["id"] == jid
    denied(foreign.get(recovery))
    assert stack.sql(f"select count(*) from material_jobs where project_id='{pid}' and idempotency='{key}'") == "1"
    marker = json.dumps({"direct_workbench": True, "business_runtime": "spring-boot"})
    jobs = stack.sql(f"select kind, payload @> '{marker}'::jsonb from material_jobs where project_id='{pid}' order by kind")
    assert jobs.splitlines() == ["export|t", "outline|t", "section|t"], (track["id"], jobs)

    run_worker()
    job_path = material + "/jobs/" + jid
    job = check_response(owner.get(job_path))
    assert job["status"] == "completed", (job["status"], job.get("step"), job.get("error"))
    assert job["result"]["report"]["file"] == "proposal.docx"
    denied(foreign.get(job_path))
    url = job_path + "/files/proposal.docx?current=true"
    response = owner.get(url)
    assert response.status_code == 200 and response.headers["content-type"].split(";")[0] == WORD, (
        url, response.status_code, response.headers.get("content-type"))
    digest = response.headers.get("Repr-Digest")
    if account or digest:
        assert digest == "sha-256=:" + base64.b64encode(hashlib.sha256(response.content).digest()).decode() + ":"
    document = Document(io.BytesIO(response.content))
    paragraphs = [p.text for p in document.paragraphs]
    expected = text.split("\n\n")
    start = paragraphs.index(expected[0])
    assert paragraphs[start:start + len(expected)] == expected and project["title"] in paragraphs, track["id"]
    denied(foreign.get(url))
    if account:
        assert stack.sql(f"select kind,jsonb_array_length(calls) from material_jobs "
                         f"where project_id='{pid}' order by kind").splitlines() == ["export|0", "outline|1", "section|2"]
        print(f"  {track['id']} | {section['title']} | DOCX {len(response.content)} bytes | "
              f"SHA-256 {hashlib.sha256(response.content).hexdigest()}", flush=True)
    return base


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--broker", action="store_true", help="run the sealed engine and five-credential JVM")
    parser.add_argument("--track", action="append", help="limit diagnostic run to this registered track")
    parser.add_argument("--audit-only", action="store_true", help="compare Spring mappings with frontend matrix")
    args = parser.parse_args()
    registered = {p.parent.name for p in (ROOT / "subskills").glob("*/SKILL.md")}
    assert len(registered) == 35
    if args.track and set(args.track) - registered:
        parser.error("unknown track")
    failures = []
    def run(name, fn):
        try:
            result = fn()
        except Exception as exc:
            import traceback
            failures.append(name)
            source = traceback.extract_tb(exc.__traceback__)[-1]
            print("FAIL", name, type(exc).__name__, str(exc), source.line, stack.diagnostics[-2:], flush=True)
            return None
        print("PASS", name, flush=True)
        return result

    with ExitStack() as resources:
        sock = resources.enter_context(socket.socket())
        sock.bind(("127.0.0.1", 0))
        stack = resources.enter_context(local(engine_port=sock.getsockname()[1], broker=args.broker))
        unmapped = audit(stack.java_log.read_text())
        if args.audit_only:
            return int(bool(unmapped))
        from scripts.direct_draft_checks import check_edits, check_engine_outage
        run("project reads, writes and ownership during engine outage", lambda: check_engine_outage(stack))
        calls, violations = resources.enter_context(engine(stack, sock))

        def client(token=None):
            return resources.enter_context(httpx.Client(base_url=f"http://127.0.0.1:{stack.port}", timeout=90,
                trust_env=False, follow_redirects=False, headers={"Authorization": "Bearer " + token} if token else {}))

        owner, foreign, public = client(OWNER), client(VISITOR), client()
        run("identity, private /v1 and account balances", lambda: check_identity(stack, owner, foreign, public))
        wallets = ("select user_id,balance_micro_cny,total_credited_micro_cny,total_spent_micro_cny,free_chat_count "
                   "from workbench_credit_wallets order by user_id")
        before = stack.sql(wallets)
        if args.broker:
            profiles = saved_accounts(stack, owner, foreign)
            print("PASS five JVM credentials, two registered account profiles persisted with RLS", flush=True)
        tracks = check_response(public.get("/api/skills"))["skills"]
        assert len(tracks) == 35 and {t["id"] for t in tracks} == registered
        run("private AI classifier via Spring", lambda: check_route(owner, public, calls))
        run("engine rejects retired browser routes", check_retired_engine_paths)
        run("quota enforcement and concurrent admission", lambda: check_quota(stack, owner, foreign))
        stack.sql("update material_jobs set status='cancelled' where status in ('pending','running')")
        run("draft confirmation and material edits", lambda: check_edits(stack, owner, foreign))
        selected = [t for t in tracks if not args.track or t["id"] in args.track]
        successes = 0
        for index, track in enumerate(selected):
            client, other, uid = (foreign, owner, OTHER) if args.broker and index % 2 else (owner, foreign, UID)
            account = ACCOUNT_MODELS[uid] if args.broker else None
            start = len(calls)
            def verify_track():
                base = check_track(stack, client, other, track, account, profiles[uid] if args.broker else None)
                if args.broker:
                    trace = calls[start:]
                    assert trace.count("chapter-model-params") == 2 and trace.count("worker-model") == 3, trace
                    assert "ops-material-result" in trace and "material-export-check" in trace, trace
                return base
            done = run(track["id"], verify_track)
            if done is None:
                # Clean up failed track jobs inside this disposable DB before the next worker claim.
                stack.sql("update material_jobs set status='cancelled' where status in ('pending','running')")
                continue
            successes += 1
            if successes == 1:
                def export_preflight():
                    result = check_response(client.get(done + "/chat-drafts"))
                    assert isinstance(result["items"], list)
                run("Word button chat-draft preflight", export_preflight)
        assert stack.sql("select count(*) from workbench_usage_events") == "0"
        assert stack.sql("select coalesce(sum(total_spent_micro_cny),0) from workbench_credit_wallets") == "0"
        assert stack.sql(wallets) == before, "Wallet or trial quota changed"
        if violations:
            failures.append("engine boundary")
            print("FAIL disallowed engine paths", sorted(set(violations)))
        print(f"{successes}/{len(selected)} tracks passed; operations {sorted(set(calls))}; "
              f"unmapped method/path pairs {unmapped}; failures {failures}", flush=True)
        return int(bool(failures or unmapped))


if __name__ == "__main__":
    raise SystemExit(main())
