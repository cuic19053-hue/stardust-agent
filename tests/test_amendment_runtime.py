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
    assert all(ctx["decision_rule"] for ctx in contexts.values())
    if selection != "inspected":
        assert actual["status"] == "needs_review"
        assert not result["patches"] and "read_verification_packet" not in contexts
        return
    assert result["patches"] == [rule_candidates[1]]
    assert actual["decision"]["selected_ids"] == [rule_candidates[1]["id"]]
    report = result["proposed_verification"]
    assert report["model_flagged_ids"] == [report["findings"][0]["id"]]
    assert report["model_flagged_ids"] != ["F1"]
