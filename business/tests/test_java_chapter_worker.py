"""Exercise Java chapter receipts with an isolated snapshot and a loopback model."""
import json
import socket
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))
from java_chapter_worker import run_once, save_receipt
from proposal import agent as agent_module


def task(job_id="current"):
    project_id, document_id = uuid.uuid4().hex, uuid.uuid4().hex
    text = "观察方法采用蓝色记录卡。"
    return {
        "id": job_id, "attempt": str(uuid.uuid4()), "project_id": project_id,
        "model": "fixture-writer", "section_id": "method",
        "payload": {
            "project": {
                "id": project_id, "title": "观察方案", "state": {"skill_id": "innovation-research",
                    "outline_confirmed": True, "confirmed_facts": {"method": "观察记录"}},
                "outline": [{"id": "method", "title": "观察方法"}], "sections": {}, "diagrams": [],
            },
            "documents": [{"id": document_id, "original_name": "材料.txt", "kind": "source",
                           "extracted_text": text, "confirmed": 1, "confirmation_origin": "user"}],
            "chunks": [{"document_id": document_id, "content": text, "source_ref": "行 1"}],
        },
    }


def execute(folder, generator=None):
    pending = [task()]
    receipts = []

    def route(request):
        if request.url.path.endswith("/claim"):
            return httpx.Response(200, json=pending.pop()) if pending else httpx.Response(204)
        assert request.url.path == "/internal/chapters/current/finish"
        receipts.append(json.loads(request.content))
        return httpx.Response(204)

    with httpx.Client(base_url="http://stub", transport=httpx.MockTransport(route)) as client:
        if generator is None:
            assert run_once(client, folder)
        else:
            assert run_once(client, folder, generator)
        assert not run_once(client, folder)
    receipt, = receipts
    return receipt


def test_empty_generator_result_never_enters_completed_spool(tmp_path):
    result = execute(tmp_path, lambda *_: {"content": "   "})
    assert result["outcome"] == "needs_review"


@pytest.mark.parametrize("code", [400, 409, 413, 422])
def test_permanently_rejected_receipt_is_preserved_and_does_not_starve_queue(tmp_path, code):
    stale = task("previous")
    save_receipt(tmp_path, stale, "completed", {"content": ""})
    original = (tmp_path / "previous.json").read_bytes()
    (tmp_path / "damaged.json").write_bytes(b"{")
    pending = [task()]
    deliveries = []

    def route(request):
        if request.url.path.endswith("/claim"):
            return httpx.Response(200, json=pending.pop()) if pending else httpx.Response(204)
        deliveries.append(request.url.path)
        return httpx.Response(code if "previous" in request.url.path else 204)

    with httpx.Client(base_url="http://stub", transport=httpx.MockTransport(route)) as client:
        assert run_once(client, tmp_path, lambda *_: {"content": "下一章"})
        assert not run_once(client, tmp_path)
    assert deliveries == ["/internal/chapters/previous/finish", "/internal/chapters/current/finish"]
    assert (tmp_path / "previous.rejected").read_bytes() == original
    assert (tmp_path / "damaged.rejected").read_bytes() == b"{"
    assert not list(tmp_path.glob("*.json"))


@pytest.mark.parametrize("status", [401, 403, 408, 429, 503, 202, None])
def test_unconfirmed_receipt_replays_identical_id_without_blocking_other_receipts(tmp_path, status):
    for name in ("a", "b"):
        save_receipt(tmp_path, task(name), "completed", {"content": name})
    attempts = []

    def route(request):
        if request.url.path.endswith("/claim"):
            return httpx.Response(204)
        if request.url.path.endswith("/a/finish"):
            attempts.append((request.headers["X-Job-Attempt"], request.content))
            if len(attempts) == 1:
                if status is None:
                    raise httpx.ReadTimeout("ack lost", request=request)
                return httpx.Response(status)
        return httpx.Response(204)

    with httpx.Client(base_url="http://stub", transport=httpx.MockTransport(route)) as client:
        assert not run_once(client, tmp_path)
        assert [p.name for p in tmp_path.glob("*.json")] == ["a.json"]
        assert not run_once(client, tmp_path)
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert not list(tmp_path.glob("*.json"))


@contextmanager
def model_server(monkeypatch, respond):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            assert self.path == "/api/chat"
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            try:
                respond(self, payload)
            except (BrokenPipeError, ConnectionResetError):
                pass  # The review deadline closes the connection.

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setenv("OLLAMA_HOST", f"http://127.0.0.1:{server.server_port}")
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.02))
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()


def model_response(handler, text, *, cut=False, done_reason="stop"):
    data = json.dumps({"message": {"content": text}, "done": True, "done_reason": done_reason,
                       "prompt_eval_count": 8, "eval_count": 4}).encode()
    handler.send_response(200)
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data[:17] if cut else data)


