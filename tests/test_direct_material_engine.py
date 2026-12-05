import base64
import hashlib
import io
import sys
import zipfile
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest
from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from proposal.direct_material_engine import _download, material_engine_router
from proposal.materials import material_view
from proposal.model_config_security import decrypt_config


PID, JOB = "a" * 32, "b" * 32


@pytest.fixture
def material(monkeypatch):
    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "true")
    monkeypatch.setenv("USER_CONFIG_ENCRYPTION_KEY", base64.urlsafe_b64encode(b"t" * 32).decode())
    project = {"id": PID, "material_revision": 4, "title": "合成申请", "state": {"skill_id": "grant-application"},
               "sections": {"intro": "学习情况"}, "outline": [{"id": "intro", "title": "家庭经济情况"}], "diagrams": []}
    source = {"project": project, "messages": [], "documents": []}
    # The router can only read identity and a file. Task and wallet methods do not exist.
    store = Mock(spec_set=["_identity", "_storage"])
    store._identity.return_value = {"user_id": "verified"}
    def download(store, key, dest, limit):
        data = store._storage("GET", key)
        assert len(data) <= limit
        dest.write_bytes(data)
    monkeypatch.setattr("proposal.direct_material_engine._download", download)
    retriever = Mock(spec_set=["search"])
    api = FastAPI()
    api.include_router(material_engine_router(lambda: store, lambda cfg: cfg, lambda: retriever))
    return TestClient(api, base_url="http://testserver/internal/direct"), source, store, retriever


def test_file_helper_uses_bounded_storage_stream_without_redirects(tmp_path, monkeypatch):
    from contextlib import contextmanager

    store = Mock(project_url="https://fixture.invalid", bucket="test-bucket")
    store._headers.return_value = {"Authorization": "Bearer fixture", "Accept-Encoding": "identity"}

    @contextmanager
    def stream(method, url, *, headers, timeout, follow_redirects):
        assert (method, url) == ("GET", "https://fixture.invalid/storage/v1/object/test-bucket/user/project/file")
        assert headers["Authorization"] == "Bearer fixture" and not follow_redirects
        response = Mock(status_code=200)
        response.iter_raw.return_value = iter([b"abc", b"def"])
        yield response
        response.iter_raw.assert_called_once_with(32768)

    monkeypatch.setattr("proposal.direct_material_engine.httpx.stream", stream)
    output = tmp_path / "artifact"
    _download(store, "user/project/file", output, 6)
    assert output.read_bytes() == b"abcdef"
    with pytest.raises(ValueError):
        _download(store, "user/project/file", output, 5)
    assert output.read_bytes() == b"abc"


def test_context_computes_digest_and_hints_without_running_model(material):
    client, source, store, retriever = material
    body = {"source": {**source, "chunks": []}, "kind": "section", "target": "intro", "config": {"provider": "preset"}}
    context = client.post("/material-context", json=body).json()
    assert context == {"input_snapshot": material_view(source["project"])["snapshot"],
                       "conflicting_requirements": False, "personal_section_needs_model": False}
    assert not store.mock_calls and not retriever.mock_calls


def test_byok_is_bound_to_verified_identity(material):
    client, source, store, _ = material
    config = {"provider": "openai_compatible", "api_key": "synthetic-key"}
    res = client.post("/material-context", json={"source": source, "target": "", "kind": "outline", "config": config})
    assert res.status_code == 200 and b"synthetic-key" not in res.content
    encrypted = res.json()["config_ciphertext"]
    assert decrypt_config("verified", encrypted) == config
    with pytest.raises(RuntimeError):
        decrypt_config("other-user", encrypted)
    store._storage.assert_not_called()


def test_export_changes_rechecked_against_current_user_instruction(material):
    client, source, store, _ = material
    live = deepcopy(source)
    live["messages"] = [{"role": "user", "content": "不要写家庭收入"}]
    payload = {"submitted": source, "live": live, "job_id": JOB, "current": True}
    changed = client.post("/material-export-check", json=payload)
    assert changed.status_code == 200 and changed.json() == {"current": False, "omitted": True}
    payload["current"] = False
    assert client.post("/material-export-check", json=payload).status_code == 409
    store._storage.assert_not_called()


def bundle(text):
    word = Document()
    word.add_paragraph(text)
    doc = io.BytesIO()
    word.save(doc)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("proposal.docx", doc.getvalue())
    return archive.getvalue(), hashlib.sha256(doc.getvalue()).hexdigest()


def test_inspection_binds_current_word_hash_and_denies_private_income(material):
    client, source, store, _ = material
    source["messages"] = [{"role": "user", "content": "不要写家庭收入"}]
    payload = {"submitted": source, "live": source, "job_id": JOB, "current": True}
    store._storage.return_value, digest = bundle("本人就读数学专业。")
    checked = client.post("/material-export-check", json=payload)
    assert checked.status_code == 200 and checked.json() == {"current": True, "omitted": True, "word_sha256": digest}
    store._storage.assert_called_once_with("GET", f"verified/{PID}/_material/{JOB}.zip")
    store._storage.return_value, _ = bundle("年收入一万元")
    assert client.post("/material-export-check", json=payload).status_code == 409


@pytest.mark.parametrize("track", ["grant-application", " GRANT_APPLICATION ", "motivation-scholarship"])
def test_income_opt_out_prevents_queueing_unsafe_saved_text(material, track):
    client, source, store, _ = material
    source["project"]["state"]["skill_id"] = track
    source["messages"] = [{"role": "user", "content": "申请书不要写家庭收入"}]
    source["project"]["sections"]["intro"] = "家庭年收入为三万元"
    res = client.post("/material-context", json={"source": source, "target": "", "kind": "export"})
    assert res.status_code == 422 and "已保存正文" in res.json()["detail"]
    store._storage.assert_not_called()
