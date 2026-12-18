"""Offline contracts. Set STARDUST_TEST_CLOUD_JAR to also exercise the real JVM and isolated PostgREST."""
import base64
import io
import json
import os
import socket
import ssl
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
from proposal import direct_model_broker as broker

OWNER = "00000000-0000-4000-8000-000000000001"
PID = "a" * 32
PROFILE = {"provider": "openai_compatible", "base_url": "https://api.deepseek.com/v1", "api_key": "account-fixture",
           "model": "deepseek-chat", "image_api_key": "image-fixture"}


def response(data):
    out = io.BytesIO(json.dumps(data).encode())
    out.status = 200
    return out


@pytest.fixture
def private(monkeypatch):
    monkeypatch.setenv("STARDUST_ENGINE_ONLY", "true")
    monkeypatch.setenv("STARDUST_CREDENTIAL_BROKER", "true")
    monkeypatch.setenv("STARDUST_BUSINESS_SECRET", "b" * 40)
    monkeypatch.setenv("STARDUST_BUSINESS_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("SUPABASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "fixture")
    monkeypatch.setenv("USER_CONFIG_ENCRYPTION_KEY", base64.urlsafe_b64encode(b"z"*32).decode())
    store = Mock(project_url="https://db.invalid")
    store._headers.side_effect = lambda headers: {**headers, "Authorization": "Bearer user-jwt"}
    store._identity.return_value = {"user_id": OWNER, "access_token": "user-jwt"}
    ct = broker.encrypt_config(OWNER, PROFILE)
    def read(table, *, params):
        assert params["owner_id"] == "eq." + OWNER
        if table == "projects":
            return [{"id": PID, "owner_id": OWNER}] if params["id"] == "eq." + PID else []
        assert table == "user_model_configs"
        return [{"ciphertext": ct, "updated_at": "2025-01-01T12:00:00Z"}]
    store._rest.side_effect = read
    app = FastAPI()
    app.include_router(broker.model_broker_router(lambda: store))
    with TestClient(app, base_url="http://testserver/internal/direct",
                    headers={"X-Stardust-Engine": "b"*40, "Authorization": "Bearer user-jwt"}) as client:
        yield client, store, ct


@pytest.mark.parametrize("headers,code", [({"X-Stardust-Engine": "wrong"}, 403), ({"Authorization": "Bearer other"}, 401)])
def test_private_operations_require_service_and_matching_verified_identity(private, headers, code):
    client, store, _ = private
    for name in ("account-model-status", "account-model-save", "account-model-delete",
                 "chapter-model-params", "material-deepseek-completion"):
        assert client.post(name, headers=headers, json={}).status_code == code
    store._rest.assert_not_called()


def test_disabled_or_foreign_scope_cannot_read_or_invoke(private, monkeypatch):
    client, store, _ = private
    assert client.post("account-model-status", json={"owner_id": "bob"}).status_code == 422
    assert client.post("material-deepseek-completion", json={"project_id": "b"*32, "request": {}}).status_code == 404
    assert all(call.args != ("user_model_configs",) for call in store._rest.call_args_list)
    for name in ("STARDUST_CREDENTIAL_BROKER", "STARDUST_ENGINE_ONLY"):
        with monkeypatch.context() as m:
            m.setenv(name, "false")
            assert client.post("account-model-status", json={}).status_code == 404


def test_status_keep_keys_and_racing_rotation(private, monkeypatch):
    client, _, ciphertext = private
    status = client.post("account-model-status", json={})
    assert status.json()["config"]["deepseek_ready"] and status.json()["config"]["has_image_api_key"]
    assert all(s not in status.text for s in ("account-fixture", "image-fixture", ciphertext, "user-jwt"))
    recorded = []
    def write(req, **_):
        assert req.method == "PATCH" and "updated_at=eq." in req.full_url
        assert "owner_id=eq." + OWNER in req.full_url
        saved = json.loads(req.data)
        assert saved["owner_id"] == OWNER
        recorded.append(broker.decrypt_config(OWNER, saved["ciphertext"]))
        return response([{"owner_id": OWNER}] if len(recorded) == 1 else [])
    monkeypatch.setattr(broker, "supabase_urlopen", write)
    change = {"provider": "openai_compatible", "model": "deepseek-reasoner", "api_key": "", "image_api_key": ""}
    assert client.post("account-model-save", json=change).json() == {"saved": True}
    assert recorded[0]["api_key"] == PROFILE["api_key"] and recorded[0]["image_api_key"] == PROFILE["image_api_key"]
    assert client.post("account-model-save", json=change).status_code == 409
    assert client.post("account-model-save", json={**change, "base_url": "https://other.invalid"}).status_code == 422
    assert len(recorded) == 2


