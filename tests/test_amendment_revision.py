"""A grounded verifier referral allows one editorial pass and no implicit write."""
from collections import Counter
import json
from types import SimpleNamespace

import pytest

from server.proposal import amendment_runtime as workflow
from server.proposal.agent import ModelUnavailable


def run(monkeypatch, *, second="all", first_check="review", final_check="continue",
        partial=True, confirmed=True):
    def doc(edition, amount):
        return {"id": edition, "original_name": "创新训练通知", "extracted_text": f"创新训练项目。每个项目资助上限为{amount}元。"}
    sections = {"abstract": "申请资助9200元。", "budget": "差旅费3000元。",
                "financing": "项目总成本9200元，其中申请资助9200元。"}
    original = dict(sections)
    adjustment = {"item": "差旅费", "old_amount": 3000, "new_amount": 1800, "confirmed": True} if confirmed else None
    seen = Counter()
    feedback = []
    def call(messages, schemas):
        context = json.loads(messages[1]["content"])
        role = context["role"]
        ids = context["candidate_ids"]
        if schemas:
            seen[role] += 1
            name = context["default_tool"]
            if first_check == "partial_read" and role == "verifier":
                name = "read_draft_evidence"
            return {"tool_calls": [{"function": {"name": name, "arguments": {}}}]}
        data = json.loads(messages[-1]["content"])
        outcome = "continue"
        if role == "writer":
            first_selection = [handle for handle, section in zip(ids, context["chapter_index"]) if section != "financing"]
            if seen[role] == 1:
                ids = first_selection if partial else ids
            else:
                assert set(context["candidate_ids"]) == {row["id"] for row in data["candidates"]}
                review = data["verifier_feedback"]
                assert not set(context["candidate_ids"]).intersection(review["previously_selected"])
                assert [row["referred_finding"]["id"] for row in data["candidates"]] == [f["id"] for f in review["findings"]]
                assert data["confirmed_adjustment"]["confirmed"] and data["notice_clause"]["amount"] == 8000
                # The narrowed decision task must reach both native tool callers and the loopback wire.
                from server.proposal.amendment_model import _local_exchange
                wire, schema = _local_exchange(messages, [])
                assert json.loads(wire[1]["content"])["context"]["revision_task"] == context["revision_task"]
                assert set(schema["properties"]["actions"]["properties"]) == set(context["candidate_ids"])
                feedback.append(review)
                if second == "previous_only":
                    ids = review["previously_selected"]
                if second == "empty":
                    ids = []
                if second == "different_partial":
                    ids = [ids[-1]]
                if second == "decline":
                    outcome = "review"
                if second == "malformed":
                    return {"content": '{"not_a_decision": true}'}
        elif role == "verifier":
            if seen[role] == 1 and first_check == "timeout":
                raise ModelUnavailable("provider timed out")
            if seen[role] == 1 and first_check == "malformed":
                return {"content": "?"}
            if seen[role] == 1 and first_check in ("review", "partial_read", "unflagged"):
                outcome = "review"
                if first_check == "unflagged":
                    ids = []
            else:
                outcome = final_check
        return {"content": json.dumps({"outcome": outcome, "selected_ids": ids, "reason": "核对工具证据"})}

    monkeypatch.setattr(workflow, "bind_model", lambda *_: call)
    result = workflow.plan_amendment(doc("old", 10000), doc("revision", 8000), sections,
                                     {"track": "创新训练"}, adjustment, model=SimpleNamespace(model="bounded"))
    assert sections == original
    return result, seen, feedback


def test_revised_selection_uses_original_evidence_and_gets_independent_preview(monkeypatch):
    result, seen, feedback = run(monkeypatch)
    assert seen == {"notice": 1, "interview": 1, "writer": 2, "verifier": 2}
    assert [(r["role"], r.get("round", 1)) for r in result["trace"]] == [
        ("notice", 1), ("interview", 1), ("writer", 1), ("verifier", 1), ("writer", 2), ("verifier", 2),
    ]
    assert sum(r["model_calls"] for r in result["trace"]) == 12
    referral, followup = result["trace"][3:5]
    assert referral["revision_requested"] and followup["feedback"] == feedback[0]
    issue, = feedback[0]["findings"]
    assert issue["id"] in referral["decision"]["selected_ids"]
    assert followup["additions"] == followup["decision"]["selected_ids"]
    assert len(followup["additions"]) == 1
    assert followup["feedback"]["candidate_referrals"] == [
        {"patch_id": followup["additions"][0], "finding_id": issue["id"]},
    ]
    assert set(followup["previously_approved_ids"]) == set(result["trace"][2]["decision"]["selected_ids"])
    assert not set(followup["additions"]).intersection(followup["previously_approved_ids"])
    assert {p["id"] for p in result["patches"]} == set(followup["additions"] + followup["previously_approved_ids"])
    assert issue["section"] == "financing" and "9200" in issue["quote"] and issue["source"]["source_id"] == "revision"
    assert result["status"] == "ready" and result["proposed_verification"]["status"] == "passed"
    assert len(result["patches"]) == 3


