"""A student reviews a revised grant cap using real uploads, saved chapters and SQLite."""
import json

import pytest
from fastapi.testclient import TestClient

import server.app as app
from proposal.chat_tools import ChatToolRouter
from proposal.retrieval import ProjectRetriever
from proposal.storage import Store
from proposal.tools import ProposalTools


SECTIONS = {
    "summary": "本项目申请资助9200元。观察周期为六个月。",
    "budget": "差旅费3000元；材料费6200元。",
    "financing": "项目总成本9200元，其中申请资助9200元。",
}
ADJUSTMENT = {"item": "差旅费", "old_amount": 3000, "new_amount": 1800, "confirmed": True}


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def upload_notice(client, project, edition, cap, *, confirm=True, kind="official"):
    name = f"青桥大学2026年大学生创新训练项目申报通知（{edition}）.txt"
    content = f"青桥大学2026年大学生创新训练项目申报通知\n每个项目的资助上限为{cap}。"
    result = ok(client.post(project + "/documents", params={"kind": kind}, files={
        "files": (name, content.encode(), "text/plain"),
    }))
    doc_id = result["documents"][0]["document"]["id"]
    if confirm:
        ok(client.patch(f"/api/documents/{doc_id}/confirm", json={"confirmed": True}))
    return doc_id


@pytest.fixture
def student(tmp_path, monkeypatch):
    store = Store(tmp_path)
    monkeypatch.setattr(app, "CLOUD_MODE", False)
    monkeypatch.setattr(app, "store", store)
    # Index confirmed text locally, with no embedding service.
    monkeypatch.setattr(app, "retriever", ProjectRetriever(store, embedder=object()))
    with TestClient(app.app) as client:
        data = ok(client.post("/api/projects", json={
            "school": "青桥大学", "title": "校园节水观察", "skill_id": "innovation-research",
        }))
        project = "/api/projects/" + data["id"]
        ok(client.put(project + "/outline", json={"outline": [
            {"id": "summary", "title": "项目摘要"},
            {"id": "budget", "title": "经费预算"},
            {"id": "financing", "title": "经费来源"},
        ]}))
        for section, content in SECTIONS.items():
            ok(client.put(f"{project}/sections/{section}", json={"content": content}))
        notices = {
            "previous_document_id": upload_notice(client, project, "原版", "1万元"),
            "current_document_id": upload_notice(client, project, "修订版", "8000元"),
        }
        yield client, project, notices


def approval(notices, preview, selected, adjustment=ADJUSTMENT):
    return {**notices, "adjustment": adjustment, "snapshot": preview["snapshot"],
            "revision": preview["revision"], "offered_ids": [item["id"] for item in preview["patches"]],
            "selected_ids": [item["id"] for item in selected]}


def test_student_chooses_individual_changes_and_rechecks_funding_not_total(student):
    client, project, notices = student
    url = project + "/amendments"
    initial = ok(client.post(url + "/preview", json=notices))
    assert initial["interview"]["question"] and not initial["patches"]
    assert ok(client.get(project))["sections"] == SECTIONS

    ready = ok(client.post(url + "/preview", json={**notices, "adjustment": ADJUSTMENT}))
    assert {patch["section"] for patch in ready["patches"]} == set(SECTIONS)
    # Leave the abstract's old grant request unapproved. Commit only the accepted patches.
    selected = [patch for patch in ready["patches"] if patch["section"] != "summary"]
    saved = ok(client.post(url + "/apply", json=approval(notices, ready, selected)))
    current = ok(client.get(project))["sections"]
    assert current["financing"] == "项目总成本9200元，其中申请资助8000元。"
    assert current["budget"] == "差旅费1800元；材料费6200元。"
    assert current["summary"] == SECTIONS["summary"]
    findings = saved["verification"]["findings"]
    assert {row["section"] for row in findings} == {"summary"}

    # Reopen the flow with only the same notices, as a fresh browser tab would.
    # The already approved expense reduction must not be applied a second time.
    remaining = ok(client.post(url + "/preview", json=notices))
    assert {patch["section"] for patch in remaining["patches"]} == {"summary"}
    final = ok(client.post(url + "/apply", json=approval(notices, remaining, remaining["patches"], None)))
    assert final["verification"]["status"] == "passed"
    assert ok(client.get(project))["sections"] == {
        **current, "summary": "本项目申请资助8000元。观察周期为六个月。",
    }


