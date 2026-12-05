#!/usr/bin/env python3
"""Direct Spring browser API acceptance, against a disposable migrated PostgreSQL.

Build cloud-business/pom.xml with Maven, put JDK 17+ on PATH and cache the two
Docker images named in cloud_tracks_fixture.py. From the project environment run
    python scripts/test_direct_workbench.py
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
from scripts.cloud_tracks_fixture import BUSINESS, FIXTURE_USERS, OTHER, OWNER, UID, VISITOR, WORKER_TRANSPORT, local
from scripts.direct_workbench_routes import audit

WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
BYOK = {"provider": "openai_compatible", "base_url": "https://provider.invalid/v1",
        "api_key": "fixture-only", "model": "fixture-model"}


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
                if (not operation or scope["method"] != "POST"
                        or headers.get(b"x-stardust-engine") != BUSINESS.encode()
                        or token not in allowed_tokens
                        or (operation.startswith(("material-", "document-")) and token is None)):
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
    import material_worker
    with patch.dict(os.environ, {"STARDUST_BUSINESS_SECRET": WORKER_TRANSPORT}):
        assert material_worker.run_one(queue=material_worker.CloudQueue())


def generate_outline(owner, base, latest, label, recommended):
    from proposal.agent import OllamaAgent

    path = base + "/material/jobs"
    args = {"kind": "outline", "target": "", "revision": latest["material_revision"],
            "idempotency_key": uuid.uuid4().hex, "confirm_paid": True, "llm_config": BYOK}
    job = check_response(owner.post(path, json=args), 202)
    assert job["project_id"] == latest["id"] and job["kind"] == "outline"
    suggestion = [{"id": item["id"], "title": item["title"]} for item in recommended[:15]]
    suggestion.append({"id": "fixture_section", "title": "验收校对"})

    def completion(agent, endpoint, body):
        assert endpoint == "/api/chat" and label in body["messages"][-1]["content"]
        return {"message": {"content": json.dumps({"outline": suggestion}, ensure_ascii=False)}}

    with patch.object(OllamaAgent, "_post", autospec=True, side_effect=completion) as model:
        run_worker()
        model.assert_called_once()
    final = check_response(owner.get(f"{path}/{job['id']}"))
    assert final["status"] == "completed" and final["result"]["outline"] == suggestion, final.get("error")
    return final["result"]["outline"]


def draft_section(owner, base, revision, section, project_title, source_note, sample):
    from proposal.agent import OllamaAgent
    from proposal.workflow import REVIEW_WEIGHTS

    path = base + "/material/jobs"
    job = check_response(owner.post(path, json={"kind": "section", "target": section["id"], "revision": revision,
        "idempotency_key": uuid.uuid4().hex, "confirm_paid": True, "llm_config": BYOK}), 202)
    review = {"overall_score": 85, "passed": True, "dimensions": [
        {"name": name, "score": 85, "weight": weight, "comment": "验收"} for name, weight in REVIEW_WEIGHTS.items()],
        "strengths": [], "weaknesses": [], "actionable_revisions": [], "user_action_required": [], "blocking_issues": []}

    stages = []

    def completion(agent, endpoint, body, **kwargs):
        assert endpoint == "/api/chat" and body["messages"][-1]["role"] == "user"
        prompt = body["messages"][-1]["content"]
        for expected in (project_title, section["title"], source_note):
            assert expected in prompt, ("Missing section context", expected)
        if body.get("format"):
            assert sample in prompt, "Reviewer did not receive the complete generated chapter"
            stages.append("review")
            return {"message": {"content": json.dumps(review)}}
        assert section["id"] in prompt
        stages.append("draft")
        return {"message": {"content": sample}}

    with patch.object(OllamaAgent, "_post", autospec=True, side_effect=completion):
        run_worker()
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


def check_track(stack, owner, foreign, track):
    label = track["name"]
    project = check_response(owner.post("/api/projects", json={
        "title": "隔离验收 " + label, "school": "验收大学", "skill_id": track["id"], "has_template": False,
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
    outline = generate_outline(owner, base, latest, label, recommended)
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
    rev = draft_section(owner, base, facts["material_revision"], section, project["title"], source_note, draft)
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
    if digest:
        assert digest == "sha-256=:" + base64.b64encode(hashlib.sha256(response.content).digest()).decode() + ":"
    document = Document(io.BytesIO(response.content))
    paragraphs = [p.text for p in document.paragraphs]
    expected = text.split("\n\n")
    start = paragraphs.index(expected[0])
    assert paragraphs[start:start + len(expected)] == expected and project["title"] in paragraphs, track["id"]
    denied(foreign.get(url))
    return base


def main():
    parser = argparse.ArgumentParser(description=__doc__)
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
        stack = resources.enter_context(local(engine_port=sock.getsockname()[1]))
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
        tracks = check_response(public.get("/api/skills"))["skills"]
        assert len(tracks) == 35 and {t["id"] for t in tracks} == registered
        run("private AI classifier via Spring", lambda: check_route(owner, public, calls))
        run("engine rejects retired browser routes", check_retired_engine_paths)
        run("quota enforcement and concurrent admission", lambda: check_quota(stack, owner, foreign))
        stack.sql("update material_jobs set status='cancelled' where status in ('pending','running')")
        run("draft confirmation and material edits", lambda: check_edits(stack, owner, foreign))
        selected = [t for t in tracks if not args.track or t["id"] in args.track]
        successes = 0
        for track in selected:
            done = run(track["id"], lambda: check_track(stack, owner, foreign, track))
            if done is None:
                # Clean up failed track jobs inside this disposable DB before the next worker claim.
                stack.sql("update material_jobs set status='cancelled' where status in ('pending','running')")
                continue
            successes += 1
            if successes == 1:
                def export_preflight():
                    result = check_response(owner.get(done + "/chat-drafts"))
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
