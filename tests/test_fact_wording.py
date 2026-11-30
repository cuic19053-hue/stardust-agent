import json

import pytest
from fastapi.testclient import TestClient

import server.app as app
from proposal.claim_audit import audit_claims
from proposal.review_runs import ReviewRuns
from proposal.review_worker import ReviewWorker

from test_claim_audit import source, workspace  # shared isolated workbench


# Each triple changes exactly one important aspect between the two drafts.
CASES = [
    ("拟访谈三位老师", "计划访谈3名教师", "已访谈3名教师", "访谈进度"),
    ("团队准备对十二位学生进行访谈", "本团队拟访谈12名学生", "本团队拟访谈21名学生", "访谈人数"),
    ("尚未访谈两名居民", "还未访谈2位居民", "已经访谈2位居民", "访谈进度"),
    ("团队拟访谈五位教师", "本团队计划访谈5名老师", "本人计划访谈5名老师", "访谈主体"),
    ("设备预算约一万元", "设备预算大约10000元", "设备预算10000元", "金额是否为估算"),
    ("耗材预算为0.12万元", "耗材预算1200元", "耗材已支出1200元", "款项性质"),
    ("差旅实际支出3200元", "差旅已支出0.32万元", "差旅已支出32000元", "金额"),
    ("团队获得校园设计赛二等奖", "本团队荣获校园设计赛二等奖", "本人荣获校园设计赛二等奖", "获奖主体"),
    ("本人获得校级优秀奖", "我本人荣获校级优秀奖", "团队荣获校级优秀奖", "获奖主体"),
    ("项目启动日期为2026年4月8日", "项目启动时间为2026-04-08", "项目启动时间为2026-08-04", "日期"),
    ("调研时间为2028年2月29日", "调研日期为2028/02/29", "调研日期为2028/02/28", "日期"),
]


@pytest.mark.parametrize("original,good,bad,label", CASES)
def test_minimal_pairs(workspace, original, good, bad, label):
    store, _, project = workspace
    doc = source(store, project, "[行 1] " + original + "。")
    body = good + "[来源：记录.txt，行 1]。" + bad + "[来源：记录.txt，行 1]。"
    result = audit_claims(project, {"s": body}, [doc])
    accepted, flagged = result["claims"]
    assert accepted["status"] == "matched_paraphrase" and not accepted.get("warning")
    assert accepted["evidence"]["quote"] == original + "。"
    assert flagged["status"] == "needs_review" and flagged["differences"] == [label]
    assert flagged["cited_passage"]["source_ref"] == "行 1"
    assert original in flagged["suggestion"] and len(result["warnings"]) == 1


@pytest.mark.parametrize("original", ["假设拟访谈三位老师。", "拟访谈三位老师？", "范文里写道：拟访谈三位老师。",
                                     "拟访谈三至五位老师。", "如果获批，拟访谈三位老师。", "拟访谈三位居民。"])
def test_insufficient_context_never_certifies_or_supplies_a_replacement(workspace, original):
    store, _, project = workspace
    doc = source(store, project, "[行 1] " + original)
    row, = audit_claims(project, {"s": "计划访谈3名教师。"}, [doc])["claims"]
    assert row["status"] == "needs_review" and not row.get("suggestion") and not row.get("evidence")


def test_ambiguity_wrong_location_and_unseen_passage(workspace):
    store, _, project = workspace
    doc = source(store, project, "[行 1] 拟访谈三位老师。\n[行 2] 已访谈三位老师。")
    text = "计划访谈3名教师"
    def check(claim, retrieved=None):
        return audit_claims(project, {"s": claim}, [doc], retrieved=retrieved)["claims"][0]
    assert check(text)["wording_relation"] == "ambiguous"
    assert check(text + "[来源：记录.txt，行 1]")["status"] == "matched_paraphrase"
    assert check(text + "[来源：记录.txt，行 2]")["differences"] == ["访谈进度"]
    assert check(text + "[来源：记录.txt，行 7]")["status"] == "needs_review"
    assert check(text, [])["status"] == "needs_review"
    row = check(text + "[来源：记录.txt，行 1]", [
        {"document_id": doc["id"], "source_name": "记录.txt", "source_ref": "行 2", "text": "拟访谈三位老师。"}])
    assert not row.get("evidence") and not row.get("suggestion")


def test_student_preview_pins_paraphrase_and_invalidates_an_updated_revision(workspace):
    store, _, p = workspace
    doc = source(store, p, "[行 1] 设备预算为一万元。")
    store.add_message(p["id"], "assistant", "<WritingBlock variant=\"document\">## 观测基础\n设备预算10000元。</WritingBlock>")
    with TestClient(app.app) as client:
        base = "/api/projects/" + p["id"]
        preview = client.get(base + "/chat-drafts").json()
        item, = preview["items"]
        assert item["fact_checks"][0]["status"] == "matched_paraphrase"
        result = client.post(base + "/chat-drafts/confirm", json={"snapshot": preview["snapshot"],
            "items": [{"id": item["id"], "replace_existing": True}]})
        result.raise_for_status()
        store.apply_document_review(doc["id"], 1, "[行 1] 设备预算为一万元。\n[行 2] 附新说明。", "ready", True, [])
        live = client.post(base + "/validate").json()["claim_audit"]["claims"][0]
        assert live["status"] == "needs_review" and "版本" in live["warning"]


