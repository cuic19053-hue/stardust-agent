"""Grounded answers through the same authenticated chat, replay and billing entry point."""
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
import app
from proposal.agent import OllamaAgent
from proposal.material_questions import NO_EVIDENCE, PREFIX, selected_quotes
from proposal.retrieval import ProjectRetriever
from proposal.skills import registry
from proposal.storage import Store


@pytest.fixture
def workbench(monkeypatch, tmp_path):
    store = Store(tmp_path)
    retriever = ProjectRetriever(store)
    monkeypatch.setattr(retriever, "_embed_verified", lambda *_: ([], ""))
    monkeypatch.setattr(app, "CLOUD_MODE", False)
    monkeypatch.setattr(app, "store", store)
    monkeypatch.setattr(app, "retriever", retriever)
    calls = []

    def post(self, path, payload):
        assert path == "/api/chat" and "tools" not in payload and self.single_attempt
        body = json.loads(payload["messages"][-1]["content"])
        calls.append(body)
        return {"message": {"content": json.dumps({"coverage": "partial", "quotes": [
            {"source": 1, "text": body["sources"][0]["text"]}]}, ensure_ascii=False)}}

    monkeypatch.setattr(OllamaAgent, "_post", post)
    with TestClient(app.app) as client:
        yield client, store, calls


def add_source(store, pid, text, *, name="已确认记录.txt", confirmed=True):
    doc = store.add_document(pid, name, "isolated", "source", "text/plain")
    store.apply_document_review(doc["id"], 0, text, "ready", confirmed,
                                [{"content": text, "source_ref": "段落 1"}] if confirmed else [])
    return doc["id"]


@pytest.mark.parametrize("track", [t["id"] for t in registry.list()])
def test_registered_track_answers_current_project_and_replays(workbench, track):
    client, store, calls = workbench
    pid = store.create_project()["id"]
    store.update_project(pid, state={"skill_id": track}, sections={"untouched": "手写内容"})
    other = store.create_project()["id"]
    quote = "项目记录写明研究周期为十二周。"
    did = add_source(store, pid, quote)
    add_source(store, other, "研究周期为三个月，从 2025 年 10 月 31 日开始。")
    add_source(store, pid, "研究周期为九个月。", confirmed=False)
    data = {"message": PREFIX + "研究周期从哪天开始？", "idempotency_key": "one-question"}
    url = f"/api/projects/{pid}/chat"
    rsp = client.post(url, json=data)
    assert rsp.status_code == 200, rsp.text
    result = rsp.json()
    assert result["sources"] == [{"document_id": did, "source_name": "已确认记录.txt",
                                   "source_ref": "段落 1", "text": quote}]
    assert "部分依据" in result["message"] and "已确认记录.txt · 段落 1" in result["message"]
    assert result["tool_calls"] == ["search_project_materials"]
    assert calls[0]["sources"] == [{"source": 1, "text": quote}]
    replay = client.post(url, json=data).json()
    assert replay["replayed"] and replay["turn_id"] == result["turn_id"] and len(calls) == 1
    assert store.get_project(pid)["sections"] == {"untouched": "手写内容"}


def test_no_sources_in_stream_never_spends_or_calls_model(workbench):
    client, store, calls = workbench
    pid = store.create_project()["id"]
    payload = {"message": PREFIX + "研究日期是什么？", "stream": True, "idempotency_key": "empty",
               "llm_config": {"provider": "preset"}}
    resp = client.post(f"/api/projects/{pid}/chat", json=payload)
    assert resp.status_code == 200 and "event: done" in resp.text and NO_EVIDENCE in resp.text
    assert not calls


def test_evidence_only_stream_auto_saves_and_respects_optout(workbench):
    client, store, calls = workbench
    pid = store.create_project()["id"]
    add_source(store, pid, "研究周期为十二周。")
    url = f"/api/projects/{pid}/chat"
    data = {"message": PREFIX + "研究周期？", "stream": True, "idempotency_key": "stream"}
    reply = client.post(url, json=data)
    assert "event: done" in reply.text and "已确认记录.txt · 段落 1" in reply.text
    assert len(calls) == 1 and len(store.messages(pid)) == 2
    store.add_message(pid, "user", "请不要再使用我的材料。")
    reply = client.post(url, json={**data, "idempotency_key": "optout"})
    assert "资料使用设置" in reply.text and len(calls) == 1