def test_edit_after_preview_preserves_all_sections_on_stale_approval(student):
    client, project, notices = student
    url = project + "/amendments"
    ready = ok(client.post(url + "/preview", json={**notices, "adjustment": ADJUSTMENT}))
    changed = "申请资助9200元。学生已在另一窗口改了实施期限。"
    ok(client.put(project + "/sections/summary", json={"content": changed}))
    response = client.post(url + "/apply", json=approval(notices, ready, ready["patches"]))
    assert response.status_code == 409
    assert ok(client.get(project))["sections"] == {**SECTIONS, "summary": changed}


def test_unconfirmed_foreign_and_ordinary_uploads_cannot_produce_proposals(student):
    client, project, notices = student
    other = ok(client.post("/api/projects", json={"school": "青桥大学", "skill_id": "innovation-research"}))
    foreign = upload_notice(client, "/api/projects/" + other["id"], "外部", "5000元")
    pending = upload_notice(client, project, "尚未核对", "5000元", confirm=False)
    ordinary = upload_notice(client, project, "普通资料", "5000元", kind="source")
    for doc_id in (foreign, pending, ordinary):
        response = client.post(project + "/amendments/preview", json={
            **notices, "adjustment": ADJUSTMENT, "current_document_id": doc_id,
        })
        assert 400 <= response.status_code < 500, response.text
        assert "5000元" not in response.text
    assert ok(client.get(project))["sections"] == SECTIONS


def test_preview_expires_when_the_student_rechecks_the_notice_text(student):
    client, project, notices = student
    url = project + "/amendments"
    ready = ok(client.post(url + "/preview", json={**notices, "adjustment": ADJUSTMENT}))
    replacement = "青桥大学2026年大学生创新训练项目申报通知\n每个项目的资助上限为7000元。"
    ok(client.patch("/api/documents/" + notices["current_document_id"] + "/confirm",
                    json={"confirmed": True, "corrected_text": replacement}))
    response = client.post(url + "/apply", json=approval(notices, ready, ready["patches"]))
    assert response.status_code == 409
    assert ok(client.get(project))["sections"] == SECTIONS


def test_new_notice_text_invalidates_a_partially_accepted_adjustment(student):
    client, project, notices = student
    url = project + "/amendments"
    ready = ok(client.post(url + "/preview", json={**notices, "adjustment": ADJUSTMENT}))
    selected = [patch for patch in ready["patches"] if patch["section"] == "budget"]
    ok(client.post(url + "/apply", json=approval(notices, ready, selected)))
    replacement = "青桥大学2026年大学生创新训练项目申报通知\n每个项目的资助上限为7500元。"
    ok(client.patch("/api/documents/" + notices["current_document_id"] + "/confirm",
                    json={"confirmed": True, "corrected_text": replacement}))
    refreshed = ok(client.post(url + "/preview", json=notices))
    assert not refreshed["patches"]
    assert ok(client.get(project))["sections"]["summary"] == SECTIONS["summary"]


ROLE_TOOLS = {
    "compare_notice_clauses": {"compare_notice_clauses", "read_notice_scope", "read_cap_passages"},
    "inspect_budget_gap": {"inspect_budget_gap", "calculate_funding_gap", "find_budget_lines"},
    "read_local_edits": {"read_local_edits", "inspect_edit_context"},
    "read_verification_packet": {"read_verification_packet", "read_notice_evidence", "read_draft_evidence"},
}


