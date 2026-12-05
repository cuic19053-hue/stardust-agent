#!/usr/bin/env python3
"""Run with the project's full/worker/test Python environment and java on PATH.

    mvn -f cloud-business/pom.xml package
    uv sync --locked --extra full --extra worker --group test
    docker pull postgres:15-alpine
    docker pull postgrest/postgrest:v13.0.7
    uv run --no-sync python scripts/test_cloud_all_tracks.py

With images and dependencies cached, the acceptance run needs no internet.
Each registered track writes one chapter and exports a real, editable DOCX.
GoTrue and object storage are loopback doubles. BYOK authorization runs normally,
then an in-process completion double supplies deterministic prose and review.
This tests routing, lifecycle and artifact fidelity, not writing quality.
"""
import argparse
import io
import json
import os
from pathlib import Path
import socket
import sys
import uuid
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "server"), str(ROOT)]
from docx import Document
from fastapi.testclient import TestClient
from scripts.cloud_tracks_fixture import BUSINESS, OWNER, UID, VISITOR, WORKER, WORKER_TRANSPORT, expect, http, local

WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
# Select domain-specific sections from the workbench's recommended outline.
FOCUS = {"innovation-research": "method", "challenge-cup": "method", "internet-plus": "business",
         "social-survey": "method", "internet-plus-red-tour": "impact", "graduate-recommendation": "research"}
# These tracks share an editable generic outline. Exercise a student's confirmed
# track-specific title in the content slot, as permitted by the public editor.
CONTENT_TITLE = {
    "national-project-eval": "立项必要性与成果可验证性", "entrepreneurship-training": "商业模式与市场验证",
    "entrepreneurship-practice": "实际经营与财务情况", "university-research": "研究方法与技术路线",
    "college-research": "课题可行性与预期成果", "volunteer-teaching": "支教对象与课程安排",
    "policy-lecture": "宣讲大纲与活动安排", "tech-service": "服务对象与技术方案",
    "western-plan": "基层服务意向", "selected-graduate": "基层岗位认知", "major-transfer": "转专业原因",
}


def body(response, expected=200):
    assert response.status_code == expected, (response.request.url.path, response.status_code, response.text[:350])
    return response.json()


def attach_form(stack, pid, title):
    """Seed a synthetic graduate application form with a real writable table cell."""
    template = Document()
    template.add_paragraph("推免申请表（验收样表）")
    table = template.add_table(rows=2, cols=2)
    table.cell(0, 0).text = title
    table.cell(0, 1).text = "{{section:research}}"
    table.cell(1, 0).text = "学院意见"
    data = io.BytesIO()
    template.save(data)
    did = uuid.uuid4().hex
    path = f"{UID}/{pid}/{did}.docx"
    stack.objects["stardust-project-files/" + path] = data.getvalue()
    stack.sql(f"""insert into documents(id,project_id,original_name,storage_path,kind,content_type)
        values('{did}','{pid}','form.docx','{path}','template','{WORD}');
        update projects set template_document_id='{did}' where id='{pid}'""")


