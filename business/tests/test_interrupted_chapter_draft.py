"""Exercise interrupted Ollama drafts at the Java worker receipt boundary."""
import io
import json

import pytest

from test_java_chapter_worker import execute, model_response, model_server, task
from material_worker import hydrate, SnapshotRetriever
from proposal.agent import ModelUnavailable, OllamaAgent
from proposal.tools import ProposalTools
from proposal.workflow import REVIEW_WEIGHTS


def interrupted_reply(handler, content, **metadata):
    body = json.dumps({"done": False, "message": {"content": content}, **metadata}).encode()
    handler.send_response(200)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def review(score):
    return json.dumps({
        "overall_score": score, "passed": False, "strengths": [], "weaknesses": ["说明不够清楚"],
        "actionable_revisions": ["请改写观察步骤"], "user_action_required": [], "blocking_issues": [],
        "dimensions": [{"name": name, "score": score, "weight": weight, "comment": "需要修订"}
                       for name, weight in REVIEW_WEIGHTS.items()],
    })


@pytest.mark.parametrize(("counts", "known_tokens"), [
    ({}, 0), ({"prompt_eval_count": 8}, 8), ({"eval_count": 3}, 3),
    ({"prompt_eval_count": 8, "eval_count": 3}, 11),
])
def test_first_partial_draft_delivers_text_and_only_confirmed_usage(tmp_path, monkeypatch, counts, known_tokens):
    draft = "按观察计划记录。" * 500 + "尚待补全"
    calls = []

    def respond(handler, payload):
        calls.append(payload)
        interrupted_reply(handler, draft, **counts)

    with model_server(monkeypatch, respond):
        receipt = execute(tmp_path)
    call, = calls
    assert call["stream"] is False and "format" not in call
    assert receipt["outcome"] == "completed"
    result = receipt["result"]
    assert result["content"] == draft
    assert result["generation_interrupted"] is True
    assert result["review_incomplete"] is True
    assert result["usage"]["incomplete"] is True
    assert result["usage"]["total_prompt_tokens"] == counts.get("prompt_eval_count", 0)
    assert result["usage"]["total_completion_tokens"] == counts.get("eval_count", 0)
    assert result["usage"]["grand_total_tokens"] == known_tokens
    assert [e["total_tokens"] for e in result["usage_events"]] == ([known_tokens] if known_tokens else [])
    assert result["review_card"]["score"] is None and not result["passed"]


def test_interrupted_rewrite_keeps_best_reviewed_draft_and_marks_job_interrupted(tmp_path, monkeypatch):
    original, revision, partial = "第一版的观察步骤。", "第二版的观察步骤。", "中断的第三版。"
    replies = [original, review(72), revision, review(60), partial]
    stages = []

    def respond(handler, payload):
        stages.append("review" if "format" in payload else "draft")
        text = replies[len(stages) - 1]
        if text == partial:
            interrupted_reply(handler, text)
        else:
            model_response(handler, text)

    with model_server(monkeypatch, respond):
        receipt = execute(tmp_path)
    assert stages == ["draft", "review", "draft", "review", "draft"]
    assert receipt["outcome"] == "completed"
    result = receipt["result"]
    assert result["content"] == original and result["review_card"]["score"] == 72
    assert result["generation_interrupted"] is True
    assert result["review_incomplete"] is True and result["revision_incomplete"] is True
    assert result["usage"]["incomplete"] is True and result["usage"]["grand_total_tokens"] == 48
    assert len(result["usage_events"]) == 4


@pytest.mark.parametrize("content", [None, "  \n", {"text": "格式错误"}])
def test_false_without_body_still_needs_review(tmp_path, monkeypatch, content):
    calls = []

    def respond(handler, payload):
        calls.append(payload)
        interrupted_reply(handler, content)

    with model_server(monkeypatch, respond):
        receipt = execute(tmp_path)
    assert len(calls) == 1 and receipt["outcome"] == "needs_review"
    result = receipt["result"]
    assert "content" not in result and "generation_interrupted" not in result
    assert result["usage_events"] == []


def test_incomplete_reviewer_body_is_not_a_draft(tmp_path, monkeypatch):
    draft = "正常返回的观察方法。"
    stages = []

    def respond(handler, payload):
        if "format" in payload:
            stages.append("review")
            interrupted_reply(handler, review(95))
        else:
            stages.append("draft")
            model_response(handler, draft)

    with model_server(monkeypatch, respond):
        receipt = execute(tmp_path)
    result = receipt["result"]
    assert stages == ["draft", "review"] and receipt["outcome"] == "completed"
    assert result["content"] == draft and result["review_incomplete"] and result["review_card"]["score"] is None
    assert "generation_interrupted" not in result and "incomplete" not in result["usage"]
    assert result["usage"]["grand_total_tokens"] == 12


def test_terminal_length_response_keeps_its_confirmed_usage(tmp_path, monkeypatch):
    calls = []

    def respond(handler, payload):
        calls.append(payload["stream"])
        model_response(handler, "达到上限的草稿。", done_reason="length")

    with model_server(monkeypatch, respond):
        receipt = execute(tmp_path)
    result = receipt["result"]
    assert calls == [False] and receipt["outcome"] == "completed"
    assert result["review_incomplete"] and result["history"][0]["critic"]["error_code"] == "draft_truncated"
    assert "generation_interrupted" not in result and "incomplete" not in result["usage"]
    assert result["usage"]["grand_total_tokens"] == 12


@pytest.mark.parametrize("provider", ["ollama", "openai_compatible"])
def test_interrupted_ollama_envelope_is_scoped_to_local_workbench_drafts(tmp_path, monkeypatch, provider):
    job = task()
    store, _ = hydrate(job, tmp_path / "snapshot")
    pid = job["project_id"]
    tools = ProposalTools(store, SnapshotRetriever(store, pid, None))
    calls = []

    def respond(handler, payload):
        calls.append(payload["model"])
        interrupted_reply(handler, "普通接口不能采用的残稿。")

    with model_server(monkeypatch, respond):
        agent = OllamaAgent(store, tools, model=job["model"], provider=provider)
        if provider == "openai_compatible":
            def openai_reply(request, **kwargs):
                calls.append(json.loads(request.data)["model"])
                return io.BytesIO(b'{"done":false,"message":{"content":"partial"}}')
            agent.request_opener = openai_reply
        with pytest.raises(ModelUnavailable):
            agent.generate_section(pid, job["section_id"], local_chapter_job=provider == "openai_compatible")
    assert calls == [job["model"]]
    assert not store.get_project(pid)["sections"]
    assert not store.list_section_versions(pid, job["section_id"])