def choose_evidence_plan(data, targeted):
    context = data["context"]
    default = context["default_tool"]
    available = {tool["name"] for tool in data["available_tools"]}
    assert available == ROLE_TOOLS[default]
    plans = data["evidence_plans"]
    assert all({read["name"] for read in plan["reads"]} <= available for plan in plans)
    if not targeted:
        return next(plan for plan in plans if [r["name"] for r in plan["reads"]] == [default])
    if default == "read_local_edits":
        # Use the targeted read batch containing the expense line.
        handle = next(handle for handle, section in zip(context["candidate_ids"], context["chapter_index"])
                      if section == "budget")
        target = {"name": "inspect_edit_context", "arguments": {"patch_id": handle}}
        return next(plan for plan in plans if target in plan["reads"])
    return next(plan for plan in plans if {r["name"] for r in plan["reads"]} == available - {default})


@pytest.mark.parametrize("case", ["all-patches", "targeted-budget", "withhold-summary"])
def test_four_agents_use_role_specific_tools_before_a_student_saves_the_draft(student, monkeypatch, case):
    client, project, notices = student
    model_requests = []
    inspected = []

    def transport(self, endpoint, payload, timeout):
        assert endpoint == "/api/chat" and not payload["tools"]
        assert [m["role"] for m in payload["messages"]] == ["system", "user"]
        properties = payload["format"]["properties"]
        data = json.loads(payload["messages"][1]["content"])
        if "available_tools" in data:
            assert set(properties) == {"plan"}
            plan = choose_evidence_plan(data, case == "targeted-budget")
            inspected.append([row["name"] for row in plan["reads"]])
            model_requests.append("select")
            return {"message": {"content": json.dumps({"plan": plan["id"]})}}

        observations = data["observations"]
        assert [row["tool"] for row in observations] == inspected[-1]
        results = [row["result"] for row in observations]
        assert all(isinstance(result, dict) and result for result in results)
        if any(row["tool"] in {"compare_notice_clauses", "read_cap_passages"} for row in observations):
            evidence = json.dumps(results, ensure_ascii=False)
            assert "8000元" in evidence and "1万元" in evidence
        waiting = any(value.get("budget", value).get("status") == "needs_confirmation" for value in results)
        decision = {"outcome": "review" if waiting else "continue",
                    "reason": "等待学生确认科目调整。" if waiting else "已核对工具提供的依据。"}
        if "votes" in properties:
            ids = data["context"]["candidate_ids"]
            assert set(properties["votes"]["properties"]) == set(ids)
            votes = dict.fromkeys(ids, True)
            if {"read_local_edits", "inspect_edit_context"}.intersection(inspected[-1]):
                candidates = [candidate for result in results for candidate in result.get("candidates", [])]
                candidates += [result["candidate"] for result in results if "candidate" in result]
                assert set(ids) == {candidate["id"] for candidate in candidates}
                assert all(handle.startswith("P") for handle in ids)
                if case != "all-patches":
                    keep = {"budget"} if case == "targeted-budget" else {"financing", "budget"}
                    votes = {candidate["id"]: candidate["section"] in keep for candidate in candidates}
                    if case == "withhold-summary":
                        assert set(votes.values()) == {True, False}
            decision["votes"] = votes
        else:
            assert set(properties) == {"outcome", "selected_ids", "reason"}
            decision["selected_ids"] = []
        model_requests.append("decide")
        return {"message": {"content": json.dumps(decision, ensure_ascii=False)}}

    monkeypatch.setattr(app.OllamaAgent, "_post", transport)
    url = project + "/amendments"
    body = {**notices, "mode": "agents", "llm_config": {"provider": "ollama", "model": "test-transport"}}
    waiting = ok(client.post(url + "/preview", json=body))
    assert waiting["interview"]["allow_followup"] and waiting["interview"]["question"]
    assert not waiting["patches"]
    assert [role["status"] for role in waiting["trace"][-2:]] == ["skipped", "skipped"]
    assert len(model_requests) == 4
    assert ok(client.get(project))["sections"] == SECTIONS

    ready = ok(client.post(url + "/preview", json={**body, "adjustment": ADJUSTMENT}))
    assert ready["mode"] == "agents"
    assert [row["role"] for row in ready["trace"]] == ["notice", "interview", "writer", "verifier"]
    assert all(row["status"] == "completed" and row["tools"] for row in ready["trace"])
    assert model_requests == ["select", "decide"] * 6
    assert [row["tools"] for row in ready["trace"]] == inspected[-4:]
    wanted = {"all-patches": set(SECTIONS), "targeted-budget": {"budget"},
              "withhold-summary": {"budget", "financing"}}[case]
    assert {patch["section"] for patch in ready["patches"]} == wanted
    expected_status = "passed" if wanted == set(SECTIONS) else "issues"
    assert ready["proposed_verification"]["status"] == expected_status
    assert ok(client.get(project))["sections"] == SECTIONS

    saved = ok(client.post(url + "/apply", json=approval(notices, ready, ready["patches"])))
    assert saved["verification"]["status"] == expected_status
    assert len(model_requests) == 12
    changed = {"summary": "本项目申请资助8000元。观察周期为六个月。", "budget": "差旅费1800元；材料费6200元。",
               "financing": "项目总成本9200元，其中申请资助8000元。"}
    assert ok(client.get(project))["sections"] == {**SECTIONS, **{k: changed[k] for k in wanted}}