@pytest.mark.parametrize("failure", ["truncated", "rejected", "slow_headers", "slow_body"])
def test_unfinished_review_keeps_the_entire_draft_and_writer_usage(tmp_path, monkeypatch, failure):
    text = "拟按观察计划记录。" * 500 + "章节末尾标记。"
    monkeypatch.setenv("CRITIC_MODEL", "fixture-reviewer")
    monkeypatch.delenv("MATERIAL_PIPELINE_ENABLED", raising=False)
    monkeypatch.setattr(agent_module, "LOCAL_CHAPTER_REVIEW_SECONDS", 0.5)
    calls = []
    finished = threading.Event()

    def respond(handler, payload):
        calls.append(payload)
        if "format" not in payload:
            model_response(handler, text)
        elif failure == "rejected":
            handler.send_error(404)
        elif failure == "truncated":
            model_response(handler, "{}", cut=True)
        else:
            if failure == "slow_headers":
                handler.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
            else:
                handler.send_response(200)
                handler.send_header("Content-Length", "1000")
                handler.end_headers()
            # Regular activity avoids an inactivity timeout, even before headers finish.
            for _ in range(60):
                handler.wfile.write(b" ")
                handler.wfile.flush()
                if finished.wait(.05):
                    break

    with model_server(monkeypatch, respond):
        start = time.monotonic()
        try:
            receipt = execute(tmp_path)
        finally:
            finished.set()
    assert time.monotonic() - start < 2.5
    assert [call["model"] for call in calls] == ["fixture-writer", "fixture-reviewer"]
    critic_prompt = calls[1]["messages"][-1]["content"]
    assert text in critic_prompt and "观察方法采用蓝色记录卡。" in critic_prompt
    assert receipt["outcome"] == "completed"
    result = receipt["result"]
    assert result["content"] == text and result["review_incomplete"]
    assert result["review_card"]["score"] is None
    assert result["usage"]["grand_total_tokens"] == 12
    assert [(e["model"], e["total_tokens"]) for e in result["usage_events"]] == [("fixture-writer", 12)]


@pytest.mark.parametrize(("failure", "outcome"), [
    ("connection_refused", "failed"), ("unknown_model", "failed"), ("http_503", "needs_review"),
    ("truncated", "needs_review"), ("blank_content", "needs_review"),
])
def test_first_model_request_distinguishes_rejection_from_uncertainty(tmp_path, monkeypatch, failure, outcome):
    calls = []

    def respond(handler, payload):
        calls.append(payload)
        if failure in {"unknown_model", "http_503"}:
            handler.send_error(404 if failure == "unknown_model" else 503)
        else:
            model_response(handler, '{"content":"  "}', cut=failure == "truncated")

    if failure == "connection_refused":
        # Some hosts silently drop a connection to a non-listening port. Inject
        # ECONNREFUSED at connect so the HTTP transport performs its real exception wrapping.
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            monkeypatch.setenv("OLLAMA_HOST", f"http://127.0.0.1:{reserved.getsockname()[1]}")
            def refuse(_sock, address):
                assert address == reserved.getsockname()
                raise ConnectionRefusedError("connection refused")
            monkeypatch.setattr(socket.socket, "connect", refuse)
            receipt = execute(tmp_path)
    else:
        with model_server(monkeypatch, respond):
            receipt = execute(tmp_path)
        assert len(calls) == 1
    assert receipt["outcome"] == outcome
    assert not list(tmp_path.glob("*.json"))
    if failure == "blank_content":
        assert receipt["result"]["usage"]["grand_total_tokens"] == 12


@pytest.mark.parametrize("finished", [True, False])
def test_draft_output_budget_and_deadline(tmp_path, monkeypatch, finished):
    partial_text = "拟按时段记录样本，还需补全后续安排。"
    calls = []
    stop = threading.Event()
    monkeypatch.setattr(agent_module, "LOCAL_CHAPTER_DRAFT_SECONDS", 0.5)

    def respond(handler, payload):
        calls.append(payload)
        if finished:
            model_response(handler, partial_text, done_reason="length")
        else:
            handler.send_response(200)
            handler.send_header("Content-Length", "1000")
            handler.end_headers()
            for _ in range(60):
                handler.wfile.write(b" ")
                handler.wfile.flush()
                if stop.wait(.05):
                    break

    with model_server(monkeypatch, respond):
        start = time.monotonic()
        try:
            receipt = execute(tmp_path)
        finally:
            stop.set()
    assert time.monotonic() - start < 2.5
    call, = calls
    assert call["options"]["num_predict"] == 4096
    result = receipt["result"]
    if finished:
        assert receipt["outcome"] == "completed"
        assert result["content"] == partial_text and result["review_incomplete"]
        assert result["review_card"]["score"] is None
        assert any("输出上限" in hint for hint in result["review_card"]["user_hints"])
        assert result["usage"]["grand_total_tokens"] == 12
    else:
        assert receipt["outcome"] == "needs_review"
        assert "content" not in result and result["usage_events"] == []
