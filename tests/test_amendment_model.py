"""Exercise actual role dispatch and provider binding without network credentials."""
import json
from types import SimpleNamespace

import pytest

from server.proposal.amendment_model import RoleTool, bind_model, run_role
from server.proposal.material_network import safe_urlopen


def action(name="read_caps", arguments=None, ident="evidence-1"):
    return {"id": ident, "function": {"name": name, "arguments": arguments}}


def decide(ids, outcome="continue"):
    content = {"outcome": outcome, "selected_ids": ids, "reason": "根据条款核对"}
    return {"content": json.dumps(content, ensure_ascii=False)}


def exercise(first, final=None, *, lookup=None):
    reads = []
    def read(args):
        reads.append(args)
        return {"id": "cap-current", "quote": "资助金额上限8000元"} if lookup is None else lookup(args)

    schema = {"type": "object", "properties": {"version": {"type": "string", "enum": ["current", "old"]}},
              "required": ["version"], "additionalProperties": False}
    tools = {"read_caps": RoleTool("读取指定版本条款", schema, read)}
    messages_sent = []
    responses = iter([first, final])
    def model_call(messages, schemas):
        messages_sent.append((list(messages), schemas))
        return next(responses)

    result = run_role("notice", {"candidate_ids": ["cap-current", "cap-old"], "outcomes": ["continue", "review"]},
                      tools, model_call=model_call)
    return result, messages_sent, reads


def test_tool_call_is_dispatched_and_final_decision_sees_quoted_evidence_and_same_call_id():
    result, calls, reads = exercise({"tool_calls": [action(arguments='{"version":"current"}')]},
                                    decide(["cap-current"]))
    assert result["decision"]["selected_ids"] == ["cap-current"]
    assert result["tool_calls"] == [{"name": "read_caps", "status": "completed"}]
    assert reads == [{"version": "current"}]
    assert [len(schemas) for _, schemas in calls] == [1, 0]
    message = calls[1][0][-1]
    assert message["tool_call_id"] == "evidence-1" and "8000" in message["content"]


def test_can_return_review_after_inspection():
    result, _, _ = exercise({"tool_calls": [action(arguments={"version": "old"})]}, decide([], "review"))
    assert result["status"] == "completed"
    assert result["decision"]["outcome"] == "review"


@pytest.mark.parametrize("first", [
    decide([]),
    {"tool_calls": [action("write_draft", {})]},
    {"tool_calls": [action(arguments={"version": "bad"})]},
    {"tool_calls": [action(arguments={"version": "old", "project_id": "other"})]},
    {"tool_calls": [action(arguments="broken-json")]},
    {"tool_calls": [action(arguments={"version": "old"}), action(arguments={"version": "current"})]},
    {"tool_calls": [action(arguments={})] * 5},
])
def test_invalid_first_turn_cannot_read_or_write_or_trigger_more_provider_calls(first):
    result, calls, reads = exercise(first)
    assert result["status"] == "needs_review" and result["decision"] is None
    assert len(calls) == 1 and not reads


@pytest.mark.parametrize("final", [
    decide(["unknown"]), decide(["cap-old"]), decide(["cap-current", "cap-current"]),
    decide([], "publish"), {"content": "incomplete"}, {"content": "{}", "finish_reason": "length"},
    {"tool_calls": [action(arguments={"version": "old"})]},
])
def test_ungrounded_or_malformed_decision_stops(final):
    result, calls, _ = exercise({"tool_calls": [action(arguments={"version": "current"})]}, final)
    assert result["status"] == "needs_review" and result["decision"] is None
    assert len(calls) == 2


def test_tool_failure_keeps_provider_from_reading_exception_details():
    def missing(_):
        raise KeyError("unavailable")
    result, calls, _ = exercise({"tool_calls": [action(arguments={"version": "old"})]}, lookup=missing)
    assert result["decision"] is None
    assert result["tool_calls"] == [{"name": "read_caps", "status": "failed"}]
    assert len(calls) == 1