def test_historical_notices_remain_in_owner_receipt_outside_ordinary_chat_context(student):
    client, project, notices = student
    url = project + "/amendments"
    ready = ok(client.post(url + "/preview", json={**notices, "adjustment": ADJUSTMENT}))
    ok(client.post(url + "/apply", json=approval(notices, ready, ready["patches"])))
    saved = ok(client.get(project))
    receipt = saved["state"]["notice_amendments"][-1]
    old_clause = receipt["sources"][0]["quote"]
    assert "1万元" in old_clause
    # A custom fact with the same key cannot erase an approved workflow receipt.
    ok(client.put(project + "/facts", json={"notice_amendments": "用户提供的文本事实"}))
    assert ok(client.get(project))["state"]["notice_amendments"] == [receipt]

    # Historical notices aren't the current project facts, including when ordinary
    # chat is explicitly asked not to read the uploaded documents.
    context = app.OllamaAgent._compact_project(saved)
    assert old_clause not in json.dumps(context, ensure_ascii=False)
    tools = ProposalTools(app.store, app.retriever)
    router = ChatToolRouter(tools, saved["id"], saved, user_text="不要使用上传的材料。")
    _, output = router.invoke({"function": {"name": "get_project_state", "arguments": {}}})
    assert old_clause not in json.dumps(output, ensure_ascii=False)