def test_model_review_receives_bound_pairs_once_and_preserves_the_saved_sentence(workspace):
    store, _, p = workspace
    text = "[行 1] 拟访谈三位老师。\n[行 2] 团队获得校园设计赛二等奖。"
    doc = source(store, p, text)
    store.replace_chunks(doc["id"], [{"source_ref": "行 1", "content": text}], expected_text=text)
    body = "本人荣获校园设计赛二等奖[来源：记录.txt，行 2]。"
    store.update_project(p["id"], sections={"foundation": body})
    runs = ReviewRuns(store)
    runs.submit(p["id"], "facts", runs.current(p["id"]), "model", "test-model")
    calls = []
    def infer(_, content, schema):
        calls.append(content["wording_pairs"])
        return {"content": json.dumps({"issues": []})}
    with ReviewWorker(store, model_call=infer) as worker:
        report = worker.run_once()["report"]
    assert report["wording_checks"][0]["cited_passage"]["source_ref"] == "行 2"
    assert len(calls) == 1 and len(calls[0]) == 1
    assert calls[0][0]["source_quote"] == "团队获得校园设计赛二等奖。"
    issue, = [i for i in report["issues"] if i.get("check_code", "").startswith("fact_wording_")]
    assert issue["citations"][0]["id"] == calls[0][0]["evidence_id"] and "获奖主体" in issue["problem"]
    assert report["prompt_version"].endswith("+wording-v1")
    assert store.get_project(p["id"])["sections"]["foundation"] == body


def test_wording_model_advice_requires_the_corresponding_quote_and_cannot_overrule_a_match(workspace):
    store, _, p = workspace
    src = ["拟访谈三位老师。", "耗材预算为1200元。"]
    lines = [f"[行 {i}] {q}" for i, q in enumerate(src, 1)]
    original = "\n".join(lines)
    doc = source(store, p, original)
    store.replace_chunks(doc["id"], [{"source_ref": f"行 {i}", "content": t} for i, t in enumerate(lines, 1)],
                         expected_text=original)
    confirmed = "计划访谈3名教师"
    unclear = "来访的三位教师已经接受了访谈"
    cost = "耗材已支出1200元"
    body = f"{confirmed}[来源：记录.txt，行 1]。\n{unclear}[来源：记录.txt，行 1]。\n{cost}[来源：记录.txt，行 2]。"
    store.update_project(p["id"], sections={"foundation": body})
    runs = ReviewRuns(store)
    runs.submit(p["id"], "ai-suggestions", runs.current(p["id"]), "model", "test-model")
    def infer(_, content, schema):
        pairs = {r["draft_quote"]: r for r in content["wording_pairs"]}
        def citation(claim):
            ref = pairs[claim]
            return [{"id": ref["evidence_id"], "quote": ref["source_quote"]}]
        def issue(q, citations):
            return {"section_id": "foundation", "draft_quote": q, "kind": "writing_suggestion",
                    "problem": "请核对访谈进度", "suggestion": "以该记录为准时可写回计划状态", "citations": citations}
        partial = [{**citation(unclear)[0], "quote": "谈三位老师"}]
        return {"content": json.dumps({"issues": [issue(confirmed, citation(confirmed)), issue(unclear, []),
            issue(unclear, citation(cost)), issue(unclear, partial), issue(unclear, citation(unclear))]})}
    with ReviewWorker(store, model_call=infer) as worker:
        report = worker.run_once()["report"]
    assert report["metrics"]["wording_opinions_filtered"] == 4
    hypothesis, = report["unverified_hypotheses"]
    assert hypothesis["wording_quote_bound"] and hypothesis["draft_quote"] == unclear
    assert hypothesis["citations"][0]["quote"] == src[0]
    assert not any(i["origin"] == "model" for i in report["issues"])


def test_ambiguous_page_and_partial_hit_do_not_bind_a_model_quote(workspace):
    store, _, p = workspace
    lines = "[第 1 页] 拟访谈三位老师。天气晴朗。"
    doc = source(store, p, lines)
    draft = "三位教师已经接受了访谈[来源：记录.txt，第 1 页]。"
    row, = audit_claims(p, {"s": draft}, [doc])["claims"]
    assert row["status"] == "needs_review" and not row.get("cited_passage")
    hit = {"document_id": doc["id"], "source_name": "记录.txt", "source_ref": "第 1 页", "text": "假设拟访谈三位老师。"}
    wrong_location = {**hit, "source_ref": "第 2 页", "text": "拟访谈三位老师。"}
    for unseen in (hit, wrong_location):
        for draft in ("计划访谈3名教师。", "拟访谈三位老师。"):
            row, = audit_claims(p, {"s": draft}, [doc], retrieved=[unseen])["claims"]
            assert row["status"] == "needs_review" and not row.get("evidence")


def test_multiline_chunk_uses_only_verified_locations(workspace):
    store, _, p = workspace
    text = "[行 1] 拟访谈三位老师。\n[行 2] 团队获得校园设计赛二等奖。"
    doc = source(store, p, text)
    hit = {"document_id": doc["id"], "source_name": "记录.txt", "source_ref": "行 1",
           "text": text, "chunk_id": "same-chunk"}
    def compare(candidate, citation=""):
        body = "本人荣获校园设计赛二等奖" + citation + "。"
        return audit_claims(p, {"s": body}, [doc], retrieved=[candidate])["claims"][0]
    row = compare(hit)
    assert row["differences"] == ["获奖主体"]
    assert row["cited_passage"]["source_ref"] == "行 2"
    assert row["cited_passage"]["retrieved_chunk_id"] == "same-chunk"
    assert "differences" not in compare(hit, "[来源：记录.txt，行 1]")
    for invalid in ({**hit, "text": text.replace("三位", "五位")}, {**hit, "source_ref": "行 2"},
                    {**hit, "text": text.splitlines()[0]}):
        assert "cited_passage" not in compare(invalid)
