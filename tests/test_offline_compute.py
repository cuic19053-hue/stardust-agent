import base64
import json
import socket
import struct
import sys
from pathlib import Path
from threading import Thread

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
import offline_compute as local


def test_no_credentials_or_effectful_handlers():
    assert len(local.OPERATIONS) == 8
    for op in ("project-check-intake", "project-image", "document-official-preview", "ops-review-tick",
               "billing-redeem", "document-extract-stored", "chapter-model-params"):
        assert local.dispatch({"op":op, "body":{}}) == (404, None)
    assert local.dispatch({"op":"figure-specs", "body":{"items":[]}, "authorization":"bad"}) == (400, None)
    assert local.dispatch({"op":"document-extract", "body":{"kind":"source"}}) == (422, None)
    assert local.dispatch({"op":"document-index", "body":{
        "project_id":"f"*32, "text":"a", "allow_private_embeddings":True}}) == (422, None)


def test_socket_serves_without_credentials(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = "compute.sock"
    with local.Server(path) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def invoke(op, body):
                with socket.socket(socket.AF_UNIX) as s:
                    s.settimeout(5)
                    s.connect(str(path))
                    buf = json.dumps({"op":op, "body":body}).encode()
                    s.sendall(struct.pack("!I", len(buf)) + buf)
                    with s.makefile("rb") as fd:
                        code, length = struct.unpack("!II",fd.read(8))
                        return code, json.loads(fd.read(length))
            content = "标题\n\n第 3 行原始正文"
            code, result = invoke("document-extract", {
                "kind":"source", "original_name":"source.txt",
                "content_base64":base64.b64encode(content.encode()).decode()})
            assert code == 200 and "第 3 行原始正文" in result["text"]
            code, result = invoke("document-index", {"project_id":"b"*32, "text":result["text"]})
            assert code == 200 and result["index_mode"] == "keyword_fallback"
            assert result["chunks"] and "第 3 行" in result["chunks"][0]["content"]
            assert invoke("figure-specs", {"items":[]}) == (200, [])
            assert invoke("ops-user-receipt", {}) == (404, None)
            assert invoke("document-extract", {}) == (422, None)
        finally:
            server.shutdown()
            thread.join(timeout=2)


def test_stream_size_ownership_and_completion(monkeypatch):
    import io

    header = {"op": "document-stream", "body": {"original_name": "记录.txt", "kind": "source"}}
    parts = ["标题\n".encode(), "\n这是第三行".encode()]
    raw = b"".join(struct.pack("!I", len(x)) + x for x in parts)
    end = struct.pack("!I", 0)
    status, result = local.extract_stream(header, io.BytesIO(raw + end))
    assert status == 200 and "[行 3] 这是第三行" in result["text"]
    assert local.extract_stream(header, io.BytesIO(raw))[0] == 400
    assert local.extract_stream(header, io.BytesIO(raw[:-1]))[0] == 400
    assert local.extract_stream(header, io.BytesIO(struct.pack("!I", 65537)))[0] == 413
    assert local.extract_stream({**header, "token": "unexpected"}, io.BytesIO())[0] == 400
    assert local.extract_stream({**header, "body": {**header["body"], "storage_path": "foreign"}}, io.BytesIO())[0] == 400
    assert local.extract_stream({**header, "body": {**header["body"], "kind": "wrong"}}, io.BytesIO())[0] == 422
    monkeypatch.setattr(local.documents, "MAX_UPLOAD_BYTES", sum(map(len, parts)))
    assert local.extract_stream(header, io.BytesIO(raw + end))[0] == 200
    assert local.extract_stream(header, io.BytesIO(raw + struct.pack("!I", 1) + b"x" + end))[0] == 413


def test_stream_real_socket_and_partial_abort(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = "stream.sock"
    with local.Server(path) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def upload(complete):
                with socket.socket(socket.AF_UNIX) as s:
                    s.settimeout(12)
                    s.connect(path)
                    header = json.dumps({"op": "document-stream",
                                         "body": {"original_name": "资料.md", "kind": "source"}}).encode()
                    s.sendall(struct.pack("!I", len(header)) + header)
                    payload = "第一行\n\n保留行号".encode() + b" " * (1024 * 1024 + 1)
                    for i in range(0, len(payload), 65536):
                        chunk = payload[i:i+65536]
                        s.sendall(struct.pack("!I", len(chunk)) + chunk)
                    if complete:
                        s.sendall(struct.pack("!I", 0))
                    s.shutdown(socket.SHUT_WR)
                    with s.makefile("rb") as fd:
                        code, length = struct.unpack("!II", fd.read(8))
                        return code, json.loads(fd.read(length))
            assert upload(False) == (400, None)
            code, result = upload(True)
            assert code == 200 and "[行 3] 保留行号" in result["text"]
        finally:
            server.shutdown()
            thread.join(timeout=2)


def test_padded_text_preserves_internal_spacing_and_line_breaks():
    from proposal.documents import _clean_text
    spaces = " \t" * 100000
    assert _clean_text(f"a{spaces}\nb{spaces}c{spaces}") == f"a\nb{spaces}c"