def test_verifier_returns_a_grounded_finding_to_writer_before_partial_human_approval(student, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    client, project, notices = student
    requests = []
    writer_reads = []
    checks = []

    class LocalOllama(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(self.path)
            data = json.loads(payload["messages"][-1]["content"])
            if "evidence_plans" in data:
                reply = {"plan": "A"}
            else:
                observation, = data["observations"]
                packet = observation["result"]
                reply = {"outcome": "continue", "reason": "已核对依据。"}
                if observation["tool"] == "read_local_edits":
                    schema = payload["format"]["properties"]
                    context = data["context"]
                    if "revision_task" in context:
                        assert set(schema) == {"actions", "reason"}
                        choices = schema["actions"]["properties"]
                        actions = {}
                        for row in packet["candidates"]:
                            assert set(choices[row["id"]]["enum"]) == {"提议采用此修改", "保留原文并转人工"}
                            finding = row["referred_finding"]
                            # Reconsider only a supported change at the exact flagged amount.
                            text = SECTIONS[finding["section"]]
                            supported = (
                                text[finding["start"]:finding["end"]] == row["before"]
                                and finding["quote"] in row["before_excerpt"]
                                and row["after"] in row["after_excerpt"]
                            )
                            actions[row["id"]] = "提议采用此修改" if supported else "保留原文并转人工"
                        reply = {"actions": actions, "reason": "已复核指出的修改位置和金额。"}
                    else:
                        assert set(schema) == {"outcome", "votes", "reason"}
                        choices = schema["votes"]["properties"]
                        reply["votes"] = {row["id"]: row["section"] != "summary" for row in packet["candidates"]}
                    writer_reads.append((packet, list(choices), context["candidate_ids"]))
                elif observation["tool"] == "read_verification_packet":
                    findings = packet["draft"]["independent_checks"]["findings"]
                    checks.append(findings)
                    reply.update(outcome="review" if findings else "continue",
                                 votes={row["id"]: True for row in findings})
                else:
                    reply["selected_ids"] = []
            body = json.dumps({"message": {"role": "assistant", "content": json.dumps(reply)},
                               "prompt_eval_count": 3, "eval_count": 1}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), LocalOllama) as ollama:
        worker = Thread(target=ollama.serve_forever, daemon=True)
        worker.start()
        monkeypatch.setattr(app.agent, "base_url", f"http://127.0.0.1:{ollama.server_port}")
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        try:
            url = project + "/amendments"
            preview = ok(client.post(url + "/preview", json={
                **notices, "mode": "agents", "adjustment": ADJUSTMENT,
                "llm_config": {"provider": "ollama", "model": "controlled-revision"},
            }))
            assert requests == ["/api/chat"] * 12
            assert [(r["role"], r["round"]) for r in preview["trace"][-4:]] == [
                ("writer", 1), ("verifier", 1), ("writer", 2), ("verifier", 2),
            ]
            first_finding, = checks[0]
            assert first_finding["id"].startswith("F") and first_finding["section"] == "summary"
            assert "9200元" in first_finding["quote"] and checks[1] == []
            (initial, initial_ballot, _), (updated, revision_ballot, revision_context) = writer_reads
            assert not initial.get("verifier_feedback")
            names = {row["section"]: row["id"] for row in initial["candidates"]}
            assert set(names) == set(SECTIONS) and set(initial_ballot) == set(names.values())
            referred, = updated["candidates"]
            assert revision_context == revision_ballot == [names["summary"]] == [referred["id"]]
            dispute = referred["referred_finding"]
            assert dispute["section"] == referred["section"] == "summary"
            assert (dispute["start"], dispute["end"]) == (referred["section_start"], referred["section_end"])
            assert dispute["quote"] == first_finding["quote"] and "8000元" in dispute["source"]["quote"]
            assert "申请资助8000元" in referred["after_excerpt"] and "申请资助9200元" in referred["before_excerpt"]
            assert any(row["quote"] == dispute["quote"] for row in updated["verifier_feedback"]["findings"])
            stable = {p["section"]: p["id"] for p in preview["patches"]}
            second_writer = preview["trace"][-2]
            assert second_writer["additions"] == [stable["summary"]]
            assert set(second_writer["previously_approved_ids"]) == {stable["budget"], stable["financing"]}
            assert preview["proposed_verification"]["status"] == "passed"
            assert {p["section"] for p in preview["patches"]} == set(SECTIONS)
            assert ok(client.get(project))["sections"] == SECTIONS
            usage = ok(client.get(project + "/usage"))["stats"]
            assert usage["call_count"] == 12 and usage["grand_total_tokens"] == 48

            chosen = [p for p in preview["patches"] if p["section"] == "summary"]
            saved = ok(client.post(url + "/apply", json=approval(notices, preview, chosen)))
            assert saved["applied"] == [chosen[0]["id"]]
            assert ok(client.get(project))["sections"] == {
                **SECTIONS, "summary": "本项目申请资助8000元。观察周期为六个月。",
            }
            assert requests == ["/api/chat"] * 12
            assert ok(client.get(project + "/usage"))["stats"] == usage
        finally:
            ollama.shutdown()
            worker.join(timeout=5)
