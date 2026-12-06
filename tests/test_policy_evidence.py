"""Policy routing, evidence boundaries and multi-turn regressions."""
import pytest

import server.app  # Register the same proposal package as the chat entry point.
from proposal.knowledge import PublicKnowledgeRetriever, is_policy_question


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for key in ("RAG_LOCAL_VECTOR_INDEX", "RAG_LOCAL_RERANK_MODEL", "RAG_PUBLIC_DB_ENABLED", "RAG_LOCAL_QUERY_MODEL"):
        monkeypatch.delenv(key, raising=False)


def search(query, skill="innovation-research", school="东南大学"):
    assert is_policy_question(query)
    return PublicKnowledgeRetriever(None).search(
        skill, query, school, 2026, filters={"education_level": "本科"})["results"]


@pytest.mark.parametrize("query", [
    "网申系统哪天关？", "哪天之后系统就不让填了？", "申报的 ddl 是几号？", "网报什么时候停止受理？",
    "系统最晚哪天关闭？", "大创申报 Deadline 是啥时候？",
])
def test_online_deadline(query):
    hits = search(query)
    assert "2026-04-20" in hits[0]["content"]
    assert hits[0]["policy_facts"]["deadlines"][0]["date"] == "2026-04-20"


@pytest.mark.parametrize("query", [
    "答辩最晚几号？", "决赛最晚什么时候提交？", "经费报销截止时间是什么时候？",
    "中期检查材料提交截止日期？", "纸质版最晚交到学院是哪天？", "指导老师能带几个项目？",
    "结题的ddl？", "申请延期最迟哪天交？", "答辩时间是哪天？",
])
def test_cannot_substitute_application_deadline_or_headcount(query):
    assert not search(query)


@pytest.mark.parametrize("query", ["我们这拨人连我一共六个，能报不？", "我们六人组队能报吗？"])
def test_colloquial_headcount(query):
    assert search(query)[0]["policy_facts"]["max_team_members"] == 5


def test_college_and_personal_dates_are_distinct():
    assert not search("学生个人最晚哪天把申请交给学院？", "grant-application", "无锡学院")
    assert not search("申请材料交给学院几号截止？", "grant-application", "无锡学院")
    result = search("学院材料上报最迟哪天？", "grant-application", "无锡学院")
    assert "10月28日" in result[0]["content"]
    assert result[0]["policy_facts"]["deadlines"][0]["role"] == "college"


def test_mixed_requirements_and_roles():
    paired = search("三下乡申报和结题的截止日期各是哪天？", "social-survey", "无锡学院")
    assert {row["policy_facts"]["deadlines"][0]["stage"] for row in paired} == {"申报", "结题"}
    results = search("大创申报几号截止，最多几人？")
    assert "04-20" in results[0]["content"] and "不得超过5人" in results[1]["content"]
    facts = search("三下乡团队最多几人？", "social-survey", "无锡学院")[0]["policy_facts"]
    assert facts["max_team_members"] == 10 and facts["max_advisors"] == 3


def test_reject_deadline_from_other_sentence_after_vector_recall(monkeypatch):
    class Store:
        def search_public_knowledge(self, *args):
            return [
                {"id": "bad", "kind": "official", "vector_score": 1,
                 "content": "学校组织答辩。学生申报截止2026年3月1日。"},
                {"id": "good", "kind": "official", "lexical_score": 1,
                 "content": "答辩材料提交截止2026年5月1日。"},
            ]

    monkeypatch.setenv("RAG_PUBLIC_DB_ENABLED", "true")
    result = PublicKnowledgeRetriever(Store()).search("innovation-research", "答辩材料最晚几号交？", "东南大学", 2026)
    assert [row["id"] for row in result["results"]] == ["good"]


