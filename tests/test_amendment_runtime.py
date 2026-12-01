"""Model-facing handles and evidence choices at the four-role workflow boundary."""
import json
from types import SimpleNamespace

import pytest

from server.proposal import amendment_runtime as runtime


def mode_inputs():
    def notice(doc_id, cap):
        return {"id": doc_id, "original_name": "创新训练通知", "extracted_text": f"创新训练项目。每个项目资助上限为{cap}元。"}
    return (notice("original", 10000), notice("revision", 8000),
            {"summary": "申请资助9200元。", "budget": "差旅费3000元。"}, {"track": "创新训练"},
            {"item": "差旅费", "confirmed": True, "old_amount": 3000, "new_amount": 1800})


@pytest.mark.parametrize("selection", ["inspected", "uninspected", "other_role"])
def test_model_selects_bound_handles_only_from_evidence_read_during_its_own_turn(monkeypatch, selection):
    contexts = {}
    args = mode_inputs()
    rule_candidates = runtime.plan_amendment(*args)["patches"]
    assert len(rule_candidates) == 2

    def read(messages, schemas):
        context = json.loads(messages[1]["content"])
        default = context["default_tool"]
        contexts[default] = context
        if schemas:
            assert [default] in context["evidence_plans"]
            chosen = "inspect_edit_context" if default == "read_local_edits" else default
            arguments = {"patch_id": "P2"} if chosen == "inspect_edit_context" else {}
            return {"tool_calls": [{"id": "call", "function": {"name": chosen, "arguments": arguments}}]}
        ids = []
        if default == "read_local_edits":
            inspected = json.loads(next(m["content"] for m in messages if m["role"] == "tool"))
            assert context["candidate_ids"] == ["P1", "P2"]
            assert inspected["candidate"]["id"] == "P2"
            assert not any(p["id"] in json.dumps(inspected) for p in rule_candidates)
            ids = [{"inspected": "P2", "uninspected": "P1", "other_role": "F1"}[selection]]
        if default == "read_verification_packet":
            packet = json.loads(next(m["content"] for m in messages if m["role"] == "tool"))
            assert packet["draft"]["independent_checks"]["findings"][0]["id"] == "F1"
            ids = ["F1"]
        return {"content": json.dumps({"outcome": "continue", "selected_ids": ids, "reason": "引用刚读取的证据"})}

    monkeypatch.setattr(runtime, "bind_model", lambda *_: read)
    result = runtime.plan_amendment(*args, model=SimpleNamespace(model="test"))
    actual = [r for r in result["trace"] if r["role"] == "writer"][0]
    assert all("decision_rule" not in ctx for ctx in contexts.values())
    if selection != "inspected":
        assert actual["status"] == "needs_review"
        assert not result["patches"] and "read_verification_packet" not in contexts
        return
    assert result["patches"] == [rule_candidates[1]]
    assert actual["decision"]["selected_ids"] == [rule_candidates[1]["id"]]
    report = result["proposed_verification"]
    assert report["model_flagged_ids"] == [report["findings"][0]["id"]]
    assert report["model_flagged_ids"] != ["F1"]


def read_role_packets(monkeypatch, documents_and_draft, *, prior=None):
    """Read both official evidence plans through the model adapter in a single turn."""
    packets = {}

    def model_call(messages, schemas):
        context = json.loads(messages[1]["content"])
        if schemas:
            default = context["default_tool"]
            if default == "compare_notice_clauses":
                requests = [(default, {}), ("read_notice_scope", {}), ("read_cap_passages", {})]
            elif default == "inspect_budget_gap":
                requests = [(default, {}), ("calculate_funding_gap", {}), ("find_budget_lines", {"section": "budget"})]
            else:
                requests = [(default, {})]
            return {"tool_calls": [
                {"id": f"read-{index}", "function": {"name": name, "arguments": arguments}}
                for index, (name, arguments) in enumerate(requests)
            ]}
        reads = {m["tool_name"]: json.loads(m["content"]) for m in messages if m["role"] == "tool"}
        packets.update(reads)
        return {"content": json.dumps({
            "outcome": "continue", "selected_ids": context["candidate_ids"], "reason": "已检查收到的材料",
        })}

    monkeypatch.setattr(runtime, "bind_model", lambda *_: model_call)
    result = runtime.plan_amendment(*documents_and_draft, prior=prior, model=SimpleNamespace(model="review-test"))
    return packets, result


def test_notice_role_receives_the_same_identified_original_and_revision_on_both_read_paths(monkeypatch):
    previous, current, sections, scope, adjustment = mode_inputs()
    # Duplicate filenames are common for multiple revisions of a school notice.
    assert previous["original_name"] == current["original_name"]
    packets, _ = read_role_packets(monkeypatch, (previous, current, sections, scope, adjustment))
    for key, doc, version, amount in [
        ("previous", previous, "旧版通知", 10000), ("current", current, "修订版通知", 8000),
    ]:
        combined = packets["compare_notice_clauses"][key]
        contextual = packets["read_cap_passages"][key]
        assert contextual["version"] == combined["version"] == version
        assert combined["source_id"] == contextual["source_id"] == doc["id"]
        assert contextual["clause"]["amount"] == combined["amount"] == amount
        assert contextual["clause"]["quote"] == combined["quote"] == f"每个项目资助上限为{amount}元。"


