"""Public API behavior for role abstentions and student-controlled approvals."""
import json

import pytest
import server.app as app
from test_amendment_acceptance import ADJUSTMENT, SECTIONS, approval, ok, student


def model_gate(settings, monkeypatch):
    """Serve tool decisions through the real model adapter without a paid upstream."""
    def transport(self, _endpoint, payload, timeout):
        messages = payload["messages"]
        tools = payload["tools"]
        if tools:
            name = tools[0]["function"]["name"]
            return {"message": {"tool_calls": [{"id": "read", "function": {"name": name, "arguments": {}}}]}}
        tool_name = messages[-1]["tool_name"]
        ids = json.loads(messages[1]["content"])["candidate_ids"]
        rule = settings.get(tool_name)
        outcome = "review" if rule == "review" else "continue"
        selected = ids[:1] if rule == "first" else ids
        return {"message": {"content": json.dumps({"outcome": outcome, "selected_ids": selected, "reason": "依据核对"})}}
    monkeypatch.setattr(app.OllamaAgent, "_post", transport)


def body(notices):
    return {**notices, "mode": "agents", "llm_config": {"provider": "openai_compatible", "model": "bounded-model",
                                                         "base_url": "https://model.example.invalid/v1", "api_key": "fixture"},
            "adjustment": ADJUSTMENT}


@pytest.mark.parametrize(("tool", "expected_statuses"), [
    ("compare_notice_clauses", ["needs_review", "skipped", "skipped", "skipped"]),
    ("inspect_budget_gap", ["completed", "needs_review", "skipped", "skipped"]),
    ("read_local_edits", ["completed", "completed", "needs_review", "skipped"]),
    ("read_verification_packet", ["completed", "completed", "completed", "needs_review"]),
])
def test_model_abstention_withholds_patches_and_prevents_saving_using_its_snapshot(
    student, monkeypatch, tool, expected_statuses
):
    client, project, notices = student
    url = project + "/amendments"
    model_gate({tool: "review"}, monkeypatch)
    available = ok(client.post(url + "/preview", json={**notices, "adjustment": ADJUSTMENT}))["patches"]
    refusal = ok(client.post(url + "/preview", json=body(notices)))
    assert refusal["status"] == ("needs_confirmation" if tool == "inspect_budget_gap" else "needs_review")
    assert [row["status"] for row in refusal["trace"]] == expected_statuses
    assert refusal["patches"] == []
    invalid = approval(notices, refusal, available)
    invalid["offered_ids"] = []
    assert client.post(url + "/apply", json=invalid).status_code == 422
    assert ok(client.get(project))["sections"] == SECTIONS


def test_writer_selection_is_bound_to_snapshot_and_extra_change_is_refused(student, monkeypatch):
    client, project, notices = student
    url = project + "/amendments"
    model_gate({"read_local_edits": "first"}, monkeypatch)
    all_patches = ok(client.post(url + "/preview", json={**notices, "adjustment": ADJUSTMENT}))["patches"]
    reviewed = ok(client.post(url + "/preview", json=body(notices)))
    assert len(reviewed["patches"]) == 1
    selected = [p for p in all_patches if p["id"] != reviewed["patches"][0]["id"]][:1]
    unauthorized = approval(notices, reviewed, selected)
    unauthorized["offered_ids"] = [p["id"] for p in reviewed["patches"]]
    assert client.post(url + "/apply", json=unauthorized).status_code == 422
    unauthorized["offered_ids"] = [p["id"] for p in all_patches]
    assert client.post(url + "/apply", json=unauthorized).status_code == 409
    assert ok(client.get(project))["sections"] == SECTIONS


def test_agent_preview_requires_explicit_model_config(student, monkeypatch):
    client, project, notices = student
    def unexpected(*args, **kwargs):
        pytest.fail("A missing model selection must not invoke a provider.")
    monkeypatch.setattr(app, "_metered_invoke", unexpected)
    response = client.post(project + "/amendments/preview", json={**notices, "mode": "agents"})
    assert response.status_code == 422