def run_track(stack, web, track, *, direct_engine=None):
    import app
    import material_worker
    from proposal.workflow import REVIEW_WEIGHTS

    skill = track["id"]
    title = "验收稿件 " + skill
    initial = "挑战杯社会调查" if skill == "challenge-cup" else track["name"]
    facts = {"major": "教育学", "experience": "我参与整理访谈记录。"}
    if direct_engine:
        project = body(web.post("/api/projects", json={"title": title, "school": "合成大学",
            "skill_id": skill, "initial_request": initial, "has_template": skill == "graduate-recommendation"}))
        pid = project["id"]
        body(web.put(f"/api/projects/{pid}/facts/form", json={"expected_revision": project["material_revision"],
            "project": {}, "facts": {**facts, "method": "逐项核对记录"}}))
    else:
        project = expect(stack.java("projects/create", {"title": title, "school": "合成大学"}))["project"]
        pid = project["id"]
        state = {"skill_id": skill, "skill_category": track["category"], "initial_request": initial,
                 "method": "逐项核对记录", "confirmed_facts": facts}
        expect(stack.java("projects/update", {"project_id": pid, "fields": {"state": state}}))
    base = f"/api/projects/{pid}"
    jobs = base + "/material/jobs"
    outline = body(web.get(base + "/outline/recommend"))["outline"]
    target = FOCUS.get(skill, "content" if skill in CONTENT_TITLE else "application")
    slot = next(s for s in outline if s["id"] == target)
    if skill in CONTENT_TITLE:
        slot["title"] = CONTENT_TITLE[skill]
    rev = body(web.put(base + "/outline", json={"outline": outline}))["material_revision"]
    if skill == "graduate-recommendation":
        attach_form(stack, pid, slot["title"])
        rev = body(web.get(base))["material_revision"]

    def submit(kind, revision, **extra):
        args = {"kind": kind, "revision": revision, "idempotency_key": uuid.uuid4().hex, **extra}
        receipt = body(web.post(jobs, json=args), 202)
        assert receipt["project_id"] == pid and receipt["kind"] == kind and receipt["status"] == "pending"
        job = receipt["id"]
        runtime = stack.sql(f"select payload->>'business_runtime' from material_jobs where id='{job}'")
        assert (UID, "/rpc/material_admit_innovation_job", job) in stack.java_writes
        assert runtime == "spring-boot", f"{skill} {kind} skipped Java admission"
        return job

    # Only the provider response and the worker's fixed-origin relay transport
    # are replaced. The real relay still checks the lease and authorizes BYOK.
    sample = f"本次{track['name']}验收稿围绕{slot['title']}整理已确认的材料。"
    calls = []
    def provider(req, timeout):
        payload = json.loads(req.data)
        assert req.full_url == "https://provider.invalid/v1/chat/completions"
        assert payload["model"] == "fixture-model" and payload["messages"]
        calls.append(payload["model"])
        review = {"overall_score": 85.0, "passed": True, "dimensions": [
            {"name": name, "score": 85, "weight": weight, "comment": "验收"} for name, weight in REVIEW_WEIGHTS.items()],
            "strengths": [], "weaknesses": [], "actionable_revisions": [], "user_action_required": [], "blocking_issues": []}
        content = json.dumps(review) if len(calls) > 1 else sample
        result = io.BytesIO(json.dumps({"id": "fixture", "model": "fixture-model", "choices": [
            {"message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 7, "total_tokens": 16}}).encode())
        result.headers = {}
        result.status = 200
        return result

    def finish(job):
        legacy = "https://agent.stardust.website"
        send = httpx.HTTPTransport.handle_request

        def transport(adapter, request):
            path = request.url.path
            if not path.startswith("/api/material/internal/"):
                return send(adapter, request)
            assert path == "/api/material/internal/model" and str(request.url) == (direct_engine or legacy) + path
            assert request.method == "POST" and request.headers["Authorization"] == "Bearer " + WORKER
            payload = json.loads(request.content)
            assert payload["job_id"] == job and payload["lease"]
            with patch.dict(os.environ, {"STARDUST_BUSINESS_SECRET": BUSINESS}):
                reply = web.post(path, headers={"Authorization": request.headers["Authorization"]}, json=payload)
            return httpx.Response(reply.status_code, headers=reply.headers, stream=httpx.ByteStream(reply.content))

        with patch.dict(os.environ, {"STARDUST_BUSINESS_SECRET": WORKER_TRANSPORT, "MATERIAL_API_URL": legacy}), \
                patch.object(httpx.HTTPTransport, "handle_request", transport), patch.object(app, "safe_urlopen", provider):
            assert material_worker.run_one(queue=material_worker.CloudQueue())
        receipt = body(web.get(f"{jobs}/{job}"))
        assert receipt["status"] == "completed", (receipt["step"], receipt["error"], receipt["result"].get("error_code"))
        return receipt["result"]

    section = submit("section", rev, target=target, confirm_paid=True, llm_config={
        "provider": "openai_compatible", "api_key": "synthetic-only", "base_url": "https://provider.invalid/v1",
        "model": "fixture-model"})
    draft = finish(section)
    assert calls and sample in draft["content"], (skill, target, len(calls), draft["content"][:120])
    saved = body(web.post(f"{jobs}/{section}/apply", json={}))
    assert (UID, "/rpc/material_apply_innovation_job", section) in stack.java_writes
    assert saved["applied"] and not saved.get("conflict_status")
    project = body(web.get(base))
    assert project["sections"][target] == draft["content"]
    export = submit("export", project["material_revision"])
    previous_calls = len(calls)
    report = finish(export)["report"]
    assert report["file"] == "proposal.docx" and len(calls) == previous_calls
    url = f"{jobs}/{export}/files/proposal.docx"
    download = web.get(url)
    assert download.status_code == 200 and download.headers["content-type"] == WORD
    doc = Document(io.BytesIO(download.content))
    if skill == "graduate-recommendation":
        table = doc.tables[0]
        assert table.cell(0, 0).text == slot["title"]
        assert table.cell(0, 1).text.strip() == sample, (table.cell(0, 1).text, report["template_status"])
        assert table.cell(1, 0).text == "学院意见" and not table.cell(1, 1).text.strip()
        assert "学院意见（空白）" in report["template_unfilled_fields"]
    else:
        paragraphs = [p.text for p in doc.paragraphs]
        cover = "创新训练项目申报书（草稿）" if skill == "innovation-research" else track["name"] + "（草稿）"
        assert cover in paragraphs and title in paragraphs and sample in paragraphs
        headings = [p.text.split("、", 1)[-1] for p in doc.paragraphs if p.style.name == "Heading 1"]
        assert headings == [s["title"] for s in outline], headings
    assert web.get(url, headers={"Authorization": "Bearer " + VISITOR}).status_code == 404
    print(f"PASS {skill} | {slot['title']} | {report['template_status']} | {len(download.content)} bytes | {len(calls)} local completions", flush=True)


def check_material_questions(stack, web):
    from proposal import cloud_business, material_questions
    from proposal.agent import OllamaAgent

    pid = expect(stack.java("projects/create", {"title": "材料问答权限验收"}))["project"]["id"]
    url = f"/api/projects/{pid}/chat"
    question = {"message": "材料问答：研究周期？", "idempotency_key": uuid.uuid4().hex,
                "llm_config": {"provider": "preset"}}

    def ledger():
        return stack.sql("""
            select coalesce(jsonb_agg(to_jsonb(w) order by user_id), '[]') from workbench_credit_wallets w;
            select count(*) from workbench_usage_events;
            select count(*) from workbench_credit_transactions;
            select count(*) from token_usages""")

    # Give the synthetic owner spendable credit so the check would catch a debit.
    stack.sql(f"select workbench_grant_payment_credits('{UID}','fixture-question-credit',1000000)")
    before = ledger()
    # Without Java's owner filter, PostgREST's authenticated RLS also hides the row.
    path = f"/projects?id=eq.{pid}&select=id"
    assert expect(http(stack.restport, path, headers={"Authorization": "Bearer " + OWNER})) == [{"id": pid}]
    assert expect(http(stack.restport, path, headers={"Authorization": "Bearer " + VISITOR})) == []
    with patch.object(cloud_business, "call", wraps=cloud_business.call) as java, patch.object(
        OllamaAgent, "_post", side_effect=AssertionError("Unexpected model request")
    ) as model:
        denied = web.post(url, json=question, headers={"Authorization": "Bearer " + VISITOR})
        assert denied.status_code in (403, 404), denied.status_code
        java.assert_any_call("/v1/projects/get", {"project_id": pid}, token=VISITOR)
        assert stack.sql(f"select count(*) from agent_private.turns where project_id='{pid}'") == "0"
        print(f"PASS foreign material question denied (HTTP {denied.status_code})", flush=True)
        java.reset_mock()
        def check_empty_answer():
            answer = body(web.post(url, json={**question, "idempotency_key": uuid.uuid4().hex}))
            java.assert_any_call("/v1/projects/get", {"project_id": pid}, token=OWNER)
            assert answer["message"] == material_questions.NO_EVIDENCE and answer["sources"] == []
            assert answer["model"] == "evidence-only" and answer["free_chat"] is False
            assert answer["tool_calls"] == ["search_project_materials"]
            model.assert_not_called()
            assert all(not call.args[0].startswith("/v1/accounts/meter/") for call in java.call_args_list)
            assert ledger() == before

        check_empty_answer()
        print("PASS owner material question with no documents: no model, trial or credit usage", flush=True)
        did = uuid.uuid4().hex
        cid = uuid.uuid4().hex
        stack.sql(f"""
            insert into documents(id,project_id,original_name,storage_path,kind,content_type,confirmed,
                                  confirmation_origin,extracted_text,extraction_status)
            values('{did}','{pid}','物品.txt','{UID}/{pid}/{did}.txt','source','text/plain',true,
                   'user','纸箱放在书架旁。','ready');
            insert into chunks(id,project_id,document_id,source_name,source_ref,content)
            values('{cid}','{pid}','{did}','物品.txt','段落 1','纸箱放在书架旁。')""")
        check_empty_answer()
        print("PASS owner material question with unrelated confirmed text: no model, trial or credit usage", flush=True)

    # One cited owner answer must survive a lost response without a second model call.
    config = {"provider": "openai_compatible", "base_url": "https://provider.invalid/v1",
              "model": "fixture-model", "api_key": "synthetic-only"}
    payload = {**question, "message": "材料问答：纸箱放在哪里？", "llm_config": config}
    def choose(_, call):
        sources = json.loads(call["messages"][-1]["content"])["sources"]
        assert sources == [{"source": 1, "text": "纸箱放在书架旁。"}]
        return {"message": {"content": json.dumps({"coverage": "full", "quotes": [
            {"source": 1, "text": "书架旁"}]}, ensure_ascii=False)}}

    with patch.object(OllamaAgent, "_post", side_effect=choose) as model:
        result = body(web.post(url, json=payload))
        assert result["sources"] == [{"document_id": did, "source_name": "物品.txt",
                                     "source_ref": "段落 1", "text": "纸箱放在书架旁。"}], result
        replay = body(web.post(url, json=payload))
        assert replay["turn_id"] == result["turn_id"] and replay["replayed"]
        assert replay["message"] == result["message"] and model.call_count == 1
        assert ledger() == before
    print("PASS owner BYOK material answer cites the right file and replays without an extra call", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--track", action="append", help="run only these registered IDs for diagnosis")
    args = parser.parse_args()
    from proposal.skills import registry
    tracks = {t["id"]: t for t in registry.list()}
    assert len(tracks) == 35 and set(tracks) == {p.parent.name for p in (ROOT / "subskills").glob("*/SKILL.md")}
    if args.track and set(args.track) - tracks.keys():
        parser.error("unknown track")
    selected = args.track or sorted(tracks)
    failures = []
    original = socket.getaddrinfo

    def loopback_only(host, port, *args, **kwargs):
        if host != "127.0.0.1" or int(port) not in ports:
            raise RuntimeError("Off-fixture connection blocked")
        return original(host, port, *args, **kwargs)

    with local() as stack:
        ports = {stack.port, stack.restport, urlsplit(stack.storage).port, urlsplit(stack.env["MATERIAL_API_URL"]).port}
        system = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR", "DOCKER_CONTEXT", "DOCKER_HOST") if k in os.environ}
        with patch.dict(os.environ, {**system, **stack.env, "NO_PROXY": "*"}, clear=True), patch.object(socket, "getaddrinfo", loopback_only):
            import app
            assert app.CLOUD_MODE
            with TestClient(app.app, headers={"Authorization": "Bearer " + OWNER}) as web:
                check_material_questions(stack, web)
                for skill in selected:
                    try:
                        run_track(stack, web, tracks[skill])
                    except Exception as exc:
                        import traceback
                        traceback.print_exc()
                        failures.append(skill)
                        print("FAIL", skill, type(exc).__name__, stack.diagnostics[-2:], flush=True)
                        stack.sql("update material_jobs set status='cancelled' where status in ('pending','running')")
            assert stack.sql("select count(*) from workbench_usage_events") == "0"
            assert stack.sql("select coalesce(sum(total_spent_micro_cny),0) from workbench_credit_wallets") == "0"
    print(f"{len(selected)-len(failures)}/{len(selected)} tracks passed; platform spend 0; failures {failures}")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
