import base64
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from proposal.direct_document_engine import router
from proposal.private_embeddings import CloudPrivateEmbedder, private_embedding_consent, private_embedding_project

app = FastAPI()
app.include_router(router)
client = TestClient(app)
PREFIX = "/internal/direct/document-"


def extract(name, data, kind="source"):
    return client.post(PREFIX + "extract", json={"original_name": name, "kind": kind,
                       "content_base64": base64.b64encode(data).decode()}).raise_for_status().json()


def test_extract_preserves_source_locations_and_encoding_warning():
    result = extract("材料.txt", "记录一\n记录二".encode("gb18030"))
    assert result["text"] == "[行 1] 记录一\n[行 2] 记录二"
    assert result["status"] == "ready" and result["warning"]


def test_parser_errors_are_retryable_and_cloud_photos_skip_ocr():
    assert extract("bad.docx", b"bad")["status"] == "error"
    result = extract("portrait.jpg", b"original", "photo")
    assert result["status"] == "ready" and result["text"] == ""
    assert client.post(PREFIX + "extract", json={"kind": "source", "content_base64": "!",
                       "original_name": "bad.txt"}).status_code == 422


def test_official_preview_uses_existing_domain_validation_and_never_opens_a_store(monkeypatch):
    url = PREFIX + "official-preview"
    assert client.post(url, json={"url": "https://arbitrary.invalid/page"}).status_code == 422
    from proposal.tools import ProposalTools

    def fixture(tools, source):
        assert tools.store is None
        return {"title": "学校通知", "url": source, "content": "申请要求原文",
                "retrieved_at_utc": "2026-12-05T00:00:00Z"}

    monkeypatch.setattr(ProposalTools, "fetch_official_notice", fixture)
    response = client.post(url, json={"url": "https://test.edu.cn/notice"})
    assert response.status_code == 200
    assert response.json()["content"] == "申请要求原文"


def test_index_has_no_storage_and_no_cloud_embeddings_without_consent(monkeypatch):
    sent = []
    monkeypatch.setattr(CloudPrivateEmbedder, "embed", lambda self, texts: sent.extend(texts))
    result = client.post(PREFIX + "index", json={"project_id": "a"*32, "text": "[第 2 页] 这是学生确认的原文"}).json()
    assert result["index_mode"] == "keyword_fallback"
    assert result["chunks"] == [{"source_ref": "第 2 页", "content": "[第 2 页] 这是学生确认的原文"}]
    assert sent == []


def test_index_forwards_only_project_scoped_consent(monkeypatch):
    revision = "cloudflare:bge-m3:fixture"
    def test_revision(self):
        assert private_embedding_consent.get() is True
        assert private_embedding_project.get() == "a" * 32
        return revision
    monkeypatch.setattr(CloudPrivateEmbedder, "revision", test_revision)
    monkeypatch.setattr(CloudPrivateEmbedder, "embed", lambda self, texts: [[1.] + [0.] * 1023 for _ in texts])
    result = client.post(PREFIX + "index", json={"project_id": "a"*32, "text": "核对后的文字",
                         "allow_private_embeddings": True}).json()
    assert result["index_mode"] == "vector"
    assert result["chunks"][0]["embedding_revision"] == revision
    assert private_embedding_consent.get() is False and private_embedding_project.get() == ""


def test_extracts_stored_file_under_verified_owner_and_preserves_metadata(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from proposal.direct_document_engine import stored_document_router

    class Reader:
        def _identity(self):
            return {"user_id": "owner"}

    reads = []

    def read(store, key, dest, limit):
        reads.append(key)
        dest.write_bytes("自己的源文件".encode())

    monkeypatch.setattr("proposal.direct_material_engine._download", read)
    service = FastAPI()
    service.include_router(stored_document_router(Reader))
    api = TestClient(service)
    pid, did = "a" * 32, "b" * 32
    path = f"owner/{pid}/{did}.txt"
    args = dict(project_id=pid, document_id=did, storage_path=path, original_name="source.txt", kind="source")
    url = "/internal/direct/document-extract-stored"
    assert api.post(url, json=args).json()["text"] == "[行 1] 自己的源文件"
    assert api.post(url, json={**args, "storage_path": "other/" + path}).status_code == 403
    assert reads == [path]
