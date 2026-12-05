"""The direct engine accepts scoped inference and rejects the former business surface."""
import pytest
from starlette.requests import Request

from proposal.direct_engine import authorize
from proposal.material_release_gate import gate_cloud_material_api
from proposal.supabase_store import SupabaseStore

SECRET = "private-service-fixture".ljust(64, "x")
PROJECT = "a" * 32


def request(path, method="POST", secret=SECRET):
    return Request({"type": "http", "method": method, "path": path, "scheme": "http", "query_string": b"",
                    "server": ("127.0.0.1", 8000), "headers": [(b"x-stardust-engine", secret.encode())]})


@pytest.fixture
def isolated(monkeypatch):
    for key, val in {"STARDUST_ENGINE_ONLY": "true", "STARDUST_BUSINESS_URL": "http://127.0.0.1:8090",
                     "STARDUST_BUSINESS_SECRET": SECRET, "SUPABASE_URL": "https://fixture.invalid",
                     "SUPABASE_PUBLISHABLE_KEY": "fixture", "MATERIAL_HARDENED_READY": "true"}.items():
        monkeypatch.setenv(key, val)
    monkeypatch.delenv("MATERIAL_SUBMIT_SECRET", raising=False)
    return monkeypatch


def test_retired_routes_stay_closed_even_with_service_identity(isolated):
    for path, method in [("/api/projects", "GET"), ("/api/user/balance", "GET"),
                         (f"/api/projects/{PROJECT}/material/jobs", "POST"), ("/api/pay/redeem", "POST"),
                         (f"/api/projects/{PROJECT}/chat", "POST"), ("/api/route", "POST"),
                         ("/api/reviews/internal/tick", "POST"),
                         ("/api/models/preset", "GET"), ("/api/model-config/test", "POST"),
                         (f"/internal/direct/ai/projects/{PROJECT}/skill", "POST"),
                         ("/internal/direct/ai/projects/invalid/chat", "POST"),
                         ("/internal/direct/ai/route", "GET")]:
        assert authorize(request(path, method)).status_code == 404
    for path in [f"/internal/direct/ai/projects/{PROJECT}/chat", "/internal/direct/ai/route",
                 "/internal/direct/draft-analysis", "/internal/direct/review-tick"]:
        assert authorize(request(path)) is None
        assert authorize(request(path, secret="")).status_code == 403
    assert gate_cloud_material_api(True)
    isolated.delenv("STARDUST_BUSINESS_URL")
    assert authorize(request("/api/material/internal/model")).status_code == 503


def test_legacy_service_cannot_expose_direct_only_operations(monkeypatch):
    monkeypatch.delenv("STARDUST_ENGINE_ONLY", raising=False)
    assert authorize(request("/internal/direct/material-context")).status_code == 404
    assert authorize(request(f"/internal/direct/ai/projects/{PROJECT}/chat")).status_code == 404
    assert authorize(request("/api/projects", "GET")) is None
    assert authorize(request("/api/reviews/internal/tick", secret="")) is None
    assert authorize(request("/internal/direct/review-tick")).status_code == 404


def test_engine_cannot_mutate_business_tables_or_wallets(isolated):
    store = object.__new__(SupabaseStore)
    with pytest.raises(PermissionError):
        store._rest("projects", "PATCH", payload={"title": "change"})
    with pytest.raises(PermissionError):
        store._rest("rpc/material_patch", "POST", payload={})
    with pytest.raises(PermissionError):
        store._service_rpc("workbench_settle_usage", {})


@pytest.mark.parametrize("revision", [None, -1, False, "0"])
def test_engine_cannot_supply_unversioned_project_changes(isolated, revision):
    from proposal.materials import MaterialConflict
    store = object.__new__(SupabaseStore)
    with pytest.raises(MaterialConflict):
        store.update_project(PROJECT, state={"skill_id": "test"}, expected_revision=revision)


def test_ai_aliases_share_only_named_standalone_handlers(isolated):
    import app
    from fastapi.routing import APIRoute
    from proposal.direct_engine import ai_policy_path

    routes = {(method, route.path): route.endpoint for route in app.app.routes
              if isinstance(route, APIRoute) for method in route.methods}
    aliases = [(method, path) for method, path in routes if path.startswith("/internal/direct/ai/")]
    assert len(aliases) == 17
    for method, path in aliases:
        source = ai_policy_path(method, path.replace("{project_id}", PROJECT))
        assert routes[method, path] is routes[method, source.replace(PROJECT, "{project_id}")]
        assert authorize(request(source, method)).status_code == 404
        assert authorize(request(path.replace("{project_id}", PROJECT), method, secret="")).status_code == 403