def test_owner_encrypted_snapshot_is_frozen_and_bound_to_the_verified_job(private):
    client, store, account_ciphertext = private
    scope = {"project_id": PID, "job_id": "c"*32, "kind": "section", "target": "intro"}
    reply = client.post("chapter-model-params", json=scope).json()
    assert set(reply) == {"config_ciphertext"}
    assert account_ciphertext != reply["config_ciphertext"] and PROFILE["api_key"] not in reply["config_ciphertext"]
    assert client.post("chapter-model-params", json={**scope, **reply}).status_code == 422
    context = {"owner_id": OWNER, "project_id": PID, "id": scope["job_id"], "kind": scope["kind"], "target": scope["target"],
               "payload": {"paid": True, "platform": False, "config": {"provider": "saved_byok"}, **reply}}
    store.reset_mock()
    assert broker.worker_model_config(store, context) == PROFILE
    for changed in ({"project_id": "b"*32}, {"owner_id": "other"}, {"id": "d"*32}, {"target": "other"},
                    {"kind": "plan"}, {"payload": {**context["payload"], "paid": False}},
                    {"payload": {**context["payload"], "config_ciphertext": account_ciphertext}}):
        with pytest.raises(HTTPException):
            broker.worker_model_config(store, {**context, **changed})
    assert not store.mock_calls


def test_figure_uses_its_scoped_snapshot_without_reading_an_account(private):
    client, store, _ = private
    scope = {"project_id": PID, "job_id": "e"*32, "kind": "figure", "target": "diagram"}
    sealed = client.post("chapter-model-params", json=scope).json()
    context = {"id": scope["job_id"], "owner_id": OWNER, "project_id": PID, "kind": "figure", "target": "diagram",
               "payload": {"config": {"provider": "saved_byok"}, "platform": False, "paid": True, **sealed}}
    store.reset_mock()
    assert broker.worker_model_config(store, context)["image_api_key"] == PROFILE["image_api_key"]
    assert not store.mock_calls
    change = {**PROFILE, "image_base_url": "https://other.example/v1", "image_api_key": ""}
    # A fresh profile cannot send a retained text key to a separate image provider.
    with pytest.raises(HTTPException):
        broker._merge(change, None)


def sdk_request():
    evidence = {"question": "放在哪里？", "sentences": [{"id": 1, "text": "放在书架旁。"}]}
    return {"messages": [{"role": "system", "content": broker.INSTRUCTION},
                         {"role": "user", "content": json.dumps(evidence)}], "model": "account-deepseek",
            "response_format": {"type": "json_object"}, "stream": False, "temperature": 0.0, "max_tokens": 1024}


@pytest.mark.parametrize("alter", [{"model": "other"}, {"base_url": "https://other.invalid"}, {"tools": []},
                                   {"stream": True}, {"max_tokens": 2048}, {"messages": [{"role": "system", "content": "任意提示词"}]}])
def test_inference_rejects_arbitrary_sdk_parameters_before_provider(private, monkeypatch, alter):
    client, _, _ = private
    wire = Mock()
    monkeypatch.setattr(broker, "safe_urlopen", wire)
    resp = client.post("material-deepseek-completion", json={"project_id": PID, "request": {**sdk_request(), **alter}})
    assert resp.status_code == 422 and PROFILE["api_key"] not in resp.text
    wire.assert_not_called()


