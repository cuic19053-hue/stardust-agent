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
