"""Evidence, money and localized edits across the four amendment roles."""
from copy import deepcopy

import pytest

from server.proposal.amendment_agents import (
    compare_notices,
    interview_budget,
    preview_edits,
    propose_edits,
    verify_draft,
)


SCOPE = {"school": "河南工业大学", "year": "2026", "track": "创新训练"}
ADJUSTMENT = {"item": "差旅费", "old_amount": 3000, "new_amount": 1800, "confirmed": True}


def notice(version, clause, school="河南工业大学", year="2026", track="创新训练"):
    return {
        "id": version,
        "original_name": f"{version}.txt",
        "extracted_text": f"{school} {year}年大学生创新训练计划 {track}项目通知\n{clause}",
    }


@pytest.fixture
def notices():
    return notice("旧通知", "每个项目资助上限为1万元。"), notice("新通知", "每个项目资助上限为8000元。")


@pytest.fixture
def sections():
    return {
        "abstract": "本项目总成本9200元，其中申请资助9200元。",
        "budget": "本项目申请资助9200元。\n差旅费3000元，材料费6200元。",
    }


@pytest.mark.parametrize("old_money,new_money", [
    ("1万元", "0.8万元"),
    ("一万元", "八千元"),
    ("10000元", "8000.50元"),
])
def test_cites_exact_notice_lines_and_converts_money(old_money, new_money):
    old = notice("旧通知", f"每个项目资助上限为{old_money}。")
    new = notice("新通知", f"每个项目资助上限为{new_money}。")
    comparison = compare_notices(old, new, scope=SCOPE)
    assert comparison["status"] == "ready"
    for source, document, amount in [
        (comparison["previous"], old, 10000),
        (comparison["current"], new, 8000.5 if ".50" in new_money else 8000),
    ]:
        assert source["source_id"] == document["id"]
        assert source["amount"] == amount
        assert source["quote"] and source["quote"] in document["extracted_text"]
        assert source["line"] == 2


@pytest.mark.parametrize("replacement", [
    notice("外校", "每个项目资助上限为8000元。", school="郑州大学"),
    notice("异年", "每个项目资助上限为8000元。", year="2025"),
    notice("缺条款", "项目总成本为8000元。"),
    notice("冲突", "每个项目资助上限为8000元。\n每个项目资助上限为7000元。"),
])
def test_unsupported_notice_cannot_produce_edits(notices, sections, replacement):
    comparison = compare_notices(notices[0], replacement, scope=SCOPE)
    assert comparison["status"] == "needs_review"
    interview = interview_budget(comparison, sections, ADJUSTMENT)
    assert interview["status"] == "needs_review"
    assert propose_edits(comparison, interview, sections) == []


def test_unchanged_cap_with_different_units(notices):
    same = notice("重排通知", "每个项目资助上限为0.8万元。")
    assert compare_notices(notices[1], same, scope=SCOPE)["status"] == "unchanged"


def test_roles_propose_only_grounded_funding_edits_and_verify_selected_patches(notices, sections):
    original = deepcopy(sections)
    comparison = compare_notices(*notices, scope=SCOPE)
    pending = interview_budget(comparison, sections)
    assert pending["status"] == "needs_confirmation"
    assert "1200" in pending["question"]
    assert propose_edits(comparison, pending, sections) == []

    answer = interview_budget(comparison, sections, ADJUSTMENT)
    assert answer["status"] == "ready"
    proposals = propose_edits(comparison, answer, sections)
    assert proposals
    assert len({proposal["id"] for proposal in proposals}) == len(proposals)
    for edit in proposals:
        assert sections[edit["section"]][edit["start"]:edit["end"]] == edit["before"]

    full = preview_edits(sections, proposals)
    assert sections == original
    assert full == {
        "abstract": "本项目总成本9200元，其中申请资助8000元。",
        "budget": "本项目申请资助8000元。\n差旅费1800元，材料费6200元。",
    }
    report = verify_draft(*notices, full, ADJUSTMENT, scope=SCOPE)
    assert report["status"] == "passed"
    assert not report["findings"]

    selected = [change["id"] for change in proposals if change["section"] == "budget"]
    partial = preview_edits(sections, proposals, selected)
    report = verify_draft(*notices, partial, ADJUSTMENT, scope=SCOPE)
    assert report["status"] == "issues"
    assert any(finding["section"] == "abstract" and "9200" in finding["quote"]
               and finding["quote"] in sections["abstract"] for finding in report["findings"])


@pytest.mark.parametrize("override", [
    {"confirmed": False},
    {"item": "设备费"},
    {"old_amount": 5000},
    {"new_amount": 2500},
    {"new_amount": -100},
])
def test_ungrounded_or_insufficient_adjustment_never_authorizes_edits(notices, sections, override):
    comparison = compare_notices(*notices, scope=SCOPE)
    answer = interview_budget(comparison, sections, {**ADJUSTMENT, **override})
    assert answer["status"] != "ready"
    assert propose_edits(comparison, answer, sections) == []