@pytest.mark.skipif(not os.environ.get("STARDUST_TEST_CLOUD_JAR"), reason="requires offline JVM jar and cached PostgreSQL/PostgREST")
def test_jvm_sdk_private_engine_and_real_account_rows(monkeypatch):
    # chat_engine selects its cloud store at import time. Other tests may already
    # have imported the app in local mode, before the isolated credentials exist.
    monkeypatch.delitem(sys.modules, "app", raising=False)
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from scripts import cloud_tracks_fixture as db
    from test_direct_chat import ChatStack, chat_engine
    from proposal import cloud_business, supabase_http
    from test_spring_material_questions import seed_document

    with ExitStack() as resources:
        sock = resources.enter_context(socket.socket())
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        stack = ChatStack()
        with patch.object(db, "MIGRATIONS", list(dict.fromkeys([*db.MIGRATIONS, "encrypted_user_model_config"]))):
            stack.start(resources, engine_port=port, direct_env={"STARDUST_CREDENTIAL_BROKER": "true", "USER_CONFIG_ENCRYPTION_KEY": ""})
        # The decryption key exists only in the isolated Python engine environment.
        assert stack.env["USER_CONFIG_ENCRYPTION_KEY"]
        cert = ssl.create_default_context(cafile=stack.env["SSL_CERT_FILE"])
        local = resources.enter_context(httpx.Client(verify=cert, trust_env=False))
        monkeypatch.setattr(supabase_http, "_client", local)
        monkeypatch.setattr(cloud_business, "_client", resources.enter_context(httpx.Client(trust_env=False)))
        callbacks, _ = resources.enter_context(chat_engine(stack, sock, port))
        import app
        # In broker mode this fixture database capability belongs to the private engine.
        monkeypatch.setenv("WORKBENCH_BACKEND_SECRET", db.BACKEND)
        assert db.expect(stack.java("session", {}))["id"] == db.UID
        owner = {"Authorization": "Bearer " + db.OWNER}
        visitor = {"Authorization": "Bearer " + db.VISITOR}
        assert db.expect(db.http(port, "/internal/direct/account-model-status", {},
                                 {**owner, "X-Stardust-Engine": db.BUSINESS})) == {"config": None}
        calls = []
        def provider(req, **_):
            model_req = json.loads(req.data)
            evidence = json.loads(model_req["messages"][1]["content"])
            assert req.full_url == "https://api.deepseek.com/chat/completions"
            assert evidence == {"question": "纸箱放在哪里？", "sentences": [{"id": 1, "text": "纸箱放在书架旁。"}]}
            calls.append((req.get_header("Authorization"), model_req["model"]))
            return response({"model": "untrusted-name", "id": "provider-token",
                             "choices": [{"message": {"content": json.dumps({"answer": "书架旁", "coverage": "full", "ids": [1]})}}],
                             "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}})
        monkeypatch.setattr(broker, "safe_urlopen", provider)
        config_url = "/api/user/llm-config"
        for headers, key, pid, uid in ((owner, "alpha-fixture", PID, db.UID), (visitor, "beta-fixture", "b"*32, db.OTHER)):
            stack.sql(f"insert into projects(id,owner_id) values('{pid}','{uid}')")
            seed_document(stack, pid, uid, "纸箱放在书架旁。学生电话为测试号码。")
            assert db.expect(db.http(stack.port, config_url, headers=headers)) == {"config": None}
            assert db.expect(db.http(stack.port, config_url, {**PROFILE, "api_key": key}, headers)) == {"saved": True}
            assert db.expect(db.http(stack.port, config_url, {"provider": "openai_compatible", "api_key": "", "model": "deepseek-chat"}, headers)) == {"saved": True}
            status = db.expect(db.http(stack.port, config_url, headers=headers))["config"]
            assert status["deepseek_ready"] and "api_key" not in status and "image_api_key" not in status
        source = {"project_id": PID, "question": "纸箱放在哪里？", "sources": ["纸箱放在书架旁。"], "provider": "deepseek"}
        assert stack.java("engine/material-answer", source, token=db.VISITOR)[0] == 404
        assert db.http(stack.port, "/v1/engine/material-answer", source, owner)[0] == 403
        for headers, token, pid in ((owner, db.OWNER, PID), (visitor, db.VISITOR, "b"*32)):
            result = db.expect(stack.java("engine/material-answer", {**source, "project_id": pid}, token=token))
            assert result == {"model": "deepseek-chat", "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
                              "selection": {"coverage": "full", "quotes": [{"source": 1, "text": "纸箱放在书架旁。"}]}}
        assert calls == [("Bearer alpha-fixture", "deepseek-chat"), ("Bearer beta-fixture", "deepseek-chat")]
        stack.racing_project = None
        chat = {"message": "DeepSeek 材料问答：纸箱放在哪里？", "idempotency_key": "byok-material-turn"}
        chat_url = f"/api/projects/{PID}/chat"
        status_code, result = db.http(stack.port, chat_url, chat, owner)
        assert status_code == 200, (result, stack.diagnostics, callbacks)
        assert result["model"] == "deepseek-chat" and result["sources"][0]["text"] == "纸箱放在书架旁。"
        replay = db.expect(db.http(stack.port, chat_url, chat, owner))
        assert replay["replayed"] and replay["turn_id"] == result["turn_id"] and len(calls) == 3
        # Submit a real section under the original owner JWT; neither receipts nor worker claims expose the snapshot.
        stack.sql(f"""update projects set state_json='{{"skill_id":"challenge-cup","outline_confirmed":true}}',
                  outline_json='[{{"id":"intro","title":"介绍"}}]' where id='{PID}'""")
        revision = int(stack.sql(f"select material_revision from projects where id='{PID}'"))
        jobs = f"/api/projects/{PID}/material/jobs"
        submit = {"kind": "section", "target": "intro", "revision": revision, "idempotency_key": "c"*32,
                  "llm_config": db.expect(db.http(stack.port, config_url, headers=owner))["config"], "confirm_paid": True}
        assert db.http(stack.port, jobs, {**submit, "config_ciphertext": "forged"}, owner)[0] == 422
        job = db.expect(db.http(stack.port, jobs, submit, owner), 202)
        jid = job["id"]
        forged = {**submit, "llm_config": {**submit["llm_config"], "config_ciphertext": "forged"}}
        assert db.http(stack.port, jobs, forged, owner)[0] == 422
        assert db.expect(db.http(stack.port, jobs, submit, owner), 202)["id"] == jid
        detail = db.expect(db.http(stack.port, jobs + "/" + jid, headers=owner))
        assert all("payload" not in public and "ciphertext" not in json.dumps(public) for public in (job, detail))
        assert stack.sql(f"select payload->>'platform' from material_jobs where id='{jid}'") == "false"
        raw_status, raw_rows = db.http(stack.restport, f"/material_jobs?id=eq.{jid}&select=payload", headers=owner)
        assert raw_status in (401, 403) or (raw_status == 200 and raw_rows == [])
        claimed = db.expect(stack.java("worker/claim", {}, token=db.WORKER))
        assert claimed["id"] == jid and not {"config", "config_ciphertext"}.intersection(claimed["payload"])
        creds = {"id": jid, "lease": claimed["lease"]}
        assert stack.java("worker/context", {**creds, "lease": "0"*32}, token=db.WORKER, service=db.BUSINESS)[0] >= 400
        context = db.expect(stack.java("worker/context", creds, token=db.WORKER, service=db.BUSINESS))
        assert not app.store.service_role_key
        assert db.expect(db.http(stack.port, config_url, headers=owner, method="DELETE")) == {"deleted": True}
        assert db.expect(db.http(stack.port, config_url, headers=owner)) == {"config": None}
        assert stack.java("engine/material-answer", source)[0] == 422
        assert len(calls) == 3
        assert broker.worker_model_config(app.store, context)["api_key"] == "alpha-fixture"
        # The authenticated worker uses the sealed configuration after the account setting has been deleted.
        req = {"job_id": jid, "lease": claimed["lease"], "request_body": {
            "model": "ignored", "messages": [{"role": "user", "content": "生成已确认章节"}]}}
        worker_wire = []
        def chapter_provider(outgoing, **_):
            assert outgoing.full_url == "https://api.deepseek.com/v1/chat/completions"
            assert json.loads(outgoing.data)["model"] == "deepseek-chat"
            worker_wire.append(outgoing.get_header("Authorization"))
            return response({"choices": [{"message": {"content": "章节正文"}}]})
        monkeypatch.setattr(app, "safe_urlopen", chapter_provider)
        internal = "/api/material/internal/model"
        assert db.http(port, internal, req, owner)[0] in (401, 403)
        worker = {"Authorization": "Bearer " + db.WORKER}
        assert db.http(port, internal, {**req, "lease": "0"*32}, worker)[0] in (401, 403)
        assert not worker_wire
        assert db.expect(db.http(port, internal, req, worker)) == {"choices": [{"message": {"content": "章节正文"}}]}
        assert worker_wire == ["Bearer alpha-fixture"]
        assert stack.sql(f"select jsonb_array_length(calls) from material_jobs where id='{jid}'") == "1"
        assert stack.sql("select count(*) from workbench_usage_events") == "0"
        assert stack.sql(f"select count(*) from token_usages where project_id='{PID}' and key_fingerprint='user-provided'") == "1"
        db.expect(stack.java("worker/finish", {**creds, "status": "completed", "result": {"content": "章节正文"}},
                             token=db.WORKER))
        assert stack.sql(f"select payload ? 'config_ciphertext' from material_jobs where id='{jid}'") == "f"
        assert db.http(port, internal, req, worker)[0] in (401, 403)
        assert len(worker_wire) == 1


def test_signed_in_engine_resolves_masked_profile_for_existing_model_operations(monkeypatch):
    import app as workbench

    saved = {"provider": "openai_compatible", "model": "deepseek-v4-flash",
             "base_url": "https://api.deepseek.com", "api_key": "synthetic-test-key"}
    settings = {k: v for k, v in saved.items() if k != "api_key"}
    monkeypatch.setenv("STARDUST_ENGINE_ONLY", "true")
    monkeypatch.setenv("STARDUST_CREDENTIAL_BROKER", "true")
    monkeypatch.setattr(workbench.store, "get_model_config", lambda: saved.copy(), raising=False)
    identity = workbench.request_identity.set({"user_id": "alice", "access_token": "fixture"})
    try:
        model = workbench._agent_for_config(workbench.LLMConfigInput(**settings))
        assert (model.base_url, model.api_key) == (saved["base_url"], saved["api_key"])
        for change in ({"base_url": "https://example.org"}, {"model": "another-model"}):
            with pytest.raises(workbench.HTTPException) as error:
                workbench._agent_for_config(workbench.LLMConfigInput(**{**settings, **change}))
            assert error.value.status_code == 422
    finally:
        workbench.request_identity.reset(identity)
    with pytest.raises(workbench.HTTPException) as error:
        workbench._agent_for_config(workbench.LLMConfigInput(**settings))
    assert error.value.status_code == 422