def test_reject_foreign_project_and_unverifiable_model_quote(workbench):
    client, store, calls = workbench
    response = client.post("/api/projects/missing/chat", json={
        "message": PREFIX + "预算是多少", "idempotency_key": "no-project"})
    assert response.status_code == 404 and not calls
    for choice in [{"source": True, "text": "原文"}, {"source": 2, "text": "原文"}, {"source": 1, "text": "虚构日期"}]:
        text, refs = selected_quotes(json.dumps({"coverage": "full", "quotes": [choice]}),
                                    [{"text": "原文", "source_ref": "表格 2", "source_name": "样例"}])
        assert not refs and "未通过原文核对" in text and "虚构日期" not in text


def test_personal_documents_and_consent_bound_before_inference(workbench):
    client, store, calls = workbench
    pid = store.create_project()["id"]
    store.update_project(pid, state={"skill_id": "grant-application",
                                     "confirmed_facts": {"applicant_name": "陈小禾"}})
    add_source(store, pid, "申请人姓名：张小林。家庭情况说明有助学补贴。")
    url = f"/api/projects/{pid}/chat"
    payload = {"message": PREFIX + "家庭情况记录了什么？", "idempotency_key": "other-student"}
    assert client.post(url, json=payload).json()["message"] == NO_EVIDENCE
    add_source(store, pid, "申请人姓名：陈小禾。家庭收入记录已经提交。")
    store.add_message(pid, "user", "不要写我的家庭收入。")
    blocked = client.post(url, json={**payload, "idempotency_key": "privacy"})
    assert "资料使用设置" in blocked.json()["message"] and not calls


def test_multilocation_hit_quotes_the_correct_table_row(workbench, monkeypatch):
    from proposal.material_questions import evidence
    _, store, _ = workbench
    pid = store.create_project()["id"]
    raw = "[段落 1] 申请基本信息。\n[表格 2 第 3 行] 核定金额为六百元。"
    did = add_source(store, pid, raw)
    monkeypatch.setattr(app.retriever, "search", lambda *_: {"results": [
        {"text": raw, "document_id": did, "source_ref": "段落 1"},
        {"text": "已删除的错误金额。", "document_id": did, "source_ref": "段落 4"}]})
    sources, _ = evidence(store, app.retriever, store.get_project(pid), "核定金额是多少？")
    assert [(s["source_ref"], s["text"]) for s in sources] == [
        ("段落 1", "申请基本信息。"), ("表格 2 第 3 行", "核定金额为六百元。")]


def test_income_optout_applies_to_questions_across_tracks(workbench):
    client, store, calls = workbench
    pid = store.create_project()["id"]
    store.update_project(pid, state={"skill_id": "national-scholarship"})
    add_source(store, pid, "志愿服务时长为十小时。家庭年收入为四万三千元。")
    store.add_message(pid, "user", "不要写我的家庭收入。")
    payload = {"message": PREFIX + "志愿时长是多少？", "idempotency_key": "income-optout"}
    assert "资料使用设置" in client.post(f"/api/projects/{pid}/chat", json=payload).json()["message"]
    assert not calls


def test_other_candidate_named_within_paragraph_is_filtered(workbench):
    client, store, calls = workbench
    pid = store.create_project()["id"]
    store.update_project(pid, state={"skill_id": "national-scholarship",
                                     "confirmed_facts": {"applicant_name": "林青"}})
    add_source(store, pid, "评审候选人登记表。申请人姓名：白梅，获奖记录：玉兔杯银奖。")
    add_source(store, pid, "姓名：林青。获奖记录：本次没有获得金奖。")
    payload = {"message": PREFIX + "玉兔杯获奖记录是什么？", "idempotency_key": "other-candidate"}
    assert client.post(f"/api/projects/{pid}/chat", json=payload).json()["message"] == NO_EVIDENCE
    assert not calls


def test_truncated_model_quote_preserves_negation():
    passage = "获奖记录：本次没有获得金奖。下届继续参加。"
    text, refs = selected_quotes(json.dumps({"coverage": "full", "quotes": [{"source": 1, "text": "获得金奖"}]}),
                                 [{"text": passage, "source_ref": "段落 1", "source_name": "记录"}])
    assert refs[0]["text"] == "获奖记录：本次没有获得金奖。" and refs[0]["text"] in text


def test_retrieval_window_cannot_change_the_sign_of_a_statement():
    from proposal.material_questions import _verified_passage
    doc = {"extracted_text": "获奖记录：本次没有获得金奖。另有校级铜奖。"}
    assert not _verified_passage({"text": "获得金奖。", "source_ref": "片段 2"}, doc)
    assert _verified_passage({"text": "获得金奖。另有校级铜奖。", "source_ref": "片段 2"}, doc) == "另有校级铜奖。"


