import json

import pytest
from fastapi.testclient import TestClient

import server.app as app
from proposal.agent import LOCAL_MODEL_TIMEOUT_MESSAGE, ModelRequestRejected, ModelUnavailable, _http_model_error
from proposal.agent_journal import JournalConflict
from proposal.storage import InsufficientCreditsError, PendingUsageError, Store


SECRET = "sk-private-test-only"
CROSSREF_HINT = "也可以在「检索学术论文」输入主题关键词直接查 Crossref。"


@pytest.fixture
def chat_stream(tmp_path, monkeypatch):
    store = Store(tmp_path)
    project = store.create_project("校园节水")
    monkeypatch.setattr(app, "store", store)
    monkeypatch.setattr(app, "CLOUD_MODE", False)
    monkeypatch.setattr(app, "_platform_bundle_ready", lambda: True)
    monkeypatch.setenv("WOPALLY_MODEL_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("WOPALLY_WORKBENCH_API_KEY", "test-only")
    monkeypatch.setenv("OBSERVABILITY_ENABLED", "true")
    saved = []
    monkeypatch.setattr(app.observability, "send_events", saved.extend)

    def run(outcome, *, free=False):
        def stream(self, project_id, text):
            yield {"type": "status", "message": "正在处理"}
            if isinstance(outcome, Exception):
                raise outcome
            yield outcome

        monkeypatch.setattr(app.OllamaAgent, "chat_stream", stream)
        payload = {"message": "请给这个项目起一个名字", "stream": True}
        if free:
            payload["llm_config"] = {"provider": "preset"}
        previous = store.get_workbench_credit_balance("local_user")["free_chat_count"]
        response = TestClient(app.app).post(f"/api/projects/{project['id']}/chat", json=payload)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert len(frames) == 2 and frames[0]["type"] == "status"
        assert SECRET not in response.text
        assert SECRET not in json.dumps(saved, ensure_ascii=False)
        start, terminal = [item for item in saved if item["event"] == "model.stream"]
        assert start["status"] == "started"
        assert terminal["trace_id"] == response.headers["x-trace-id"]
        if free and isinstance(outcome, Exception):
            assert frames[0]["free_chats_remaining"] == previous - 1
            assert store.get_workbench_credit_balance("local_user")["free_chat_count"] == previous
        return frames[-1], terminal

    return run


@pytest.mark.parametrize(("failure", "code", "hint"), [
    (InsufficientCreditsError(SECRET), "INSUFFICIENT_CREDITS", "积分不足，请充值后继续，或使用自带 API Key。"),
    (_http_model_error(403, True, True), "UPSTREAM_REJECTED", "联系管理员检查平台通道"),
    (_http_model_error(403, True, False), "MODEL_EXECUTION_FAILED", "联系管理员检查平台通道"),
    (_http_model_error(401, False, True), "UPSTREAM_REJECTED", "请检查 API 地址、密钥、模型名和账户额度"),
    (ModelRequestRejected(SECRET), "UPSTREAM_REJECTED", "拒绝"),
    (ModelUnavailable(SECRET), "MODEL_EXECUTION_FAILED", "用量记录"),
    (ModelUnavailable(LOCAL_MODEL_TIMEOUT_MESSAGE), "MODEL_EXECUTION_FAILED", LOCAL_MODEL_TIMEOUT_MESSAGE),
    (ModelUnavailable(f"无法连接本机 Ollama（http://user:{SECRET}@example.invalid）。"),
     "MODEL_EXECUTION_FAILED", "请先启动 Ollama"),
    (ModelUnavailable(f"{LOCAL_MODEL_TIMEOUT_MESSAGE} {SECRET}"), "MODEL_EXECUTION_FAILED", "用量记录"),
    (ModelUnavailable(f"{SECRET} {CROSSREF_HINT}"), "MODEL_EXECUTION_FAILED", CROSSREF_HINT),
    (ModelUnavailable("模型未返回可用正文，请查看本次预留积分的用量记录。"), "MODEL_EXECUTION_FAILED", "预留积分"),
    (RuntimeError(SECRET), "OPERATION_FAILED", "对话"),
    (RuntimeError("本次对话无法安全保存，模型请求未发送。"), "OPERATION_FAILED", "模型请求未发送"),
    (PendingUsageError(SECRET), "BILLING_RECONCILIATION_PENDING", "用量正在核对"),
    (JournalConflict("本轮执行租约已失效，请查看原任务。"), "REVISION_CONFLICT", "请查看原任务"),
    (JournalConflict(SECRET), "REVISION_CONFLICT", "恢复原任务"),
])
def test_exception_after_stream_start(chat_stream, failure, code, hint):
    frame, terminal = chat_stream(failure, free=True)
    assert frame["type"] == "error" and hint in frame["error"]
    assert (terminal["stage"], terminal["status"], terminal["error_code"]) == ("invoke", "failed", code)


@pytest.mark.parametrize(("event", "code", "hint"), [
    ({"type": "error", "error": "找不到这个项目。"}, "NOT_FOUND", "找不到这个项目。"),
    ({"type": "error", "error": SECRET, "detail": SECRET}, "MODEL_EXECUTION_FAILED", "用量记录"),
    ({"type": "done", "message": "已完成"}, None, "已完成"),
])
def test_returned_terminal_event(chat_stream, event, code, hint):
    frame, terminal = chat_stream(event)
    assert frame["type"] == event["type"]
    assert hint in (frame["error"] if code else frame["message"])
    assert frame["free_chat"] is False
    assert terminal["stage"] == "result_returned"
    assert terminal["status"] == ("failed" if code else "completed")
    assert terminal["error_code"] == code


def test_unencodable_result_records_only_server_failure(chat_stream):
    frame, terminal = chat_stream({"type": "done", "message": object()})
    assert frame["type"] == "error"
    assert terminal["status"] == "failed" and terminal["error_code"] == "OPERATION_FAILED"