@pytest.mark.parametrize("kind", ["submitted", "missing", "unchecked", "string_flag", "invalid_fact", "receipt"])
def test_interview_evidence_includes_student_input_from_its_actual_source(monkeypatch, kind):
    previous, current, sections, scope, adjustment = mode_inputs()
    receipt = None
    if kind == "missing":
        adjustment = None
    elif kind == "unchecked":
        adjustment = {**adjustment, "confirmed": False}
    elif kind == "string_flag":
        adjustment = {**adjustment, "confirmed": "true"}
    elif kind == "invalid_fact":
        # The student explicitly confirmed this input, but the draft does not support it.
        adjustment = {**adjustment, "old_amount": 3300}
    elif kind == "receipt":
        receipt = {"adjustment": adjustment, "requested_amount": 9200, "revised_amount": 8000}
        sections = {**sections, "summary": "申请资助8000元。"}
        adjustment = None
    packets, result = read_role_packets(monkeypatch, (previous, current, sections, scope, adjustment), prior=receipt)
    combined = packets["inspect_budget_gap"]
    calculated = packets["calculate_funding_gap"]
    confirmation = combined["student_confirmation"]
    assert confirmation == calculated["student_confirmation"]
    actual_input = receipt["adjustment"] if receipt else adjustment
    assert confirmation["input"] == actual_input
    assert confirmation["confirmed"] is (actual_input is not None and actual_input["confirmed"] is True)
    assert isinstance(confirmation["source"], str) and confirmation["source"]
    assert isinstance(confirmation["statement"], str) and confirmation["statement"]
    assert set(confirmation) == {"confirmed", "input", "source", "statement"}
    if confirmation["confirmed"]:
        assert actual_input["item"] in confirmation["statement"]
        assert str(actual_input["old_amount"]) in confirmation["statement"]
        assert str(actual_input["new_amount"]) in confirmation["statement"]
    if kind == "missing":
        assert "确认" in confirmation["statement"] and all(n not in confirmation["statement"] for n in ("3000", "1800"))
    if kind == "invalid_fact":
        assert result["interview"]["status"] != "ready"
    if kind == "receipt":
        assert "回执" in confirmation["source"]
    elif actual_input is not None:
        assert "本次" in confirmation["source"]
    assert calculated["cap"] == combined["budget"]["cap"] == 8000
    assert calculated["shortfall"] == combined["budget"]["shortfall"] == 1200
    assert {"section": "budget", "quote": sections["budget"]} in combined["excerpts"]
    assert {"section": "budget", "quote": sections["budget"]} in packets["find_budget_lines"]["excerpts"]


def test_budget_reads_report_absent_item_and_keep_the_submitted_row_after_a_long_preface(monkeypatch):
    previous, current, sections, scope, adjustment = mode_inputs()
    long_preface = "\n".join(f"成本说明第{i}行：材料费仅作登记。" for i in range(20))
    for suffix in ("", "\n原始记录：差旅费3000元。"):
        draft = {**sections, "budget": long_preface + suffix}
        packets, _ = read_role_packets(monkeypatch, (previous, current, draft, scope, adjustment))
        for name in ("inspect_budget_gap", "find_budget_lines"):
            evidence = packets[name]
            assert evidence["limited"]
            assert len(evidence["excerpts"]) <= 16
            if suffix:
                assert {"section": "budget", "quote": "原始记录：差旅费3000元。"} in evidence["excerpts"]
            else:
                assert "没有找到" in evidence["excerpt_note"] and "差旅费" in evidence["excerpt_note"]


def test_replayed_confirmation_keeps_receipt_provenance_if_api_hydrates_the_form(monkeypatch):
    previous, current, sections, scope, adjustment = mode_inputs()
    receipt = {"adjustment": adjustment, "requested_amount": 9200, "revised_amount": 8000}
    packets, _ = read_role_packets(monkeypatch, (previous, current, sections, scope, dict(adjustment)), prior=receipt)
    assert "回执" in packets["calculate_funding_gap"]["student_confirmation"]["source"]


@pytest.mark.parametrize("new_clause,expected", [
    ("每个项目资助上限为7600元。", "ready"),
    ("每个项目资助上限为7600元。每个项目资助上限为5400元。", "needs_review"),
])
def test_native_and_local_notice_judgment_compares_editions_separately(monkeypatch, new_clause, expected):
    from server.proposal.amendment_model import ROLE_JUDGMENT, _local_exchange

    old, revised, sections, scope, adjustment = mode_inputs()
    revised = {**revised, "extracted_text": "创新训练项目。" + new_clause}
    inspected = []
    def capture(messages, tools):
        if tools:
            return {"tool_calls": [{"function": {"name": "compare_notice_clauses", "arguments": {}}}]}
        local, _ = _local_exchange(messages, [])
        assert local[0]["content"] == messages[0]["content"]
        assert messages[0]["content"].count(ROLE_JUDGMENT["notice"]) == 1
        assert "同一版、同一适用范围" in messages[0]["content"]
        assert "旧版与修订版额度不同是一次修订" in messages[0]["content"]
        assert "decision_rule" not in json.loads(messages[1]["content"])
        observed = json.loads(local[1]["content"])["observations"][0]["result"]
        assert observed["previous"]["source_id"] == old["id"] and observed["current"]["source_id"] == revised["id"]
        inspected.append(observed["status"])
        return {"content": '{"outcome":"review","reason":"测试停止本轮","selected_ids":[]}'}

    monkeypatch.setattr(runtime, "bind_model", lambda *_: capture)
    runtime.plan_amendment(old, revised, sections, scope, adjustment, model=SimpleNamespace(model="fixture"))
    assert inspected == [expected]
