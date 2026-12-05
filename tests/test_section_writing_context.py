"""Student-provided facts and plans must reach the actual chapter writer."""
import json

import pytest

from server.proposal.agent import OllamaAgent
from server.proposal.storage import Store
from server.proposal.tools import ProposalTools
from server.proposal.workflow import AgenticWorkflowEngine, REVIEW_WEIGHTS


@pytest.mark.parametrize("skill_id", ["innovation-research", "challenge-cup", "internet-plus", "social-survey"])
def test_legacy_section_generation_includes_student_facts_plans_and_track_guidance(tmp_path, monkeypatch, skill_id):
    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "false")
    store = Store(tmp_path)
    project = store.create_project("社区共享工具", "校级", "社会学", "测试大学")
    store.update_project(project["id"],
        state={"skill_id": skill_id, "outline_confirmed": True,
               "project_name": "社区共享工具", "method": "拟开展半结构访谈",
               "goal": "了解社区居民借用需求", "team": "两名学生组成团队",
               "confirmed_facts": {"foundation": "已经整理需求访谈提纲"}},
        outline=[{"id": "method", "title": "研究方法"}])
    tools = ProposalTools(store)
    monkeypatch.setattr(tools, "search_project_materials", lambda *_a, **_k: {"results": []})
    public_sources = [
        {"kind": "skill_guidance", "source_ref": "基本信息（表格）", "content": "项目来源样例表格"},
        {"kind": "skill_guidance", "source_ref": "研究方案及可行性分析", "content": "说明材料核对方法"},
        {"kind": "official", "source_ref": "校内通知", "content": "应保留访谈提纲"},
    ]
    monkeypatch.setattr(tools, "search_public_knowledge", lambda *_a, **_k: {"results": public_sources})
    agent = OllamaAgent(store, tools)
    messages = []
    review = {"overall_score": 85.0, "passed": True,
              "dimensions": [{"name": n, "score": 85.0, "weight": w, "comment": "检查"}
                             for n, w in REVIEW_WEIGHTS.items()],
              "strengths": [], "weaknesses": [], "actionable_revisions": [],
              "user_action_required": [], "blocking_issues": []}

    def post(_path, payload, **_kwargs):
        messages.append(payload["messages"])
        return {"message": {"content": "围绕居民借用需求，拟开展半结构访谈。" if len(messages) == 1 else json.dumps(review)}}

    monkeypatch.setattr(agent, "_post", post)
    result = agent.generate_section(project["id"], "method", persist=False)
    draft_prompt = messages[0][-1]["content"]
    assert "两名学生组成团队" in draft_prompt
    assert "已经整理需求访谈提纲" in draft_prompt
    assert "拟开展半结构访谈" in draft_prompt
    assert "了解社区居民借用需求" in draft_prompt
    plan_heading = "研究计划与待验证假设" if skill_id == "innovation-research" else "拟开展的事项"
    assert draft_prompt.index("两名学生组成团队") < draft_prompt.index(plan_heading)
    assert draft_prompt.index("拟开展半结构访谈") > draft_prompt.index(plan_heading)
    assert "正文质量要求" in draft_prompt
    if skill_id == "innovation-research":
        for prompt in (draft_prompt, messages[1][-1]["content"]):
            assert "具体做法" in prompt
            assert "基本信息（表格）" not in prompt
            assert "项目来源样例表格" not in prompt
            assert "说明材料核对方法" in prompt
            assert "应保留访谈提纲" in prompt
    assert result["content"] == "围绕居民借用需求，拟开展半结构访谈。"


def test_engine_without_blackboard_preserves_project_context():
    prompts = []
    review = {"overall_score": 85.0, "passed": True,
              "dimensions": [{"name": n, "score": 85.0, "weight": w, "comment": "检查"}
                             for n, w in REVIEW_WEIGHTS.items()],
              "strengths": [], "weaknesses": [], "actionable_revisions": [],
              "user_action_required": [], "blocking_issues": []}
    def caller(messages, _options):
        prompts.append(messages[-1]["content"])
        return "拟开展访谈。" if len(prompts) == 1 else json.dumps(review)

    AgenticWorkflowEngine(caller, max_retries=0).run_workflow(
        project_context={"project_name": "项目", "method": "拟开展访谈", "team": "两位同学"},
        section_id="method", section_title="研究方法", skill_guidance="", evidence_results=[])
    assert "拟开展访谈" in prompts[0]
    assert "两位同学" in prompts[0]


