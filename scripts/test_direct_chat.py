"""Offline chat acceptance using a browser, Spring, Uvicorn and migrated PostgreSQL/PostgREST.

Build cloud-business with Maven, put its JDK on PATH, cache the Docker images
from cloud_tracks_fixture and install Playwright Chromium (or set CHROME_BIN).
Run python scripts/test_direct_chat.py from the project environment.
"""
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
from collections import Counter
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import uvicorn
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "server"), str(ROOT)]
from scripts.cloud_tracks_fixture import BUSINESS, OTHER, OWNER, UID, VISITOR, RegisteredUserStack, http

MESSAGE = "我要准备三下乡社会调查立项书。我的学校是星辰大学。请帮我想一个适合观察校园植物的研究问题。"
ANSWER = "可以记录不同光照条件下同种植物的叶片变化。"
KEY = "browser-chat-retry"


class ChatStack(RegisteredUserStack):
    def schema(self):
        super().schema()
        assert self.sql("select to_regprocedure('public.append_project_message(text,text,text)') is not null") == "t"


@contextmanager
def model_provider(cert):
    calls = Counter()

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls[self.path] += 1
            if self.path == "/relay/chat/completions" and request["model"] == "deepseek-v4-flash":
                status, result = 429, {"error": "fixture rate limit"}
            elif self.path == "/official/chat/completions" and request["model"] == "deepseek-flash":
                status, result = 200, {
                    "id": f"fixture-{calls[self.path]}", "model": "deepseek-flash", "created": 1736006400,
                    "choices": [{"message": {"role": "assistant", "content": ANSWER}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13,
                              "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 10},
                }
            else:
                status, result = 400, {"error": "unexpected model request"}
            data = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as host:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, cert.with_name("key.pem"))
        host.socket = tls.wrap_socket(host.socket, server_side=True)
        thread = threading.Thread(target=host.serve_forever, daemon=True)
        thread.start()
        try:
            yield host.server_port, calls
        finally:
            host.shutdown()
            thread.join()


@contextmanager
def chat_engine(stack, sock, model_port):
    origin = f"https://127.0.0.1:{model_port}"
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR", "DOCKER_CONTEXT", "DOCKER_HOST") if k in os.environ}
    env.update(stack.env)
    env.update(STARDUST_ENGINE_ONLY="true", WORKBENCH_MODEL_BUNDLE_READY="true", WORKBENCH_MODEL_BUNDLE_PAUSED="false",
               WOPALLY_MODEL_BASE_URL=origin + "/relay", WOPALLY_WORKBENCH_API_KEY="fixture-relay",
               DEEPSEEK_REVIEW_FALLBACK_KEY="fixture-official", WOPALLY_SERVICE_ACCESS_TOKEN="fixture",
               WORKBENCH_BACKEND_SECRET="unusable-outside-jvm-fixture-secret", NO_PROXY="*")
    ports = {stack.port, stack.restport, sock.getsockname()[1], model_port,
             urlsplit(stack.storage).port, urlsplit(stack.env["MATERIAL_API_URL"]).port}
    resolve = socket.getaddrinfo
    connect = socket.socket.connect
    blocked = []

    def check(host, port):
        if host != "127.0.0.1" or int(port) not in ports:
            blocked.append((host, port))
            raise OSError("Off-fixture destination blocked")

    def local_dns(host, port, *args, **kwargs):
        check(host, port)
        return resolve(host, port, *args, **kwargs)

    def local_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            check(*address[:2])
        return connect(sock, address)

    with patch.dict(os.environ, env, clear=True), patch.object(socket, "getaddrinfo", local_dns), \
            patch.object(socket.socket, "connect", local_connect):
        import app
        from proposal import cloud_business, deepseek_fallback

        official_request = deepseek_fallback.official_request

        def model_request(body, key):
            req = official_request(body, key)
            req.full_url = origin + "/official/chat/completions"
            return req

        callbacks = []
        chats = []

        def observe(result):
            callbacks.append((result.request.url.path, result.status_code))
            if result.request.url.path == "/v1/projects/update" and result.status_code == 200:
                result.read()
                expected = json.loads(result.request.content)["expected_revision"]
                assert result.json()["project"]["material_revision"] == expected + 1

        def competing_edit(req):
            if req.url.path != "/v1/projects/update":
                return
            from proposal.private_embeddings import private_embedding_consent, private_embedding_project
            command = json.loads(req.content)
            pid, revision = command["project_id"], command["expected_revision"]
            assert type(revision) is int
            assert private_embedding_consent.get() and private_embedding_project.get() == pid
            if pid == stack.racing_project:
                # Commit a real owner edit after the chat's read, before its Java CAS.
                stack.racing_project = None
                status, _ = http(stack.port, "/api/projects/" + pid, {"title": "并发编辑", "expected_revision": revision},
                                 {"Authorization": "Bearer " + OWNER}, method="PATCH")
                assert status == 200

        async def observed(scope, receive, send):
            if scope["type"] == "http" and scope["path"].endswith("/chat"):
                headers = dict(scope["headers"])
                subjects = {("Bearer " + OWNER).encode(): UID, ("Bearer " + VISITOR).encode(): OTHER}
                chats.append((scope["path"], headers.get(b"x-stardust-engine") == BUSINESS.encode(),
                              subjects.get(headers.get(b"authorization"))))
            await app.app(scope, receive, send)

        cloud_business._client.event_hooks["request"].append(competing_edit)
        cloud_business._client.event_hooks["response"].append(observe)
        server = uvicorn.Server(uvicorn.Config(observed, http="h11", lifespan="on", access_log=False,
                                               log_level="warning"))
        with patch.object(deepseek_fallback, "official_request", model_request):
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                for _ in range(160):
                    if server.started:
                        break
                    if not thread.is_alive():
                        raise RuntimeError("Python engine startup failed")
                    time.sleep(.05)
                assert server.started
                yield callbacks, chats
                assert not blocked, blocked
            finally:
                server.should_exit = True
                thread.join(10)
                cloud_business._client.event_hooks["request"].remove(competing_edit)
                cloud_business._client.event_hooks["response"].remove(observe)
                assert not thread.is_alive()


class BrowserSession:
    def __init__(self, browser, origin, token):
        context = browser.new_context(service_workers="block")
        context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
        self.page = context.new_page()
        self.page.goto(origin + "/health")
        self.token = token

    def fetch(self, path, body=None, *, status=200, sse=False):
        code, media, raw = self.page.evaluate("""async ({path, body, token, sse}) => {
            const headers = {Accept: sse === true ? 'text/event-stream' : 'application/json'};
            if (token) headers.Authorization = 'Bearer ' + token;
            if (path.endsWith('/chat')) {
                headers['X-Private-Rag-Consent'] = 'cloudflare-bge-m3-v1';
                headers['X-Private-Rag-Project'] = path.split('/')[3];
            }
            if (body) headers['Content-Type'] = 'application/json';
            const res = await fetch(path + (sse === 'query' ? '?stream=true' : ''), {method: body ? 'POST' : 'GET', headers,
                body: body ? JSON.stringify(body) : undefined, redirect: 'error'});
            return [res.status, res.headers.get('content-type') || '', await res.text()];
        }""", {"path": path, "body": body, "token": self.token, "sse": sse})
        assert code == status, (path, code, raw[:260])
        if sse and code == 200:
            assert media.startswith("text/event-stream"), media
            events = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ")]
            assert events and events[-1].get("type") == "done", events
            assert "".join(e["text"] for e in events if e["type"] == "delta") == ANSWER
            return events[-1]
        return json.loads(raw)


def exercise(stack, owner, other, calls, callbacks, chats):
    ids = []
    for client, uid in ((owner, UID), (other, OTHER)):
        stack.sql(f"select workbench_grant_payment_credits('{uid}','chat-fixture-{uid}',500000)")
        if uid == UID:
            project = client.fetch("/api/projects/conversation", {})
        else:
            project = client.fetch("/api/projects", {"title": "聊天验收", "skill_id": "innovation-research"})
        ids.append(project["id"])
    payload = {"message": MESSAGE, "idempotency_key": KEY, "llm_config": {"provider": "preset"}}
    stack.racing_project = ids[0]
    base = "/api/projects/" + ids[0]
    original_revision = owner.fetch(base)["material_revision"]
    owner.fetch(base + "/chat", payload, status=409)
    current = owner.fetch(base)
    assert current["material_revision"] == original_revision + 1 and current["title"] == "并发编辑"
    assert current["state"]["skill_id"] == "" and not current["school"]
    assert not calls and not owner.fetch(base + "/chat-runs")["runs"]
    assert stack.java("projects/update", {"project_id": ids[0], "fields": {"title": "无版本"}})[0] == 400
    turns = []
    for client, pid, uid in zip((owner, other), ids, (UID, OTHER)):
        base = "/api/projects/" + pid
        reply = client.fetch(base + "/chat", payload, sse=uid == OTHER)
        turn = reply["turn_id"]
        assert re.fullmatch("[a-f0-9]{32}", turn) and reply["message"] == ANSWER and not reply.get("replayed"), reply
        turns.append(turn)
        history = client.fetch(base + "/chat-runs")["runs"]
        assert [(row["id"],row["status"]) for row in history] == [(turn, "completed")]
        detail = client.fetch(base + "/chat-runs/" + turn)
        assert detail == {"id": turn, "status": "completed", "message": MESSAGE, "answer": ANSWER}, detail
        before = calls.copy()
        current = client.fetch(base)
        assert current["state"]["skill_id"] == ("social-survey" if uid == UID else "innovation-research")
        assert current["school"] == "星辰大学"
        if uid == UID:
            # Journal open/complete also touch the project after the setup CAS.
            assert current["title"] == "并发编辑" and current["material_revision"] >= original_revision + 2
        replay = client.fetch(base + "/chat", payload, sse="query")
        assert replay["replayed"] and replay["turn_id"] == turn and replay["message"] == ANSWER
        resumed = client.fetch(base + "/chat", {**payload, "idempotency_key": None, "resume_turn_id": turn})
        assert resumed["replayed"] and resumed["turn_id"] == turn
        client.fetch(base + "/chat", {**payload, "message": "不同内容"}, status=409)
        assert calls == before
        assert client.fetch(base)["material_revision"] == current["material_revision"]
        messages = stack.sql(f"""select role,count(*) from messages where project_id='{pid}'
                                 and content in ('{MESSAGE}','{ANSWER}') group by role order by role""")
        assert messages.splitlines() == ["assistant|1", "user|1"], messages
        operations = stack.sql(f"""select kind,status from agent_private.operations where turn_id='{turn}'
                                   order by idx""")
        assert operations.splitlines() == ["trial|completed", "model|completed"], operations
        assert stack.sql(f"select count(*) from agent_private.turns where project_id='{pid}' and owner_id='{uid}'") == "1"
        receipt = stack.sql(f"""select d.actual_micro_cny,e.status from billing_private.direct_receipts d
                                join workbench_usage_events e using(request_id) where e.user_id='{uid}'
                                and d.actual_micro_cny=e.actual_micro_cny and d.provider_id=e.provider_request_id""")
        assert receipt == "44|settled", receipt
        assert stack.sql(f"""select balance_micro_cny,total_spent_micro_cny from workbench_credit_wallets
                             where user_id='{uid}'""") == "499956|44"
    assert turns[0] != turns[1]
    owner.fetch("/v1/engine/receipt", {}, status=403)
    owner.fetch("/v1/engine/journal/recent", {"project_id": ids[0]}, status=403)
    before = len(chats)
    other.fetch(f"/api/projects/{ids[0]}/chat", payload, status=404)
    other.fetch(f"/api/projects/{ids[0]}/chat-runs", status=404)
    other.fetch(f"/api/projects/{ids[0]}/chat-runs/{turns[0]}", status=404)
    other.fetch(f"/api/projects/{ids[1]}/chat-runs/{turns[0]}", status=404)
    assert before == len(chats)
    other.fetch(f"/api/projects/{ids[1]}/chat", {**payload, "resume_turn_id": turns[0]}, status=409)
    assert calls == {"/relay/chat/completions": 2, "/official/chat/completions": 2}, calls
    expected = {f"/internal/direct/ai/projects/{pid}/chat": uid for pid, uid in zip(ids, (UID, OTHER))}
    assert {path for path, _, _ in chats} == expected.keys()
    assert all(secret and subject == expected[path] for path, secret, subject in chats)
    successes = Counter(path for path, status in callbacks if status == 200)
    assert callbacks.count(("/v1/projects/update", 409)) == 1
    for path in ("/v1/engine/journal/open_v2", "/v1/engine/journal/complete", "/v1/engine/receipt",
                 "/v1/accounts/meter/switch", "/v1/accounts/meter/settle", "/v1/engine/token-usage", "/v1/projects/update"):
        assert successes[path] == 2, (path, successes)


def main():
    chrome = os.getenv("CHROME_BIN")
    with ExitStack() as resources:
        sock = resources.enter_context(socket.socket())
        sock.bind(("127.0.0.1", 0))
        stack = ChatStack()
        stack.start(resources, engine_port=sock.getsockname()[1])
        provider_port, calls = resources.enter_context(model_provider(Path(stack.env["SSL_CERT_FILE"])))
        playwright = resources.enter_context(sync_playwright())
        browser = playwright.chromium.launch(executable_path=chrome, args=["--disable-background-networking",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1", "--proxy-server=http://127.0.0.1:9"])
        resources.callback(browser.close)
        origin = f"http://127.0.0.1:{stack.port}"
        owner, other = (BrowserSession(browser, origin, token) for token in (OWNER, VISITOR))
        invalid = BrowserSession(browser, origin, "invalid.fixture.jwt")
        invalid.fetch("/api/projects", status=401)
        callbacks, chats = resources.enter_context(chat_engine(stack, sock, provider_port))
        try:
            public = BrowserSession(browser, origin, None)
            assert public.fetch("/api/route", {"query": "我要准备三下乡社会调查立项书"})["selected"]["id"] == "social-survey"
            public.fetch("/api/model-config/test", {"provider": "preset"}, status=401)
            exercise(stack, owner, other, calls, callbacks, chats)
            engine_port = sock.getsockname()[1]
            pid = "a" * 32
            headers = {"X-Stardust-Engine": BUSINESS, "Authorization": "Bearer " + OWNER}
            for old in (f"/api/projects/{pid}/chat", "/api/route", "/api/model-config/test", "/api/reviews/internal/tick"):
                assert http(engine_port, old, {}, headers)[0] == 404
            assert http(engine_port, "/api/reviews/internal/tick", {})[0] == 403
            assert http(engine_port, "/internal/direct/review-tick", {})[0] == 403
            assert http(engine_port, f"/internal/direct/ai/projects/{pid}/chat", {}, {"X-Stardust-Engine": BUSINESS})[0] == 401
            assert http(engine_port, "/internal/direct/ai/route", {"query": MESSAGE})[0] == 403
        except Exception:
            print("Service callback statuses:", callbacks, "DB diagnostics:", stack.diagnostics, file=sys.stderr)
            raise
    print("PASS private AI routes, public classifier, scoped RAG, Java setup CAS, JSON/SSE, receipts, replay and isolation")


if __name__ == "__main__":
    main()
