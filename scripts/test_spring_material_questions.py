"""Exercise Spring AI material questions with an isolated database, private engine and two real JWTs.

Default: deterministic loopback Ollama protocol fixture. --model uses an installed local model.
"""
import argparse
import json
import socket
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request

from test_direct_chat import ChatStack, chat_engine
from scripts.cloud_tracks_fixture import OTHER, OWNER, UID, VISITOR, expect, http


QUESTION = "纸箱放在哪里？"
PASSAGE = "纸箱放在书架旁。"


@contextmanager
def ollama_fixture():
    requests = []

    app = FastAPI()

    @app.post("/api/chat")
    async def choose(request: Request):
        payload = await request.json()
        requests.append(payload)
        valid = (not request.headers.get("Authorization") and not payload.get("stream")
                 and payload["format"]["type"] == "object"
                 and json.loads(payload["messages"][-1]["content"])["sentences"] == [{"id": 1, "text": PASSAGE}])
        if not valid:
            raise HTTPException(400, "Unexpected model input")
        question = json.loads(payload["messages"][-1]["content"])["question"]
        if question == "再确认一下，纸箱放在哪里？":
            raise HTTPException(503, "Fixture model unavailable")
        choice = ({"answer": "书架旁", "coverage": "full", "ids": [1]} if question == QUESTION
                  else {"answer": "", "coverage": "none", "ids": []})
        return {"model": payload["model"], "created_at": "2025-01-01T00:00:00Z", "done": True,
                "message": {"role": "assistant", "content": json.dumps(choice)}, "done_reason": "stop"}

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, http="h11", access_log=False, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.02)
            assert server.started
            yield sock.getsockname()[1], requests
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive()


def seed_document(stack, pid, uid, passage):
    did = uuid.uuid4().hex
    stack.sql(f"""
        insert into documents(id,project_id,original_name,storage_path,kind,content_type,confirmed,
                              confirmation_origin,extracted_text,extraction_status)
        values('{did}','{pid}','物品.txt','{uid}/{pid}/{did}.txt','source','text/plain',true,'user','{passage}','ready');
        insert into chunks(id,project_id,document_id,source_name,source_ref,content)
        values('{uuid.uuid4().hex}','{pid}','{did}','物品.txt','段落 1','{passage}')""")
    return did


def exercise(stack, model, requests, callbacks):
    from proposal.material_questions import LOCAL_PREFIX, NO_EVIDENCE

    def project(token):
        return expect(http(stack.port, "/api/projects", {"title": "物品记录", "skill_id": "innovation-research"},
                           {"Authorization": "Bearer " + token}))["id"]

    def ledger():
        return stack.sql("""select balance_micro_cny,free_chat_count from workbench_credit_wallets order by user_id;
                         select count(*) from workbench_usage_events; select count(*) from workbench_credit_transactions;
                         select count(*) from token_usages""")

    pid = project(OWNER)
    other_pid = project(VISITOR)
    seed_document(stack, other_pid, OTHER, "纸箱放在其他账号的车库。")
    url = f"/api/projects/{pid}/chat"
    auth = {"Authorization": "Bearer " + OWNER}
    stack.sql(f"select workbench_grant_payment_credits('{UID}','spring-qa-test',100000)")
    before = ledger()
    assert expect(http(stack.port, "/api/config"))["spring_material_qa"] is True
    with httpx.Client(base_url=f"http://127.0.0.1:{stack.port}", headers=auth, trust_env=False, timeout=90) as web:
        body = {"message": LOCAL_PREFIX + QUESTION, "idempotency_key": "local-answer"}
        assert web.post("/v1/engine/material-answer", json={}).status_code == 403
        assert web.post(url, json=body, headers={"Authorization": "Bearer " + VISITOR}).status_code in (403, 404)
        blank_reply = web.post(url, json={**body, "idempotency_key": "empty-project"})
        assert blank_reply.status_code == 200, (blank_reply.text, callbacks, stack.diagnostics)
        blank = blank_reply.json()
        assert (blank["message"], blank["sources"], blank["model"]) == (NO_EVIDENCE, [], "evidence-only"), blank
        assert all(path != "/v1/engine/material-answer" for path, _ in callbacks)
        did = seed_document(stack, pid, UID, PASSAGE)
        reply = web.post(url, json=body)
        assert reply.status_code == 200, (reply.text, callbacks, stack.diagnostics)
        answer = reply.json()
        assert answer["sources"] == [{"document_id": did, "source_name": "物品.txt",
                                      "source_ref": "段落 1", "text": PASSAGE}], answer
        assert answer["model"] == model and PASSAGE in answer["message"] and "物品.txt · 段落 1" in answer["message"]
        stream = web.post(url, json={**body, "stream": True}).raise_for_status()
        assert stream.headers["Content-Type"].startswith("text/event-stream")
        events = [json.loads(line[6:]) for line in stream.iter_lines() if line.startswith("data: ")]
        last = events[-1]
        assert last["type"] == "done" and last["replayed"] and last["turn_id"] == answer["turn_id"]
        assert last["sources"] == answer["sources"] and last["message"] == answer["message"]
        assert "".join(e["text"] for e in events if e["type"] == "delta") == answer["message"]
        assert callbacks.count(("/v1/engine/material-answer", 200)) == 1
        assert requests is None or len(requests) == 1
        missing = web.post(url, json={"message": LOCAL_PREFIX + "纸箱的采购金额是多少？",
                                     "idempotency_key": "no-price"}).raise_for_status().json()
        assert missing["sources"] == [] and missing["message"] == NO_EVIDENCE, missing
        if requests is not None:
            interrupted = {"message": LOCAL_PREFIX + "再确认一下，纸箱放在哪里？", "idempotency_key": "model-unavailable"}
            failure = web.post(url, json=interrupted)
            assert failure.status_code == 503 and "本地材料模型" in failure.json()["detail"]
            attempts = len(requests)
            assert web.post(url, json=interrupted).status_code == 409 and len(requests) == attempts
        assert ledger() == before
        print(f"PASS {model} | {QUESTION} | {answer['message']} | 隔离、无依据、SSE 重放、额度核对通过", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", help="already installed local Ollama model on 127.0.0.1:11434")
    args = parser.parse_args()
    with ExitStack() as resources:
        if args.model:
            port, requests, name = 11434, None, args.model
            info = expect(http(port, "/api/show", {"model": name}))
            if info.get("remote_model") or info.get("remote_host") or not info.get("details", {}).get("parameter_size"):
                parser.error("a downloaded local model is required")
        else:
            port, requests = resources.enter_context(ollama_fixture())
            name = "fixture-material"
        sock = resources.enter_context(socket.socket())
        sock.bind(("127.0.0.1", 0))
        stack = ChatStack()
        stack.start(resources, engine_port=sock.getsockname()[1], direct_env={
            "STARDUST_MATERIAL_QA_MODEL": name, "STARDUST_MATERIAL_QA_OLLAMA_PORT": str(port)})
        callbacks, _ = resources.enter_context(chat_engine(stack, sock, port))
        exercise(stack, name, requests, callbacks)


if __name__ == "__main__":
    main()