def test_unconfirmed_project_dates_are_removed_before_checkpoint_critic_and_storage(tmp_path, monkeypatch):
    store = Store(tmp_path)
    project = store.create_project("纸桥挠度", "校级", "工程", "测试大学")
    pid = project["id"]
    store.update_project(pid, state={"skill_id": "innovation-research", "outline_confirmed": True,
                                     "duration": "十二周", "method": "测量折纸桥前后挠度", "problem": "如何测量",
                                     "confirmed_facts": {"start": "2026-02-01"}},
                         outline=[{"id": "method", "title": "研究方法与技术路线"},
                                  {"id": "intro", "title": "简介"}],
                         sections={"intro": "旧草稿里有2023年10月1日。", "method": "人工保留的研究方案"})
    tools = ProposalTools(store)
    monkeypatch.setattr(tools, "search_project_materials", lambda *_a, **_k: {"results": []})
    monkeypatch.setattr(tools, "search_public_knowledge", lambda *_a, **_k: {"results": []})
    agent = OllamaAgent(store, tools)
    observed = []
    critic_inputs = []
    source = "于2026年2月1日启动，为期十二周。具体时间为2023年10月1日至2023年11月30日。"

    def post(_path, payload, **_kwargs):
        if not payload.get("format"):
            return {"message": {"content": json.dumps({"content": source})}}
        critic_inputs.append(payload["messages"][-1]["content"].split("【待评审草稿正文】：")[-1])
        return {"message": {"content": "{}"}}

    monkeypatch.setattr(agent, "_post", post)
    result = agent.generate_section(pid, "method", on_draft=observed.append)
    expected = "于2026年2月1日启动，为期十二周。具体时间为【待补充：项目日期】至【待补充：项目日期】。"
    assert observed == [expected]
    assert critic_inputs and expected in critic_inputs[0]
    assert result["content"] == expected
    assert result["review_incomplete"] and "项目日期" in result["grounding_issues"]
    assert store.get_project(pid)["sections"]["method"] == "人工保留的研究方案"


def test_project_date_precision_and_calendar_notation():
    from server.proposal.chapter_dates import ground_chapter_dates, supported_dates

    allowed = supported_dates(["2026/03/02 记录", "2026年9月启动"])
    text = "二〇二六年三月二日、3月2日、2026年9月、第十二周。"
    assert ground_chapter_dates(text, allowed) == text
    assert ground_chapter_dates("2027年3月2日、2026年9月5日、2026-02-30", allowed) == "、".join(
        ["【待补充：项目日期】"] * 3)


def test_abbreviated_date_range_inherits_the_correct_year_and_month():
    from server.proposal.chapter_dates import ground_chapter_dates, supported_dates

    span = "2027年3月2日至5日"
    allowed = supported_dates([span, "2026-04-02"])
    assert ground_chapter_dates("2027年开始，2028年结题", allowed) == "2027年开始，【待补充：项目日期】结题"
    assert ground_chapter_dates(span + "，持续15日。", allowed) == span + "，持续15日。"
    assert ground_chapter_dates("2027年3月2日至4月2日", allowed) == "2027年3月2日至【待补充：项目日期】"
    assert ground_chapter_dates("2023年10月1日至15日", allowed) == "【待补充：项目日期】"
    assert ground_chapter_dates("2026-04，2026-09", allowed) == "2026-04，【待补充：项目日期】"


def test_date_evidence_uses_confirmed_project_passages_and_applicable_rules():
    from server.proposal.chapter_dates import chapter_date_sources, ground_chapter_dates, supported_dates

    project = {"state": {"_material_requirements": [
        {"key": "答辩", "value": "2027年5月9日", "source_kind": "official", "scope": "本校本年度", "source": "校内当年通知",
         "confirmed": True, "applicable": True},
        {"key": "旧规则", "value": "2025年5月9日", "source_kind": "example", "scope": "", "source": "历史样例",
         "confirmed": True, "applicable": True},
    ]}}
    docs = [{"id": "ours", "extracted_text": "观察从2027年2月3日开始。"}]
    hits = [
        {"document_id": "ours", "text": docs[0]["extracted_text"]},
        {"document_id": "ours", "text": "2027年9月9日"},
        {"document_id": "foreign", "text": "2027年8月8日"},
    ]
    allowed = supported_dates(chapter_date_sources(project, {}, {"duration": "十二周"}, docs, hits))
    assert ground_chapter_dates("2027-02-03，2027-05-09.", allowed) == "2027-02-03，2027-05-09."
    for unknown in ("2027-09-09", "2027-08-08", "2025-05-09"):
        assert ground_chapter_dates(unknown, allowed) == "【待补充：项目日期】"