def test_all_roles_have_different_instructions_and_no_context_from_other_roles():
    prompts = []
    for role in ("notice", "interview", "writer", "verifier"):
        def call(messages, schemas):
            if schemas:
                assert len(messages) == 2
                prompts.append(messages[0]["content"])
                return {"tool_calls": [action("evidence", {})]}
            return decide([])
        result = run_role(role, {"candidate_ids": []}, {"evidence": RoleTool(
            "Read", {"type": "object", "properties": {}}, lambda _: {"status": "observed"},
        )}, model_call=call)
        assert result["status"] == "completed"
    assert len(set(prompts)) == 4


def test_binder_uses_one_pinned_request_per_turn_and_records_usage(monkeypatch):
    class Candidate:
        model = "user-selected"
        provider = "openai_compatible"
        platform_transport = False
        meter = None
        _execution_deadline = None
        def _post(self, path, payload, timeout):
            assert self.request_opener is safe_urlopen and self.single_attempt
            assert path == "/api/chat" and payload["format"] == "json" and not payload["stream"]
            assert 0 < timeout <= 75
            return {"message": {"content": "ok"}}
        def _record_usage(self, project_id, task_type, response):
            assert project_id == "project-a" and task_type == "amendment_agents"
    candidate = Candidate()
    call = bind_model(candidate, "project-a")
    assert call([{"role": "user", "content": "safe context"}], [])["content"] == "ok"
    assert candidate._execution_deadline is None and not hasattr(candidate, "single_attempt")


def test_binder_refuses_unmetered_platform_model():
    agent = SimpleNamespace(provider="openai_compatible", platform_transport=True, meter=None)
    with pytest.raises(ValueError):
        bind_model(agent, "p")


