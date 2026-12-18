"""Verify the actual CH sockets. Only disposable Unix listeners, no public network."""
import json
import socket
import socketserver
import sys
import tempfile
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
import material_worker
from proposal import cloud_business as business


@contextmanager
def receiver(code=200):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            item = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, self.headers["Authorization"],
                             self.headers.get("X-Stardust-Business"), item))
            self.send_response(code)
            if code == 307:
                self.send_header("Location", "/v1/unexpected")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        path = str(Path(tmp) / "test.sock")
        with socketserver.UnixStreamServer(path, Handler) as srv:
            thread = threading.Thread(target=srv.serve_forever, args=(.01,), daemon=True)
            thread.start()
            try:
                yield path, received
            finally:
                srv.shutdown()
                thread.join(1)


@pytest.fixture
def worker(monkeypatch):
    for key, value in {
        "STARDUST_CH_ENGINE": "1", "STARDUST_CH_QUEUE": "1",
        "STARDUST_BUSINESS_URL": "http://127.0.0.1:18092",
        "STARDUST_AI_ENGINE_URL": "http://127.0.0.1:18100",
        "MATERIAL_WORKER_SECRET": "qa-worker", "SUPABASE_URL": "https://test.invalid",
        "SUPABASE_PUBLISHABLE_KEY": "fixture", "HTTP_PROXY": "http://test.invalid",
    }.items():
        monkeypatch.setenv(key, value)
    return material_worker.CloudQueue(), {"id": "a"*32, "lease": "b"*32, "payload": {"direct_workbench": True}}


@pytest.mark.parametrize("op", ["model", "image", "settle"])
def test_ch_leased_worker_socket(monkeypatch, worker, op):
    queue, job = worker
    path = "/api/material/internal/" + op
    with receiver() as (uds, received):
        monkeypatch.setattr(material_worker, "_CH_ENGINE_SOCKET", uds)
        assert queue._internal_request(path, job, {}, timeout=1).status_code == 200
        assert received == [(path, "Bearer qa-worker", None, {"job_id": job["id"], "lease": job["lease"]})]
    with pytest.raises(httpx.ConnectError):
        queue._internal_request(path, job, {}, timeout=1)


def test_ch_ignores_redirect(monkeypatch, worker):
    queue, job = worker
    with receiver(307) as (uds, received):
        monkeypatch.setattr(material_worker, "_CH_ENGINE_SOCKET", uds)
        with pytest.raises(ValueError, match="redirect"):
            queue._internal_request("/api/material/internal/model", job, {}, timeout=1)
        assert len(received) == 1


def test_ch_socket_loss_prevents_new_claims_but_not_heartbeats(monkeypatch, worker, tmp_path):
    queue, job = worker
    calls = []
    monkeypatch.setattr(material_worker, "_CH_ENGINE_SOCKET", str(tmp_path / "absent.sock"))
    monkeypatch.setattr(material_worker, "java_job_snapshot", lambda payload: True)
    monkeypatch.setattr(business, "call", lambda path, *args, **kwargs: calls.append(path))
    with pytest.raises(ConnectionError):
        queue.call("claim")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cold:
        pending = str(Path(tmp) / "starting.sock")
        cold.bind(pending)
        monkeypatch.setattr(material_worker, "_CH_ENGINE_SOCKET", pending)
        with pytest.raises(ConnectionError):
            queue.call("claim")
    queue.call("heartbeat", job)
    queue.call("finish", job, status="needs_review")
    assert calls == ["/v1/worker/heartbeat", "/v1/worker/finish"]
    with receiver() as (uds, _):
        monkeypatch.setattr(material_worker, "_CH_ENGINE_SOCKET", uds)
        queue.call("claim")
    assert calls[-1] == "/v1/worker/claim"


def test_ch_serializes_only_temporary_job_database_initialization(monkeypatch, tmp_path):
    fcntl = pytest.importorskip("fcntl")
    from proposal import storage, supabase_store
    init_lock = tmp_path / "jobs-init.lock"
    original = storage.Store
    def initialize(*args, **kwargs):
        with init_lock.open("a") as competing, pytest.raises(BlockingIOError):
            fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return original(*args, **kwargs)
    monkeypatch.setenv("STARDUST_CH_CALLBACK", "1")
    monkeypatch.setattr(storage, "Store", initialize)
    store = supabase_store.SupabaseStore("https://test.invalid", "fixture", tmp_path)
    with init_lock.open("a") as after:
        fcntl.flock(after, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with store._job_store.connect() as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


@pytest.mark.parametrize("name,value", [
    ("STARDUST_AI_ENGINE_URL", "https://engine.invalid"),
    ("STARDUST_AI_ENGINE_URL", ""), ("STARDUST_CH_QUEUE", "0"),
    ("STARDUST_BUSINESS_URL", "http://127.0.0.1:18192"),
])
def test_ch_rejects_mixed_worker_routes(monkeypatch, worker, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        material_worker.CloudQueue()
    with pytest.raises(ValueError):
        material_worker._worker_api_origin(worker[1])


def test_callback_cannot_claim_jobs_or_replay(monkeypatch):
    monkeypatch.setenv("STARDUST_BUSINESS_URL", "http://127.0.0.1:18192")
    monkeypatch.setenv("STARDUST_BUSINESS_SECRET", "a"*64)
    monkeypatch.setenv("STARDUST_ENGINE_ONLY", "true")
    monkeypatch.setenv("HTTP_PROXY", "http://test.invalid")
    monkeypatch.setattr(business, "_engine_local", True)
    with receiver() as (uds, received):
        monkeypatch.setattr(business, "_callback_socket", uds)
        with business._business_client() as client:
            monkeypatch.setattr(business, "_client", client)
            assert business.call("/v1/session", {}, token="abc") == {}
            for path in business._worker_commands:
                with pytest.raises(business.CloudBusinessError):
                    business.call(path, {}, token="abc")
            monkeypatch.setenv("STARDUST_BUSINESS_URL", "https://engine.invalid")
            with pytest.raises(business.CloudBusinessError):
                business.call("/v1/session", {}, token="abc")
            assert received == [("/v1/session", "Bearer abc", "a"*64, {})]