def test_chat_conserves_scope_and_deadline_followup(tmp_path, monkeypatch):
    from proposal.agent import OllamaAgent
    from proposal.storage import Store
    from proposal.tools import ProposalTools

    store = Store(tmp_path)
    agent = OllamaAgent(store, ProposalTools(store))
    monkeypatch.setattr(agent, "_post", lambda *_: pytest.fail("unexpected generation"))
    project = store.create_project(title="测试", school="东南大学")
    pid = project["id"]
    store.update_project(pid, state={"skill_id": "innovation-research", "confirmed_facts": {"application_year": "2026"}})
    assert "2026-04-20" in agent.chat(pid, "网申系统哪天关？")["message"]
    assert "2026-04-20" in agent.chat(pid, "那导师呢？")["message"]
    answer = agent.chat(pid, "那报销呢？")["message"]
    assert "2026-04-20" not in answer and "报销" in answer
    answer = agent.chat(pid, "我们这拨人连我一共六个，能报不？")["message"]
    assert "不得超过5人" in answer and "6 人计算，超过" in answer


def test_corrective_search_remains_scoped_and_uses_no_second_embedding(monkeypatch):
    calls = []

    class Store:
        def search_public_knowledge(self, skill, school, year, terms, embedding, revision, variant, filters,
                                    official_only, include_examples):
            calls.append(terms)
            assert (school, year, skill) == ("东南大学", 2026, "innovation-research")
            assert filters == {"education_level": "本科"} and official_only and not include_examples
            if len(calls) == 1:
                return [{"kind": "official", "id": "a", "content": "申报截止2026年5月1日。", "lexical_score": 1}]
            assert embedding is None and "答辩" in terms
            return [{"kind": "official", "id": "b", "content": "答辩截止2026年8月1日。", "lexical_score": 1}]

    monkeypatch.setenv("RAG_PUBLIC_DB_ENABLED", "true")
    result = PublicKnowledgeRetriever(Store()).search(
        "innovation-research", "请问答辩最晚哪天结束？", "东南大学", 2026, filters={"education_level": "本科"})
    assert result["retried"] and result["results"][0]["id"] == "b"
    assert len(calls) == 2 and calls[0] != calls[1]


def test_optional_local_classifier_preserves_scope_and_rejects_unrelated_labels(monkeypatch):
    from proposal import local_policy_query
    from proposal.knowledge import resolve_policy_query

    class Response:
        status = 200

        def read(self, limit):
            import json
            result = json.dumps({"intent": "团队人数"})
            return json.dumps({"message": {"content": result}}).encode()

    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("RAG_LOCAL_QUERY_MODEL", "example")
    monkeypatch.setattr(local_policy_query.http.client.HTTPConnection, "request", lambda *_: None)
    monkeypatch.setattr(local_policy_query.http.client.HTTPConnection, "getresponse", lambda *_: Response())
    assert resolve_policy_query("什么时候关通道呀？", None) == "什么时候关通道呀？"
    assert resolve_policy_query("再拉同学会超编吗？", None).endswith("团队人数上限是多少？")
    searcher = PublicKnowledgeRetriever(None)
    result = searcher.search("innovation-research", "2027年再拉同学会超编吗？", "东南大学", 2026)
    assert result["retrieval_mode"] == "scope_conflict"
    monkeypatch.setenv("VERCEL", "1")
    assert resolve_policy_query("再拉同学会超编吗？", None) == "再拉同学会超编吗？"


def test_scope_filtered_vector_results_must_match_the_event(monkeypatch):
    from proposal import local_public_vectors

    monkeypatch.setenv("RAG_LOCAL_VECTOR_INDEX", "test")
    monkeypatch.setattr(local_public_vectors, "local_vector_candidates", lambda sources, query: [
        {"id": "wrong", "kind": "official", "content": "申报截止2026年7月6日。", "vector_score": 0.99},
        {"id": "right", "kind": "official", "content": "报销截止2026年7月8日。", "vector_score": 0.45},
    ])
    result = search("报销材料最晚哪天提交？")
    assert [item["id"] for item in result] == ["right"]
    assert result[0]["structured_score"] > 0 and result[0]["bm25_score"] > 0


def test_followup_does_not_carry_deadlines_into_other_conversations():
    from proposal.policy_evidence import deadline_followup

    history = [{"role": "user", "content": "报名最迟几号？"},
               {"role": "assistant", "content": "请先确认项目学校。"}]
    assert deadline_followup("那导师呢？", history) == "那导师呢？"
