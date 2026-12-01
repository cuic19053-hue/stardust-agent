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


@pytest.mark.parametrize("split_reads", [False, True], ids=["combined-evidence", "targeted-evidence"])
def test_four_agents_use_role_specific_tools_before_a_student_saves_the_draft(student, monkeypatch, split_reads):
    client, project, notices = student
    model_requests = []
    inspected = []
    scopes = {
        "compare_notice_clauses": {"compare_notice_clauses", "read_notice_scope", "read_cap_passages"},
        "inspect_budget_gap": {"inspect_budget_gap", "calculate_funding_gap", "find_budget_lines"},
        "read_local_edits": {"read_local_edits", "inspect_edit_context"},
        "read_verification_packet": {"read_verification_packet", "read_notice_evidence", "read_draft_evidence"},
    }

    def transport(self, endpoint, payload, timeout):
        assert endpoint == "/api/chat" and not payload["tools"]
        assert [m["role"] for m in payload["messages"]] == ["system", "user"]
        assert isinstance(payload["format"], dict), "loopback Ollama should constrain both JSON responses"
        data = json.loads(payload["messages"][1]["content"])
        context = data["context"]
        if "available_tools" in data:
            assert "reads" in payload["format"]["properties"]
            tools = {tool["name"]: tool for tool in data["available_tools"]}
            default = context["default_tool"]
            assert set(tools) == scopes[default]
            if split_reads and default == "read_local_edits":
                options = tools["inspect_edit_context"]["parameters"]["properties"]["patch_id"]["enum"]
                reads = [{"name": "inspect_edit_context", "arguments": {"patch_id": item}} for item in options]
            elif split_reads:
                reads = [{"name": name, "arguments": {"section": "budget"} if name == "find_budget_lines" else {}}
                         for name in tools if name != default]
            else:
                reads = [{"name": default, "arguments": {}}]
            inspected.append([row["name"] for row in reads])
            model_requests.append("select")
            return {"message": {"content": json.dumps({"reads": reads})}}
        assert set(payload["format"]["properties"]) == {"outcome", "selected_ids", "reason"}
        observations = data["observations"]
        assert [row["tool"] for row in observations] == inspected[-1]
        assert all(isinstance(row["result"], dict) and row["result"] for row in observations)
        results = [row["result"] for row in observations]
        if any(row["tool"] in {"compare_notice_clauses", "read_cap_passages"} for row in observations):
            excerpts = json.dumps(results, ensure_ascii=False)
            assert "8000元" in excerpts and "1万元" in excerpts
        waiting_for_student = any(
            value.get("budget", value).get("status") == "needs_confirmation" for value in results
        )
        ids = context["candidate_ids"]
        if "read_local_edits" in inspected[-1] or "inspect_edit_context" in inspected[-1]:
            assert len(ids) == len(SECTIONS) and all(handle.startswith("P") for handle in ids)
        model_requests.append("decide")
        decision = {"outcome": "review" if waiting_for_student else "continue", "selected_ids": ids,
                    "reason": "等待学生确认科目调整。" if waiting_for_student else "已核对工具提供的依据。"}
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
    assert ready["patches"] and ready["proposed_verification"]["status"] == "passed"
    assert ok(client.get(project))["sections"] == SECTIONS

    saved = ok(client.post(url + "/apply", json=approval(notices, ready, ready["patches"])))
    assert saved["verification"]["status"] == "passed"
    assert len(model_requests) == 12
    current = ok(client.get(project))["sections"]
    assert current["summary"] == "本项目申请资助8000元。观察周期为六个月。"
    assert current["financing"] == "项目总成本9200元，其中申请资助8000元。"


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