def test_named_competition_must_match_the_quote_or_its_file():
    sources = [{"text": "玉兔杯正在报名。青叶杯获奖记录为银奖。", "source_ref": "段落 1", "source_name": "比赛记录"}]
    answer = json.dumps({"coverage": "full", "quotes": [{"source": 1, "text": "青叶杯获奖记录为银奖。"}]})
    assert selected_quotes(answer, sources, "玉兔杯获奖记录是什么？") == (NO_EVIDENCE, [])
    text, refs = selected_quotes(answer, sources, "青叶杯获奖记录是什么？")
    assert refs and "青叶杯获奖记录为银奖。" in text


def test_saved_deepseek_uses_only_matching_evidence_and_the_existing_turn_journal(workbench, monkeypatch):
    from proposal.material_questions import DEEPSEEK_PREFIX

    client, store, regular_model_calls = workbench
    pid = store.create_project()["id"]
    other = store.create_project()["id"]
    question = "纸箱放在哪里？"
    passage = "纸箱放在书架旁。"
    add_source(store, other, "纸箱放在车库。")
    add_source(store, pid, "纸箱另有放置地点。", confirmed=False)
    did = add_source(store, pid, passage + "学生电话为测试号码。", name="私有文件名.txt")
    store.add_message(pid, "user", "私有聊天历史。")
    url = f"/internal/direct/ai/projects/{pid}/chat"
    secret = "local-test-service-credential-long-enough"
    monkeypatch.setenv("STARDUST_ENGINE_ONLY", "true")
    monkeypatch.setenv("STARDUST_BUSINESS_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("STARDUST_BUSINESS_SECRET", secret)
    monkeypatch.setenv("SUPABASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "fixture")
    monkeypatch.setattr(store, "_identity", lambda: {"access_token": "owner-jwt"}, raising=False)
    calls = []

    def spring(path, payload, *, token, timeout):
        assert (path, token) == ("/v1/engine/material-answer", "owner-jwt")
        calls.append(payload)
        if "再确认" in payload["question"]:
            raise app.cloud_business.CloudBusinessError(503)
        return {"model": "deepseek-chat", "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
                "selection": {"coverage": "full", "quotes": [{"source": 1, "text": passage}]}}

    monkeypatch.setattr(app.cloud_business, "call", spring)
    headers = {"X-Stardust-Engine": secret}
    payload = {"message": DEEPSEEK_PREFIX + question, "idempotency_key": "saved-key-turn",
               "llm_config": {"provider": "openai_compatible", "api_key": "browser-secret"}}
    first = client.post(url, json=payload, headers=headers)
    assert first.status_code == 200, first.text
    result = first.json()
    assert not result["free_chat"] and result["model"] == "deepseek-chat"
    assert result["sources"] == [{"document_id": did, "source_name": "私有文件名.txt", "source_ref": "段落 1", "text": passage}]
    assert calls == [{"project_id": pid, "question": question, "provider": "deepseek", "sources": [passage]}]
    replay = client.post(url, json={**payload, "stream": True, "llm_config": {"provider": "preset"}}, headers=headers)
    assert replay.status_code == 200 and result["turn_id"] in replay.text and '"replayed": true' in replay.text
    assert len(calls) == 1
    empty = client.post(url, json={**payload, "message": DEEPSEEK_PREFIX + "器材何时购置？",
                                   "idempotency_key": "no-matching-sentences"}, headers=headers)
    assert empty.status_code == 200 and empty.json()["message"] == NO_EVIDENCE and len(calls) == 1
    with store.connect() as db:
        for table in ("workbench_credit_wallets", "workbench_credit_transactions", "workbench_usage_events"):
            assert db.execute(f"select count(*) from {table}").fetchone()[0] == 0
        rows = db.execute("select prompt_tokens, completion_tokens, total_tokens, key_fingerprint from token_usages where project_id=?", (pid,))
        assert [tuple(row) for row in rows] == [(9, 4, 13, "user-provided")]
        assert [r[0] for r in db.execute("select kind from agent_operations where turn_id=? order by idx",
                                         (result["turn_id"],))] == ["tool", "model"]

    failed = {**payload, "message": DEEPSEEK_PREFIX + "再确认，" + question, "idempotency_key": "uncertain"}
    assert client.post(url, json=failed, headers=headers).status_code == 503
    assert client.post(url, json=failed, headers=headers).status_code == 409
    assert len(calls) == 2 and not regular_model_calls
