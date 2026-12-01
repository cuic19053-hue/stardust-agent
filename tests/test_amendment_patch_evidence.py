"""Writer tools expose the precise occurrence a student would be asked to change."""
import json
from types import SimpleNamespace

import pytest

from server.proposal import amendment_runtime as runtime
from server.proposal.amendment_agents import preview_edits
from test_amendment_runtime import mode_inputs


@pytest.fixture
def patch_reads(monkeypatch):
    previous, current, _, scope, adjustment = mode_inputs()
    summary_sentence = "项目总成本9200元，其中申请资助9200元。"
    sections = {
        "summary": "📝" + "调研说明，" * 18 + summary_sentence + "本轮申请资助9200元。" + "数据复核，" * 18,
        "budget": "申请资助9200元。差旅费3000元。",
    }
    reads = {}
    results = {}
    for tool_name in ("read_local_edits", "inspect_edit_context"):
        def model_call(messages, schemas):
            context = json.loads(messages[1]["content"])
            default = context["default_tool"]
            if schemas:
                if default == "read_local_edits" and tool_name == "inspect_edit_context":
                    requests = [(tool_name, {"patch_id": handle}) for handle in context["candidate_ids"]]
                else:
                    requests = [(default, {})]
                return {"tool_calls": [
                    {"id": str(i), "function": {"name": name, "arguments": args}}
                    for i, (name, args) in enumerate(requests)
                ]}
            selected = context["candidate_ids"]
            if default == "read_local_edits":
                responses = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
                candidates = (responses[0]["candidates"] if tool_name == "read_local_edits"
                              else [r["candidate"] for r in responses])
                reads[tool_name] = {c["id"]: c for c in candidates}
                selected = [c["id"] for c in candidates if summary_sentence in c["quote"]]
                assert len(selected) == 1
            return {"content": json.dumps({
                "outcome": "continue", "selected_ids": selected, "reason": "已核对现场证据",
            })}

        monkeypatch.setattr(runtime, "bind_model", lambda *_: model_call)
        results[tool_name] = runtime.plan_amendment(
            previous, current, sections, scope, adjustment, model=SimpleNamespace(model="evidence-test"),
        )
    return sections, reads, results


def test_writer_reads_use_the_same_character_span_and_preserve_surrounding_text(patch_reads):
    sections, reads, _ = patch_reads
    combined = reads["read_local_edits"]
    assert combined == reads["inspect_edit_context"]
    assert len(combined) == 4
    expected = {
        ("summary", sections["summary"].index("其中申请资助") + len("其中申请资助")): "申请资助",
        ("summary", sections["summary"].index("本轮申请资助") + len("本轮申请资助")): "申请资助",
        ("budget", len("申请资助")): "申请资助",
        ("budget", sections["budget"].index("差旅费") + len("差旅费")): "差旅费",
    }
    assert {(row["section"], row["section_start"]): row["amount_field"] for row in combined.values()} == expected
    for row in combined.values():
        text = sections[row["section"]]
        start, end, offset = row["section_start"], row["section_end"], row["excerpt_start"]
        before, after = row["before_excerpt"], row["after_excerpt"]
        left, right = start - offset, end - offset
        assert 0 <= offset <= start < end <= len(text)
        assert 0 <= left <= 48 and 0 <= len(before) - right <= 48
        assert text[start:end] == before[left:right] == row["before"]
        assert text[offset:offset + len(before)] == before
        assert row["quote"] in text
        assert after == before[:left] + row["after"] + before[right:]
        if "其中申请资助" in row["quote"]:
            assert "项目总成本9200元，其中申请资助8000元。" in after


def test_writer_can_select_one_identical_request_and_leave_other_occurrences_for_review(patch_reads):
    sections, _, results = patch_reads
    for result in results.values():
        (selected,) = result["patches"]
        assert selected["section"] == "summary"
        accepted = preview_edits(sections, [selected])
        assert accepted["summary"] == sections["summary"].replace("其中申请资助9200元", "其中申请资助8000元")
        assert "总成本9200元" in accepted["summary"] and "本轮申请资助9200元" in accepted["summary"]
        assert accepted["budget"] == sections["budget"]
        assert result["status"] == "ready_with_findings"
        stale = [(f["section"], f["quote"]) for f in result["proposed_verification"]["findings"]
                 if f["kind"] == "over_cap"]
        assert ("summary", "本轮申请资助9200元。") in stale
        assert ("budget", "申请资助9200元。") in stale