def test_conflicting_current_asks_require_clarification(notices, sections):
    sections["abstract"] = "本项目申请资助9000元。"
    comparison = compare_notices(*notices, scope=SCOPE)
    answer = interview_budget(comparison, sections, ADJUSTMENT)
    assert answer["status"] != "ready"
    assert propose_edits(comparison, answer, sections) == []


def test_historical_application_and_other_numbers_stay_in_place(notices, sections):
    sections["abstract"] += "\n去年的项目申请资助9200元。项目已收集9200份样本。"
    comparison = compare_notices(*notices, scope=SCOPE)
    answer = interview_budget(comparison, sections, ADJUSTMENT)
    assert answer["status"] == "ready"
    result = preview_edits(sections, propose_edits(comparison, answer, sections))
    assert "去年的项目申请资助9200元。项目已收集9200份样本。" in result["abstract"]
    assert verify_draft(*notices, result, ADJUSTMENT, scope=SCOPE)["status"] == "passed"


def test_preview_checks_offsets_and_choice_before_replacing_text(notices, sections):
    comparison = compare_notices(*notices, scope=SCOPE)
    answer = interview_budget(comparison, sections, ADJUSTMENT)
    proposals = propose_edits(comparison, answer, sections)
    assert preview_edits(sections, proposals, []) == sections
    edited = {**sections, "budget": "学生后来加了一句。\n" + sections["budget"]}
    with pytest.raises(ValueError):
        preview_edits(edited, proposals)
    with pytest.raises(ValueError):
        preview_edits(sections, proposals, ["unknown-patch"])
    assert edited["budget"].startswith("学生后来加了一句。")


@pytest.mark.parametrize("text", [
    "资助上限为8000元/人。", "资助上限为8000元起。",
    "资助上限为8000元至10000元。", "资助上限为8000至10000元。",
])
def test_per_person_minima_and_ranges_are_not_project_caps(notices, text):
    assert compare_notices(notices[0], notice("新通知", text), scope=SCOPE)["status"] == "needs_review"


def test_inline_notice_revision_must_agree_with_previous_document(notices):
    for initial, status in [("1万元", "ready"), ("12000元", "needs_review")]:
        new = notice("新通知", f"资助上限为{initial}，现调整至8000元。")
        result = compare_notices(notices[0], new, scope=SCOPE)
        assert result["status"] == status


def test_standalone_self_funded_items_stay_unmodified(notices, sections):
    separate_costs = "自筹资金用于差旅费3000元。差旅费3000元由企业承担。"
    sections["其他资金"] = separate_costs
    comparison = compare_notices(*notices, scope=SCOPE)
    answer = interview_budget(comparison, sections, ADJUSTMENT)
    assert answer["status"] == "ready"
    result = preview_edits(sections, propose_edits(comparison, answer, sections))
    assert result["其他资金"] == separate_costs
    assert verify_draft(*notices, result, ADJUSTMENT, scope=SCOPE)["status"] == "passed"


@pytest.mark.parametrize("new_identity", [
    {"school": "郑州大学"},
    {"year": "2025"},
])
def test_notices_cannot_cross_institutions_or_application_years_without_project_metadata(notices, new_identity):
    current = notice("新通知", "每个项目资助上限为8000元。", **new_identity)
    assert compare_notices(notices[0], current, scope={})["status"] == "needs_review"


@pytest.mark.parametrize("text", [
    "取消原资助上限8000元。", "项目资助上限为8000元。上述上限现已取消。",
    "本通知不适用于创新训练项目。\n项目资助上限为8000元。",
    "仅面向创业训练项目。\n项目资助上限为8000元。",
])
def test_canceled_cap_or_excluded_track_cannot_trigger_amendment(notices, sections, text):
    current = notice("新通知", text)
    comparison = compare_notices(notices[0], current, scope=SCOPE)
    assert comparison["status"] == "needs_review"
    assert verify_draft(notices[0], current, sections, scope=SCOPE)["status"] == "needs_review"


def test_verifier_reconstructs_the_confirmed_total_and_only_flags_the_wrong_chapter(notices, sections):
    compliant = "申请资助8000元。差旅费1800元。"
    for stale_request, kind in [(7950, "adjustment_mismatch"), (9200, "over_cap")]:
        wrong = {"abstract": f"申请资助{stale_request}元。", "budget": compliant}
        report = verify_draft(*notices, wrong, ADJUSTMENT, scope=SCOPE, original_sections=sections)
        assert report["status"] == "issues"
        assert [(f["section"], f["quote"], f["kind"]) for f in report["findings"]] == [
            ("abstract", wrong["abstract"], kind)]
    mixed = {"abstract": "申请资助9200元。", "budget": compliant}
    report = verify_draft(*notices, mixed, ADJUSTMENT, scope=SCOPE)
    assert [(f["section"], f["kind"]) for f in report["findings"]] == [("abstract", "over_cap")]