def test_roles_can_choose_original_sources_and_select_a_single_inspected_clause(student, monkeypatch):
    client, project, notices = student
    evidence_read = {}
    scope_tools = ("read_notice_scope", "read_cap_passages")
    budget_tools = ("calculate_funding_gap", "find_budget_lines")

    def transport(self, _endpoint, payload, timeout):
        messages, schemas = payload["messages"], payload["tools"]
        names = {tool["function"]["name"] for tool in schemas}
        context = json.loads(messages[1]["content"])
        if schemas:
            if "compare_notice_clauses" in names:
                reads = [(name, {}) for name in scope_tools]
            elif "inspect_budget_gap" in names:
                reads = [(budget_tools[0], {}), (budget_tools[1], {"section": "budget"})]
            elif "read_local_edits" in names:
                reads = [("inspect_edit_context", {"patch_id": context["candidate_ids"][-1]})]
            else:
                reads = [("read_verification_packet", {})]
            return {"message": {"tool_calls": [
                {"id": str(i), "function": {"name": name, "arguments": args}} for i, (name, args) in enumerate(reads)]}}
        records = {m["tool_name"]: json.loads(m["content"]) for m in messages if m["role"] == "tool"}
        evidence_read.update(records)
        if "inspect_edit_context" in records:
            ids = [records["inspect_edit_context"]["candidate"]["id"]]
        else:
            ids = context["candidate_ids"]
        return {"message": {"content": json.dumps({"outcome": "continue", "selected_ids": ids, "reason": "核对原文"})}}

    monkeypatch.setattr(app.OllamaAgent, "_post", transport)
    result = ok(client.post(project + "/amendments/preview", json=body(notices)))
    assert [r["tools"] for r in result["trace"]] == [
        list(scope_tools), list(budget_tools), ["inspect_edit_context"], ["read_verification_packet"],
    ]
    assert evidence_read["read_notice_scope"]["scope"]["school"] == "青桥大学"
    assert evidence_read["read_cap_passages"]["current"]["clause"]["amount"] == 8000
    assert {row["section"] for row in evidence_read["find_budget_lines"]["excerpts"]} == {"budget"}
    assert evidence_read["calculate_funding_gap"]["shortfall"] == 1200
    patch, = result["patches"]
    inspected = evidence_read["inspect_edit_context"]["candidate"]
    assert inspected["id"].startswith("P") and inspected["id"] != patch["id"]
    assert result["trace"][2]["decision"]["selected_ids"] == [patch["id"]]
    assert (inspected["section"], inspected["before"], inspected["after"]) == (patch["section"], patch["before"], patch["after"])
    assert patch["quote"] in evidence_read["inspect_edit_context"]["chapter_excerpt"]
    checked = result["proposed_verification"]
    assert result["status"] == "ready_with_findings"
    assert checked["model_flagged_ids"] and set(checked["model_flagged_ids"]) == {f["id"] for f in checked["findings"]}


def test_unresolved_checks_withhold_all_model_and_rule_edits(student, monkeypatch):
    from proposal import amendment_agents as domain

    client, project, notices = student
    model_gate({}, monkeypatch)
    verify = domain.verify_draft

    def unresolved(previous, current, sections, *args, **kwargs):
        if sections != SECTIONS:
            return {"status": "needs_review", "reason": "当前资金范围需进一步核对", "findings": []}
        return verify(previous, current, sections, *args, **kwargs)

    monkeypatch.setattr(domain, "verify_draft", unresolved)
    for input_data in (body(notices), {**notices, "adjustment": ADJUSTMENT}):
        result = ok(client.post(project + "/amendments/preview", json=input_data))
        assert result["status"] == "needs_review" and result["patches"] == []
        assert result["proposed_verification"]["reason"] == "当前资金范围需进一步核对"
        if result["mode"] == "agents":
            assert result["trace"][-1]["status"] == "needs_review"


