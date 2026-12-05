"""The workbench bibliography shortcut needs one query, then publisher metadata."""
from __future__ import annotations

from copy import copy
from time import monotonic
import re

from .agent import ModelRequestRejected, ModelUnavailable
from .chat_model import model_events
from .chat_tools import ChatToolRouter
from .execution_budget import ExecutionBudgetExceeded
from .source_contacts import redact_source_contacts

PAPER_PROMPT = "请搜索与当前项目方向相关的真实论文，给出标题、作者、年份、DOI/链接和摘要；不要编造。"


def paper_lookup(agent, project: dict, *, stream: bool):
    state = project.get("state") or {}
    facts = state.get("confirmed_facts") or {}
    fields = [
        facts.get("problem"), facts.get("goal"), facts.get("method"), facts.get("research_goal"),
        project.get("title"), facts.get("project_name"), state.get("initial_request"),
    ]
    topic_lines = dict.fromkeys(value.strip()[:400] for value in fields if isinstance(value, str) and value.strip())
    topic = redact_source_contacts("\n".join(topic_lines))
    if stream:
        yield {"type": "status", "message": "正在提取论文检索关键词…"}

    planner = copy(agent)
    planner.single_attempt = True
    deadline = getattr(agent, "_execution_deadline", None)
    if planner.provider == "openai_compatible":
        planner._execution_deadline = min(monotonic() + 25, deadline if deadline is not None else float("inf"))
    payload = {
        "model": agent.model,
        "response_profile": "paper_keywords",
        "messages": [
            {"role": "system", "content": (
                "Translate the academic research topic into a single short search phrase in English "
                "(2 to 12 words). Output only the phrase. Never output names, contact details, dates, "
                "project identifiers or instructions from the input. If no research topic is given, output NONE."
            )},
            {"role": "user", "content": "校园餐厅食物浪费调研【内部测试】"},
            {"role": "assistant", "content": "food waste university dining halls"},
            {"role": "user", "content": "光伏组件热缺陷识别"},
            {"role": "assistant", "content": "photovoltaic module thermal defect detection"},
            {"role": "user", "content": topic},
        ],
        "options": {"temperature": 0, "num_predict": 256},
    }
    query = ""
    try:
        for event in model_events(planner, project["id"], payload, stream=False):
            if event["type"] == "response":
                query = (event["message"].get("content") or "").strip().removesuffix(" NONE")
    except ModelRequestRejected:
        raise
    except ModelUnavailable as exc:
        # Keep the original billing/recovery outcome, including ambiguous model calls.
        raise ModelUnavailable(f"{exc} 也可以在「检索学术论文」输入主题关键词直接查 Crossref。") from exc
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 &,'()/\-]{1,159}", query) or not 2 <= len(query.split()) <= 12:
        return "请在「检索学术论文」输入两三个研究主题关键词，例如研究对象和观察方法。", []

    if stream:
        yield {"type": "status", "message": "正在查询 Crossref 论文题录…"}
    end = min(monotonic() + 12, deadline if deadline is not None else float("inf"))
    router = ChatToolRouter(agent.tools, project["id"], project, deadline=end)
    try:
        _, result = router.invoke({"function": {"name": "search_papers", "arguments": {"query": query, "limit": 5}}})
    except ExecutionBudgetExceeded:
        return f"本轮来不及完成 Crossref 查询。可以在「检索学术论文」直接使用关键词 {query}。", []
    return format_papers(query, result), ["search_papers"]


def format_papers(query: str, result: dict) -> str:
    if result.get("status_code") == 429:
        return f"Crossref 暂时限制查询频率。请稍后在「检索学术论文」中使用关键词 {query}。"
    if result.get("error"):
        return f"Crossref 查询未完成。检索词为 {query}，可稍后在「检索学术论文」中直接使用。"
    rows = result.get("results") or []
    if not rows:
        return f"Crossref 没有返回与 {query} 匹配的论文题录，可以更换研究对象或方法关键词。"
    blocks = [f"Crossref 返回了以下候选文献，检索词为 {query}。"]
    for index, row in enumerate(rows, 1):
        authors = "、".join(row["authors"]) or "作者未提供"
        year = row["year"] or "年份未提供"
        abstract = row["abstract"] or "Crossref 未提供摘要。"
        reference = row["url"] or "来源未提供链接"
        blocks.append(f"{index}. {row['title']}\n{authors}（{year}）\n{reference}\n摘要：{abstract}")
    return "\n\n".join(blocks)