@pytest.fixture
def prior_decision():
    return {"adjustment": dict(ADJUSTMENT), "requested_amount": 9200, "revised_amount": 8000}


@pytest.mark.parametrize("remaining", ["requested", "item"])
def test_partial_continuation_reproposes_only_the_unapplied_amount(notices, sections, prior_decision, remaining):
    comparison = compare_notices(*notices, scope=SCOPE)
    first = interview_budget(comparison, sections, ADJUSTMENT)
    original_patches = propose_edits(comparison, first, sections)
    if remaining == "item":
        selected = [p["id"] for p in original_patches if p["kind"] == "requested"]
    else:
        selected = [p["id"] for p in original_patches if p["section"] == "budget"]
    partial = preview_edits(sections, original_patches, selected)

    resumed = interview_budget(comparison, partial, prior=prior_decision)
    assert resumed["status"] == "ready"
    assert resumed["revised_amount"] == 8000
    patches = propose_edits(comparison, resumed, partial)
    assert len(patches) == 1
    assert patches[0]["kind"] == remaining
    complete = preview_edits(partial, patches)
    assert complete == preview_edits(sections, original_patches)
    assert verify_draft(*notices, complete, scope=SCOPE, original_sections=partial,
                        prior=prior_decision)["status"] == "passed"
    assert interview_budget(comparison, complete, prior=prior_decision)["status"] == "no_change"


def test_continuation_rejects_third_figures_and_different_confirmation(notices, sections, prior_decision):
    comparison = compare_notices(*notices, scope=SCOPE)
    partial = {**sections, "budget": "本项目申请资助8000元。\n差旅费1800元，材料费6200元。"}
    changed = {**ADJUSTMENT, "item": "材料费", "old_amount": 6200, "new_amount": 5000}
    for draft, adjustment, prior in [
        (partial, changed, prior_decision),
        (partial, None, {**prior_decision, "requested_amount": "不明"}),
        (partial, None, {**prior_decision, "revised_amount": 7200}),
        (partial, None, {**prior_decision, "adjustment": {**ADJUSTMENT, "confirmed": False}}),
        ({**partial, "abstract": "申请资助7800元。"}, None, prior_decision),
        ({**partial, "budget": "本项目申请资助8000元。差旅费2000元。"}, None, prior_decision),
    ]:
        result = interview_budget(comparison, draft, adjustment, prior=prior)
        assert result["status"] == "needs_review"
        assert propose_edits(comparison, result, draft) == []


@pytest.mark.parametrize("clause", [
    "每项最高资助金额为8000元。", "每项资助经费最高不超过8000元。", "每个项目最多可申请资助8000元。",
])
def test_common_per_project_ceiling_wordings(notices, clause):
    updated = notice("修订版", clause)
    result = compare_notices(notices[0], updated, scope=SCOPE)
    assert result["status"] == "ready" and result["current"]["amount"] == 8000


def test_amount_column_offsets_follow_reordered_headers_and_units(notices):
    sections = {"budget": (
        "| 说明 | 金额（万元） | 科目 |\n| --- | --- | --- |\n"
        "| 0.92 | 0.92 | 申请资助 |\n| 0.30 | 0.30 | 差旅费 |")}
    comparison = compare_notices(*notices, scope=SCOPE)
    answer = interview_budget(comparison, sections, ADJUSTMENT)
    edits = propose_edits(comparison, answer, sections)
    assert preview_edits(sections, edits)["budget"].splitlines()[-2:] == [
        "| 0.92 | 0.8 | 申请资助 |", "| 0.30 | 0.18 | 差旅费 |"]


@pytest.mark.parametrize("header, row", [
    ("| 科目 | 金额（元） | 金额（万元） |", "| 申请资助 | 9200 | 0.92 |"),
    ("| 科目 | 金额（元） | 说明 |", "| 申请资助 | 0.92万元 | 本次申请 |"),
    ("| 科目 | 企业配套金额（元） | 说明 |", "| 申请资助 | 9200 | 本次申请 |"),
    ("| 科目 | 说明 | 金额（元） |", "| 申请资助 | 9200 |"),
])
def test_unclear_table_cannot_get_a_clean_verdict(notices, sections, header, row):
    sections["budget"] += "\n" + header + "\n| --- | --- | --- |\n" + row
    comparison = compare_notices(*notices, scope=SCOPE)
    assert interview_budget(comparison, sections, ADJUSTMENT)["status"] == "needs_review"
    assert verify_draft(*notices, sections, ADJUSTMENT, scope=SCOPE)["status"] == "needs_review"
