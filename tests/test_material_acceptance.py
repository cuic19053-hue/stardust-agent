"""Offline send-point regression for the opt-in project. No provider traffic."""
import json
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from test_direct_model_broker import OWNER, PID, PROFILE, private, response, sdk_request
from test_material_worker_api_proxy import JOB_ID, LEASE, PROJECT_ID, api, app, auth_headers, setup_proxy
from proposal import direct_model_broker as broker, material_acceptance as acceptance
from proposal.openai_adapter import build_request
from proposal.workflow import CriticResponse, CRITIC_SYSTEM_PROMPT

BASE = "https://api.deepseek.com/v1"
MESSAGES = [{"role": "system", "content": "根据材料写作。"}, {"role": "user", "content": "观察豆苗。"}]


@pytest.mark.parametrize("model", ["deepseek-v4-flash", "deepseek-flash"])
def test_broker_sends_selected_alias_once_with_qa_limits(private, monkeypatch, model):
    client, store, _ = private
    ciphertext = broker.encrypt_config(OWNER, {**PROFILE, "model": model})
    store._rest.side_effect = lambda table, **_: ([{"id": PID, "owner_id": OWNER}] if table == "projects"
                                                  else [{"ciphertext": ciphertext}])
    monkeypatch.setenv("STARDUST_ACCEPTANCE_PROJECT", PID)
    sent = Mock(return_value=response({"choices": [{"message": {"content": '{"coverage":"none","ids":[],"answer":""}'}}]}))
    monkeypatch.setattr(broker, "safe_urlopen", sent)
    reply = client.post("material-deepseek-completion", json={"project_id": PID, "request": sdk_request()})
    assert reply.status_code == 200
    request = sent.call_args.args[0]
    wire = json.loads(request.data)
    assert request.full_url == "https://api.deepseek.com/chat/completions"
    assert wire["model"] == model and wire["thinking"] == {"type": "disabled"} and wire["max_tokens"] == 1024
    assert len(request.data) + 1024 <= 32768
    sent.assert_called_once()


def test_broker_project_scope_and_non_byok(private, monkeypatch):
    client, store, _ = private
    monkeypatch.setenv("STARDUST_ACCEPTANCE_PROJECT", PID)
    sent = Mock(return_value=response({"choices": [{"message": {"content": '{"coverage":"none","ids":[],"answer":""}'}}]}))
    monkeypatch.setattr(broker, "safe_urlopen", sent)
    cmd = {"project_id": PID, "request": sdk_request()}
    # Otherwise-supported deepseek-chat is excluded from the acceptance tariff.
    assert client.post("material-deepseek-completion", json=cmd).status_code == 422
    monkeypatch.setenv("STARDUST_ACCEPTANCE_PROJECT", PID + " ")
    assert client.post("material-deepseek-completion", json=cmd).status_code == 200
    assert "thinking" not in json.loads(sent.call_args.args[0].data)
    monkeypatch.setenv("STARDUST_ACCEPTANCE_PROJECT", PID)
    preset = broker.encrypt_config(OWNER, {"provider": "preset"})
    store._rest.side_effect = lambda table, **_: ([{"id": PID, "owner_id": OWNER}] if table == "projects"
                                                  else [{"ciphertext": preset}])
    assert client.post("material-deepseek-completion", json=cmd).status_code == 422
    sent.assert_called_once()


def test_final_schema_and_framing_boundary():
    schema = CriticResponse.model_json_schema()
    wire = build_request({"messages": [{"role": "system", "content": CRITIC_SYSTEM_PROMPT}, MESSAGES[1].copy()],
                          "format": schema}, default_model="deepseek-flash", stream=False,
                         platform_transport=False, metered=False)
    wire.update(max_tokens=5000, n=9, thinking={"type": "enabled"}, max_completion_tokens=10000)
    def encode():
        return acceptance.encode(BASE, wire, output_limit=2048)
    raw = encode()
    out = json.loads(raw)
    assert out["max_tokens"] == 2048 and out["thinking"] == {"type": "disabled"}
    assert "n" not in out and "max_completion_tokens" not in out
    assert out["response_format"] == {"type": "json_object"}
    assert json.dumps(schema, ensure_ascii=False, separators=(",", ":")) in out["messages"][0]["content"]
    wire["messages"][1]["content"] += "a" * (32768 - 1024 - len(raw))
    assert len(encode()) + 1024 == 32768
    wire["messages"][1]["content"] += "a"
    with pytest.raises(HTTPException) as exc:
        encode()
    assert exc.value.status_code == 413


def test_worker_checks_lease_project_then_bounds_each_of_six_sends(api, monkeypatch):
    client, _, _ = api
    ctx = {"id": JOB_ID, "project_id": PROJECT_ID, "owner_id": OWNER, "kind": "section",
           "payload": {"paid": True, "platform": False, "config_ciphertext": "fixture"}}
    grants = setup_proxy(monkeypatch, ctx)
    cfg = {**PROFILE, "model": "deepseek-v4-flash"}
    monkeypatch.setattr(app, "decrypt_config", lambda *_: cfg)
    monkeypatch.setenv("STARDUST_ACCEPTANCE_PROJECT", PROJECT_ID)
    sent = []
    def provider(req, **_):
        sent.append(req)
        return response({"choices": [{"message": {"content": "章节正文"}}]})
    monkeypatch.setattr(app, "safe_urlopen", provider)
    monkeypatch.setattr(app, "wopally_urlopen", Mock(side_effect=AssertionError("unexpected platform call")))
    draft = {"model": "worker-proxy", "messages": MESSAGES, "max_tokens": 4096}
    critic = {**draft, "response_format": {"type": "json_schema", "json_schema": {"schema": {"type": "object"}}}}
    def send(body):
        return client.post("/api/material/internal/model", json={"job_id": JOB_ID, "lease": LEASE, "request_body": body},
                           headers=auth_headers()).status_code
    for body in [draft, critic] * 3:
        assert send(body) == 200
    assert len(sent) == len(grants) == 6
    for req in sent:
        out = json.loads(req.data)
        assert req.full_url == BASE + "/chat/completions"
        assert out["thinking"] == {"type": "disabled"} and out["model"] == cfg["model"] and out["max_tokens"] == 2048
        assert len(req.data) + 1024 <= 32768
    assert json.loads(sent[-1].data)["response_format"] == {"type": "json_object"}
    assert send({**draft, "messages": [{"role": "user", "content": "字"*11000}]}) == 413
    for key, value in (("model", "deepseek-pro"), ("base_url", "https://api.deepseek.com.other.invalid/v1")):
        with monkeypatch.context() as m:
            m.setitem(cfg, key, value)
            assert send(draft) == 422
    ctx["payload"]["platform"] = True
    assert send(draft) == 422 and len(sent) == len(grants) == 6
    ctx["payload"]["platform"] = False
    monkeypatch.setenv("STARDUST_ACCEPTANCE_PROJECT", PID)
    assert send(draft) == 200 and "thinking" not in json.loads(sent[-1].data)


@pytest.mark.parametrize("value", ["", None, "*", PROJECT_ID.upper(), PROJECT_ID + " "])
def test_only_literal_project_opts_in(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("STARDUST_ACCEPTANCE_PROJECT", raising=False)
    else:
        monkeypatch.setenv("STARDUST_ACCEPTANCE_PROJECT", value)
    assert not acceptance.enabled(PROJECT_ID) and not acceptance.enabled("")