@pytest.fixture(params=["rules", "agents"])
def preview_mode(request, monkeypatch):
    if request.param == "agents":
        # This transport approves every candidate, so only the shared checks can stop an unsafe edit.
        model_gate({}, monkeypatch)
        return body({})
    return {"mode": "rules", "adjustment": ADJUSTMENT}


def test_mixed_track_notice_preserves_innovation_request(student, preview_mode):
    client, project, notices = student
    url = project + "/amendments"
    earlier = ok(client.post(url + "/preview", json={**notices, **preview_mode}))
    assert earlier["patches"]
    ok(client.patch("/api/documents/" + notices["current_document_id"] + "/confirm", json={
        "confirmed": True, "corrected_text": "青桥大学2026年大创项目申报通知\n一、创业训练项目\n"
        "每个项目的资助上限为8000元。\n二、创新训练项目\n维持原标准。",
    }))
    current = ok(client.post(url + "/preview", json={**notices, **preview_mode}))
    assert current["status"] == "needs_review" and current["patches"] == []
    assert "赛道" in current["notice"]["reason"]
    assert client.post(url + "/apply", json=approval(notices, earlier, earlier["patches"])).status_code == 409
    assert ok(client.get(project))["sections"] == SECTIONS


def test_enterprise_funding_stays_separate_on_save(student, preview_mode):
    client, project, notices = student
    url = project + "/amendments"
    budget = "企业配套预算（企业另行承担）\n差旅费3000元。\n学校资助预算\n差旅费3000元；材料费6200元。"
    outline = ok(client.get(project))["outline"]
    ok(client.put(project + "/outline", json={"outline": [*outline, {"id": "matching", "title": "企业配套经费明细"}]}))
    ok(client.put(project + "/sections/matching", json={"content": "差旅费3000元。"}))
    ok(client.put(project + "/sections/budget", json={"content": budget}))
    ready = ok(client.post(url + "/preview", json={**notices, **preview_mode}))
    saved = ok(client.post(url + "/apply", json=approval(notices, ready, ready["patches"])))
    sections = ok(client.get(project))["sections"]
    assert sections["matching"] == "差旅费3000元。"
    assert sections["budget"] == (
        "企业配套预算（企业另行承担）\n差旅费3000元。\n学校资助预算\n差旅费1800元；材料费6200元。")
    assert saved["verification"]["status"] == "passed"


def test_table_amounts_are_reported_until_accepted(student, preview_mode):
    client, project, notices = student
    url = project + "/amendments"
    table = ("| 科目 | 金额（元） | 说明 |\n| --- | ---: | --- |\n"
             "| 申请资助 | 9200 | 本次申请 |\n| 差旅费 | 3000 | 实地调研 |")
    ok(client.put(project + "/sections/budget", json={"content": SECTIONS["budget"] + "\n" + table}))
    ready = ok(client.post(url + "/preview", json={**notices, **preview_mode}))
    prose = [patch for patch in ready["patches"] if "|" not in patch["quote"]]
    partial = ok(client.post(url + "/apply", json=approval(notices, ready, prose)))
    assert partial["verification"]["status"] == "issues"
    assert {f["quote"] for f in partial["verification"]["findings"]} == set(table.splitlines()[2:])
    draft = ok(client.get(project))["sections"]
    assert "申请资助8000元" in draft["summary"] and draft["budget"].endswith(table)
    remaining = ok(client.post(url + "/preview", json={**notices, **preview_mode, "adjustment": None}))
    final = ok(client.post(url + "/apply", json=approval(notices, remaining, remaining["patches"], None)))
    assert final["verification"]["status"] == "passed"
    assert ok(client.get(project))["sections"]["budget"].endswith(table.replace("9200", "8000").replace("3000", "1800"))