def test_ollama_protocol_two_turns_record_actual_usage_and_grounded_result():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    from server.proposal.agent import OllamaAgent

    requests = []
    class LocalOllama(BaseHTTPRequestHandler):
        def do_POST(self):
            size = int(self.headers["Content-Length"])
            data = json.loads(self.rfile.read(size))
            requests.append((self.path, data))
            body = ({"plan": "A"} if "plan" in data["format"]["properties"]
                    else {"outcome": "continue", "votes": {"cap": True}, "reason": "已核对条款"})
            message = {"role": "assistant", "content": json.dumps(body)}
            result = json.dumps({"message": message, "prompt_eval_count": 5, "eval_count": 2}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

        def log_message(self, *_):
            pass

    usages = []
    with ThreadingHTTPServer(("127.0.0.1", 0), LocalOllama) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            agent = OllamaAgent(SimpleNamespace(record_token_usage=lambda **u: usages.append(u)), None,
                                f"http://127.0.0.1:{server.server_port}", "test-role-model")
            result = run_role("writer", {"candidate_ids": ["cap"]}, {
                "read": RoleTool("当前条款", {"type": "object", "properties": {}}, lambda _: {"id": "cap"}),
            }, model_call=bind_model(agent, "project"))
        finally:
            server.shutdown()
            thread.join(5)
    assert result["decision"]["selected_ids"] == ["cap"]
    assert [path for path, _ in requests] == ["/api/chat", "/api/chat"]
    planning, decision = requests[0][1], requests[1][1]
    assert not planning["tools"] and not decision["tools"]
    assert planning["format"]["properties"]["plan"] == {"type": "string", "enum": ["A"]}
    assert "selected_ids" not in planning["messages"][0]["content"]
    offered = json.loads(planning["messages"][-1]["content"])["available_tools"]
    assert [tool["name"] for tool in offered] == ["read"]
    observations = json.loads(decision["messages"][-1]["content"])["observations"]
    assert observations == [{"tool": "read", "result": {"id": "cap"}}]
    assert decision["format"]["properties"]["votes"] == {
        "type": "object", "properties": {"cap": {"type": "boolean"}},
        "required": ["cap"], "additionalProperties": False,
    }
    assert [u["total_tokens"] for u in usages] == [7, 7]


def test_byok_network_validation_error_uses_workbench_error_path():
    from server.proposal.agent import ModelUnavailable
    def rejected(*args, **kwargs):
        raise ValueError("disallowed upstream address")
    agent = SimpleNamespace(provider="openai_compatible", platform_transport=False, meter=None,
                            _execution_deadline=None, model="byok", _post=rejected)
    with pytest.raises(ModelUnavailable, match="自定义模型地址"):
        bind_model(agent, "p")([], [])


@pytest.mark.parametrize("first_content", [
    '{"outcome": "continue", "selected_ids": [], "reason": "需要查看两版通知的适用范围和条款，以便进行比对。"}',
    '{"reads":[{"name":"read_notice_scope","arguments":{}}]}',
    '{"plan":"read_notice_scope"}',
    '{"plan":"Z"}',
    '{"reads":[{"name":"save_project","arguments":{}}]}',
    '{"reads":[{"name":"read","arguments":{"project":"somewhere-else"}}]}',
])
def test_local_structured_read_requires_authorized_model_choice_before_first_evidence(first_content):
    sent, read = [], []
    def transport(_, payload, timeout):
        sent.append(payload)
        return {"message": {"role": "assistant", "content": first_content, "finish_reason": "stop"}}
    agent = SimpleNamespace(model="qwen2.5:1.5b", provider="ollama", platform_transport=False, meter=None,
                            _execution_deadline=None, _post=transport, _record_usage=lambda *_: None)
    result = run_role("notice", {"candidate_ids": []},
                      {"read": RoleTool("获取通知", {"type": "object", "properties": {}}, lambda args: read.append(args))},
                      model_call=bind_model(agent, "p"))
    assert len(sent) == 1 and not read and result["decision"] is None
    assert result["model_calls"] == 1 and result["status"] == "needs_review"


@pytest.mark.parametrize(("base", "vercel", "earlier", "elapsed", "expected"), [
    ("http://127.0.0.1:11434", "", None, 0, 300),
    ("http://[::1]:11434", "", None, 650, 250),
    ("http://localhost:11434", "", 100, 0, 100),
    ("http://127.0.0.1:11434", "1", None, 0, 43),
    ("http://remote.invalid:11434", "", None, 0, 75),
])
def test_cold_ollama_budget_respects_host_and_earlier_deadlines(monkeypatch, base, vercel, earlier, elapsed, expected):
    from server.proposal import amendment_model
    clock = [10.0]
    monkeypatch.setattr(amendment_model.time, "monotonic", lambda: clock[0])
    monkeypatch.setenv("VERCEL", vercel)
    timeouts = []
    def post(path, payload, timeout):
        timeouts.append(timeout)
        return {"message": decide([])}
    agent = SimpleNamespace(model="test", provider="ollama", platform_transport=False, meter=None, base_url=base,
                            _execution_deadline=10+earlier if earlier else None, _post=post, _record_usage=lambda *_: None)
    call = bind_model(agent, "test")
    clock[0] += elapsed
    call([{"role": "system", "content": "decide"}, {"role": "user", "content": "{}"}], [])
    assert timeouts == [expected]


def test_ollama_plan_enum_only_exposes_complete_read_combinations():
    from server.proposal.amendment_model import _local_exchange, _local_response
    plans = [["full"], ["scope", "cap"]]
    messages = [{"role": "system", "content": "choose"}, {"role": "user", "content": json.dumps({"evidence_plans": plans})}]
    tool = RoleTool("read", {"type": "object", "properties": {}}, lambda _: None)
    wire, schema = _local_exchange(messages, [tool.schema(k) for k in ("full", "scope", "cap")])
    assert schema["properties"] == {"plan": {"type": "string", "enum": ["A", "B"]}}
    packet = {"messages": wire, "format": schema}
    selected = _local_response({"content": '{"plan":"B"}'}, packet)
    assert [call["function"] for call in selected["tool_calls"]] == [
        {"name": "scope", "arguments": {}}, {"name": "cap", "arguments": {}},
    ]


@pytest.mark.parametrize("votes", [None, {}, {"P1": "true", "P2": False}, {"P1": True}, {"P1": True, "P2": True, "P3": True}])
def test_local_writer_never_derives_approvals_from_prose_or_missing_votes(votes):
    from server.proposal.amendment_model import _local_exchange, _local_response
    context = {"role": "writer", "candidate_ids": ["P1", "P2", "P3"]}
    messages = [{"role": "system", "content": "decide"}, {"role": "user", "content": json.dumps(context)},
                {"role": "tool", "tool_name": "read", "content": '[{"id":"P1"},{"id":"P2"}]'}]
    wire, schema = _local_exchange(messages, [])
    assert json.loads(wire[-1]["content"])["context"]["candidate_ids"] == ["P1", "P2"]
    packet = {"messages": wire, "format": schema}
    response = {"outcome": "continue", "reason": "所有候选改动都与已确认事实相符。"}
    response.update({"votes": votes} if votes is not None else {"selected_ids": []})
    assert not _local_response({"content": json.dumps(response)}, packet)
    response.pop("selected_ids", None)
    response["votes"] = {"P1": True, "P2": False}
    assert json.loads(_local_response({"content": json.dumps(response)}, packet)["content"])["selected_ids"] == ["P1"]


@pytest.mark.parametrize(("actions", "outcome", "selected"), [
    ({"P4": "提议采用此修改", "P6": "提议采用此修改"}, "continue", ["P4", "P6"]),
    ({"P4": "保留原文并转人工", "P6": "保留原文并转人工"}, "review", []),
    ({"P4": "提议采用此修改", "P6": "保留原文并转人工"}, "review", []),
    ({}, None, None),
    ({"P4": "提议采用此修改"}, None, None),
    ({"P4": "提议采用此修改", "P6": True}, None, None),
    ({"P4": "提议采用此修改", "P6": "已经修改好了"}, None, None),
    ({"P4": "提议采用此修改", "P6": "提议采用此修改", "P5": "提议采用此修改"}, None, None),
    ('{"actions":{"P4":"保留原文并转人工","P4":"提议采用此修改","P6":"提议采用此修改"},"reason":"提出修改"}', None, None),
    ('{"outcome":"review","votes":{"P4":false,"P6":false},"reason":"修订后的摘要中申请资助金额符合通知上限。"}', None, None),
])
def test_focused_local_writer_obeys_explicit_actions_even_when_prose_favors_the_edit(actions, outcome, selected):
    calls = []
    def transport(_path, payload, timeout):
        calls.append(payload)
        if len(calls) == 1:
            content = '{"plan":"A"}'
        else:
            fields = payload["format"]["properties"]
            assert set(fields) == {"actions", "reason"}
            choices = {"type": "string", "enum": ["提议采用此修改", "保留原文并转人工"]}
            assert fields["actions"]["properties"] == {"P4": choices, "P6": choices}
            assert fields["actions"]["required"] == ["P4", "P6"]
            assert "尚未采用" in payload["messages"][0]["content"]
            observed = json.loads(payload["messages"][1]["content"])["observations"][0]["result"]
            assert [row["before"] for row in observed] == ["9200元", "9200元"]
            content = actions if isinstance(actions, str) else json.dumps({
                "actions": actions, "reason": "修订后的摘要中申请资助金额符合通知上限。",
            })
        return {"message": {"content": content}}

    agent = SimpleNamespace(model="test", provider="ollama", platform_transport=False, meter=None,
                            _execution_deadline=None, _post=transport, _record_usage=lambda *_: None)
    result = run_role("writer", {"candidate_ids": ["P4", "P6"], "revision_task": "只处置反馈位置"},
                      {"read_local_edits": RoleTool("核查标出的拟改位置", {"type": "object", "properties": {}},
                           lambda _: [{"id": h, "before": "9200元", "after": "8000元"} for h in ("P4", "P6")])},
                      model_call=bind_model(agent, "p"))
    assert len(calls) == 2
    if outcome is None:
        assert result["status"] == "needs_review" and result["decision"] is None
    else:
        assert result["decision"]["outcome"] == outcome and result["decision"]["selected_ids"] == selected