@pytest.mark.parametrize("choice", ["previous_only", "empty", "decline", "malformed"])
def test_no_second_verifier_or_offers_without_new_valid_writer_selection(monkeypatch, choice):
    result, seen, _ = run(monkeypatch, second=choice)
    assert seen["writer"] == 2 and seen["verifier"] == 1
    assert result["status"] == "needs_review" and not result["patches"]


def test_another_referral_never_starts_a_third_editorial_pass(monkeypatch):
    result, seen, _ = run(monkeypatch, second="different_partial", final_check="review")
    assert sum(seen.values()) == 6 and sum(r["model_calls"] for r in result["trace"]) == 12
    assert result["status"] == "needs_review" and not result["patches"]


@pytest.mark.parametrize("gate", ["unflagged", "partial_read", "malformed"])
def test_verifier_must_report_a_concrete_finding_after_reading_both_sources(monkeypatch, gate):
    result, seen, _ = run(monkeypatch, first_check=gate)
    assert seen["writer"] == seen["verifier"] == 1
    assert not result["patches"] and result["status"] == "needs_review"


def test_accepted_partial_preview_is_offered_without_extra_model_calls(monkeypatch):
    result, seen, _ = run(monkeypatch, first_check="continue")
    assert seen["writer"] == seen["verifier"] == 1
    assert result["status"] == "ready_with_findings" and len(result["patches"]) == 2


def test_missing_confirmation_or_complete_writer_selection_cannot_self_revise(monkeypatch):
    result, seen, _ = run(monkeypatch, confirmed=False)
    assert not seen["writer"] and not seen["verifier"] and not result["patches"]
    complete, seen, _ = run(monkeypatch, partial=False, first_check="review")
    assert not complete["patches"] and seen["writer"] == seen["verifier"] == 1


def test_timeout_is_not_a_verifier_referral(monkeypatch):
    with pytest.raises(ModelUnavailable, match="timed out"):
        run(monkeypatch, first_check="timeout")



def test_duplicate_mentions_use_exact_positions_in_the_edited_preview():
    domain = workflow.domain
    sections = {"summary": "申请资助9,200元。\n申请资助9200元。\n申请资助9200元。", "budget": "差旅费3000元。"}
    def doc(key, amount):
        return {"id": key, "original_name": "创新训练通知", "extracted_text": f"创新训练项目。每个项目资助上限为{amount}元。"}
    old, revised = doc("old", 10000), doc("revision", 8000)
    scope = {"track": "创新训练"}
    adjustment = {"item": "差旅费", "old_amount": 3000, "new_amount": 1800, "confirmed": True}
    notice = domain.compare_notices(old, revised, scope=scope)
    patches = domain.propose_edits(notice, domain.interview_budget(notice, sections, adjustment), sections)
    first, second, third = [p for p in patches if p["section"] == "summary"]
    # Removing the thousands separator shifts all subsequent positions by one character.
    selected = {first["id"]}
    preview = domain.preview_edits(sections, patches, selected)
    report = domain.verify_draft(old, revised, preview, adjustment, scope=scope, original_sections=sections)
    left, right = [f for f in report["findings"] if f["section"] == "summary"]
    assert left["quote"] == right["quote"]
    assert left["start"] == second["start"] - 1 and right["end"] == third["end"] - 1
    assert workflow._referred_patches(patches, selected, [right]) == {third["id"]: right}
    assert workflow._referred_patches(patches, selected, [left]) == {second["id"]: left}
    # Quote-only findings or overlapping original candidates cannot justify another model call.
    assert not workflow._referred_patches(patches, selected, [{k:v for k,v in right.items() if k != "start"}])
    assert not workflow._referred_patches([*patches, {**third, "id": "duplicate"}], selected, [right])
