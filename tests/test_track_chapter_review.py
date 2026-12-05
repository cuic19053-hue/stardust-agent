"""Inspect both model requests at the normal chapter entry point, without provider calls."""
import json
from pathlib import Path

import pytest

from server.proposal.agent import OllamaAgent
from server.proposal.review_standby import is_section_review
from server.proposal.skills import registry
from server.proposal.storage import Store
from server.proposal.tools import ProposalTools
from server.proposal.workflow import CRITIC_SYSTEM_PROMPT, REVIEW_WEIGHTS, CriticResponse


RUBRICS = json.loads((Path(__file__).resolve().parents[1] / "utils/review_criteria.json").read_text())


@pytest.mark.parametrize("track", [
    *registry.list(), {"id": "outstanding-student", "name": "优秀团员", "variant": "outstanding_youth_league"},
], ids=lambda track: track.get("variant", track["id"]))
def test_chapter_writer_and_critic_use_applicable_guidance(track, tmp_path, monkeypatch):
    skill_id = track["id"]
    innovation = skill_id == "innovation-research"
    store = Store(tmp_path)
    pid = store.create_project("测试材料")["id"]
    state = {"skill_id": skill_id, "outline_confirmed": True, "planned_items": {"next": "拟整理已有记录"},
             "confirmed_facts": {"major": "数学"}}
    if "variant" in track:
        state["skill_variant"] = track["variant"]
    if innovation:
        state.update(problem="观察记录有缺失", method="核对每日记录")
    store.update_project(pid, state=state, outline=[{"id": "s", "title": "情况说明"}])
    tools = ProposalTools(store)
    monkeypatch.setattr(tools, "search_project_materials", lambda *_a, **_kw: {"results": []})
    monkeypatch.setattr(tools, "search_public_knowledge", lambda *_a, **_kw: {"results": []})
    agent = OllamaAgent(store, tools)
    calls = []

    def respond(_url, body, **_kwargs):
        calls.append(body)
        if "format" not in body:
            return {"message": {"content": "拟整理已有记录。"}}
        # Verify that scores are recomputed from the unchanged dimension protocol.
        review = {"overall_score": 5, "passed": False, "strengths": [], "weaknesses": [],
                  "actionable_revisions": [], "user_action_required": [], "blocking_issues": [],
                  "dimensions": [{"name": key, "score": 90, "weight": weight, "comment": "依据充分"}
                                 for key, weight in REVIEW_WEIGHTS.items()]}
        return {"message": {"content": json.dumps(review, ensure_ascii=False)}}

    monkeypatch.setattr(agent, "_post", respond)
    result = agent.generate_section(pid, "s", persist=False)
    draft, critic = calls
    assert result["review_card"]["passed"] and result["review_card"]["score"] == 90
    assert critic["format"] == CriticResponse.model_json_schema()
    if innovation:
        assert critic["messages"][0]["content"] == CRITIC_SYSTEM_PROMPT
        assert "顶级科研与创业大赛" in draft["messages"][0]["content"]
        return
    topics = "、".join(d["name"] for d in RUBRICS[skill_id.replace("-", "_")]["dimensions"])
    for call in calls:
        prompt = "\n".join(msg["content"] for msg in call["messages"])
        assert f"当前材料为《{track['name']}》" in prompt and topics in prompt
        assert "拟开展的事项" in prompt and "拟整理已有记录" in prompt
        for unrelated in ("科学问题、技术机理", "顶级科研与创业大赛", "实验数据集的采集规模", "研究计划与待验证假设"):
            assert unrelated not in prompt
    if skill_id == "national-scholarship":
        assert "申请人的实际情况" in critic["messages"][1]["content"]
        assert "学业表现" in critic["messages"][1]["content"]
    if skill_id == "western-plan":
        assert "志愿动机" in draft["messages"][1]["content"]
        assert "讲清对象、问题、做法及其联系" not in draft["messages"][1]["content"]
    if skill_id == "class-collective":
        assert "以班集体为主体" in draft["messages"][1]["content"]
    if skill_id == "tech-service":
        assert "实践对象、行动安排" in draft["messages"][1]["content"]

    # The relay may identify this exact critic for standby, never a changed prompt or a draft request.
    body = {"response_format": {"type": "json_schema", "json_schema": {
                "strict": True, "name": "structured_response", "schema": critic["format"]}},
            "messages": critic["messages"]}
    assert is_section_review({"kind": "section"}, body)
    assert not is_section_review({"kind": "outline"}, body)
    assert not is_section_review({"kind": "section"}, {**body, "messages": draft["messages"]})
    altered = [{**critic["messages"][0], "content": critic["messages"][0]["content"] + "x"}, critic["messages"][1]]
    assert not is_section_review({"kind": "section"}, {**body, "messages": altered})


@pytest.mark.parametrize("skill,uses_research_plan", [("innovation-research", True), ("grant-application", False)])
def test_diagram_suggestion_uses_the_material_type(skill, uses_research_plan, tmp_path, monkeypatch):
    store = Store(tmp_path)
    pid = store.create_project("合成材料")["id"]
    store.update_project(pid, state={"skill_id": skill}, outline=[{"id": "steps", "title": "步骤"}],
                         sections={"steps": "已经整理了记录。"})
    agent = OllamaAgent(store, ProposalTools(store))
    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "false")
    captured = []

    def respond(_path, body):
        captured.append(body["messages"][1]["content"])
        return {"message": {"content": '{"title":"步骤","nodes":["整理记录","核对内容"]}'}}

    monkeypatch.setattr(agent, "_post", respond)
    assert agent.propose_diagram(pid, "步骤")["nodes"] == ["整理记录", "核对内容"]
    assert ("只描述研究计划/已确认内容" in captured[0]) == uses_research_plan
    if not uses_research_plan:
        assert registry.get(skill)["display_name"] in captured[0]
        assert "实验数据" not in captured[0]


@pytest.mark.parametrize("skill", ["invented", "", None])
def test_unselected_or_unknown_material_cannot_receive_the_research_guide(skill, tmp_path, monkeypatch):
    store = Store(tmp_path)
    pid = store.create_project()["id"]
    store.update_project(pid, state={"skill_id": skill, "outline_confirmed": True},
                         outline=[{"id": "s", "title": "情况说明"}])
    agent = OllamaAgent(store, ProposalTools(store))
    monkeypatch.setattr(agent, "_post", lambda *_a, **_kw: pytest.fail("unexpected inference"))
    assert agent.propose_outline(pid) == []
    with pytest.raises(ValueError, match="注册的申报赛道"):
        agent.generate_section(pid, "s", persist=False)


@pytest.mark.parametrize("skill,uses_research_fields", [("innovation-research", True), ("major-transfer", False)])
def test_candidate_fact_prompt_uses_research_mapping_only_for_innovation(skill, uses_research_fields, tmp_path, monkeypatch):
    store = Store(tmp_path)
    pid = store.create_project("合成材料")["id"]
    store.update_project(pid, state={"skill_id": skill})
    agent = OllamaAgent(store, ProposalTools(store))

    def respond(_path, body):
        prompt = body["messages"][1]["content"]
        assert ("采集过属于 foundation" in prompt) == uses_research_fields
        assert "每个候选必须包含逐字复制的 source_quote" in prompt
        fact = {"key": "goal", "value": "拟学习统计", "source_quote": "我计划学习统计"}
        return {"message": {"content": json.dumps({"facts": [fact]})}}

    monkeypatch.setattr(agent, "_post", respond)
    assert agent.propose_facts(pid)["candidates"] == []