@pytest.mark.parametrize("header_project,enabled", [(PROJECT, True), ("b" * 32, False)])
def test_private_chat_rag_scope_is_bound_to_the_route(isolated, header_project, enabled):
    import asyncio
    import app
    from starlette.responses import Response
    from proposal.private_embeddings import private_embedding_consent, private_embedding_project

    req = request(f"/internal/direct/ai/projects/{PROJECT}/chat")
    req.scope["headers"].extend([(b"x-private-rag-consent", b"cloudflare-bge-m3-v1"),
                                 (b"x-private-rag-project", header_project.encode())])
    async def capture(request, _next):
        assert request.state.policy_path == f"/api/projects/{PROJECT}/chat"
        assert private_embedding_consent.get() is enabled
        assert private_embedding_project.get() == (PROJECT if enabled else "")
        return Response()
    isolated.setattr(app, "CLOUD_MODE", True)
    isolated.setattr(app, "_require_supabase_session", capture)
    assert asyncio.run(app.require_supabase_session(req, None)).status_code == 200


def test_worker_sends_lease_to_configured_local_engine(isolated):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from material_worker import CloudQueue

    received = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((self.path, self.headers["Authorization"],
                             json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Receiver) as http:
        isolated.setenv("STARDUST_AI_ENGINE_URL", f"http://127.0.0.1:{http.server_port}")
        isolated.setenv("MATERIAL_WORKER_SECRET", "worker-fixture")
        queue = CloudQueue()
        thread = threading.Thread(target=http.handle_request, daemon=True)
        thread.start()
        job = {"id": "a" * 32, "lease": "b" * 32, "payload": {"direct_workbench": True}}
        url = "/api/material/internal/model"
        assert queue._internal_request(url, job, {"model": "fixture"}, timeout=2).status_code == 200
        thread.join(2)
        assert received == [(url, "Bearer worker-fixture", {"job_id": job["id"], "lease": job["lease"], "model": "fixture"})]
        isolated.delenv("STARDUST_BUSINESS_URL")
        with pytest.raises(ValueError):
            CloudQueue()


@pytest.mark.parametrize("callback", ["model", "image", "settle"])
@pytest.mark.parametrize("engine", [None, "https://agent.stardust.website", "https://STARDUST-AGENT.vercel.app.",
                                    "http://engine.invalid", "https://engine.invalid/subpath"])
def test_direct_worker_rejects_invalid_origin_before_transport(isolated, callback, engine):
    import httpx
    from material_worker import CloudQueue

    isolated.setenv("MATERIAL_WORKER_SECRET", "worker-fixture")
    isolated.setenv("MATERIAL_API_URL", "https://agent.stardust.website")
    isolated.delenv("STARDUST_AI_ENGINE_URL", raising=False)
    if engine is not None:
        isolated.setenv("STARDUST_AI_ENGINE_URL", engine)
    isolated.setattr(httpx, "Client", lambda *a, **kw: pytest.fail("opened an HTTP client"))
    queue = CloudQueue()
    job = {"id": PROJECT, "lease": "b" * 32, "payload": {"direct_workbench": True}}
    with pytest.raises(ValueError):
        queue._internal_request("/api/material/internal/" + callback, job, {"fixture": "private"}, timeout=1)


def test_direct_worker_rejects_job_before_preparing_inputs(isolated, tmp_path):
    from material_worker import execute

    isolated.delenv("STARDUST_AI_ENGINE_URL", raising=False)
    with pytest.raises(ValueError, match="私有引擎"):
        execute({"payload": {"direct_workbench": True}}, tmp_path, lambda *a, **kw: pytest.fail("checkpoint"))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("runtime", [None, "spring-boot"])
def test_unmarked_worker_keeps_legacy_relay(isolated, runtime):
    import httpx
    from material_worker import CloudQueue

    isolated.delenv("STARDUST_AI_ENGINE_URL", raising=False)
    isolated.delenv("MATERIAL_API_URL", raising=False)
    isolated.setenv("MATERIAL_WORKER_SECRET", "worker-fixture")
    job = {"id": PROJECT, "lease": "b" * 32, "payload": {"business_runtime": runtime} if runtime else {}}
    requests = []

    def sent(client, request, **kwargs):
        requests.append((str(request.url), request.headers["Authorization"], client.follow_redirects))
        return httpx.Response(200, request=request)

    isolated.setattr(httpx.Client, "send", sent)
    queue = CloudQueue()
    queue._internal_request("/api/material/internal/model", job, {"fixture": "synthetic"}, timeout=1)
    assert requests == [("https://agent.stardust.website/api/material/internal/model", "Bearer worker-fixture", False)]
