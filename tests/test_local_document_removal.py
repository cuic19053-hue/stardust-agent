"""Verify deletion receipts against the uploaded bytes and their SQLite records."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import server.app as app
from proposal.storage import Store


def fail_unlink(monkeypatch, original):
    unlink = Path.unlink
    def unavailable(path, *args, **kwargs):
        if path == original:
            raise PermissionError("private filesystem error")
        return unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", unavailable)


@pytest.mark.parametrize("restart", [False, True], ids=["repeat-delete", "reopen-store"])
def test_cleanup_failure_returns_retryable_error_and_recovers(tmp_path, monkeypatch, restart):
    store = Store(tmp_path)
    project = store.create_project()
    folder = store.files_dir / project["id"]
    original, other = folder / "note.txt", folder / "another.txt"
    original.write_bytes(b"delete me")
    other.write_bytes(b"keep me")
    document = store.add_document(project["id"], original.name, str(original), "source", "text/plain")
    monkeypatch.setattr(app, "store", store)
    url = "/api/documents/" + document["id"]
    with TestClient(app.app, raise_server_exceptions=False) as client:
        with monkeypatch.context() as fault:
            fail_unlink(fault, original)
            response = client.delete(url)
            assert response.status_code == 503 and "private" not in response.text
            assert store.get_document(document["id"]) and original.is_file()
        if restart:
            Store(tmp_path)
        else:
            assert client.delete(url).json() == {"deleted": True}
        assert not original.exists() and store.get_document(document["id"]) is None
        assert client.delete(url).status_code == 404
    assert other.read_bytes() == b"keep me"


def test_removing_a_legacy_document_only_unlinks_its_own_managed_file(tmp_path, monkeypatch):
    store = Store(tmp_path)
    project, other = store.create_project(), store.create_project()
    original = store.files_dir / other["id"] / "note.txt"
    original.write_bytes(b"owned by another project")
    document = store.add_document(project["id"], original.name, str(original), "source", "text/plain")
    monkeypatch.setattr(app, "store", store)
    with TestClient(app.app) as client:
        response = client.delete("/api/documents/" + document["id"])
    assert response.json() == {"deleted": True} and original.is_file()


def test_shared_legacy_original_survives_until_its_last_record_is_removed(tmp_path):
    store = Store(tmp_path)
    project_id = store.create_project()["id"]
    path = store.files_dir / project_id / "shared.txt"
    path.write_bytes(b"shared")
    first, second = [store.add_document(project_id, path.name, str(path), "source", "text/plain")
                     for _ in range(2)]
    assert store.delete_document(first["id"]) and path.read_bytes() == b"shared"
    assert store.delete_document(second["id"]) and not path.exists()


def test_restart_finishes_deletion_interrupted_between_unlink_and_commit(tmp_path, monkeypatch):
    store = Store(tmp_path)
    project_id = store.create_project()["id"]
    original = store.files_dir / project_id / "note.txt"
    original.write_text("original")
    document = store.add_document(project_id, original.name, str(original), "source", "text/plain")
    monkeypatch.setattr(app, "store", store)
    connect = store.connect

    @contextmanager
    def fail_final_commit():
        with connect() as db:
            yield db
            if not original.exists():
                raise sqlite3.OperationalError("interrupted before commit")

    with monkeypatch.context() as fault:
        fault.setattr(store, "connect", fail_final_commit)
        with TestClient(app.app) as client:
            response = client.delete("/api/documents/" + document["id"])
        assert response.status_code == 503
    assert not original.exists() and store.get_document(document["id"])
    assert Store(tmp_path).get_document(document["id"]) is None


def test_disabled_pipeline_does_not_retain_a_deleted_material_source(tmp_path, monkeypatch):
    store = Store(tmp_path)
    project = store.create_project()
    original = store.files_dir / project["id"] / "note.txt"
    original.write_text("original")
    doc_id = store.add_document(project["id"], original.name, str(original), "source", "text/plain")["id"]
    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "true")
    store.update_document_extraction(doc_id, "reviewed text", "ready", confirmed=True, confirmed_by_user=True)
    assert doc_id in store.get_project(project["id"])["state"]["_material_sources"]
    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "false")
    store.delete_document(doc_id)
    assert doc_id not in store.get_project(project["id"])["state"]["_material_sources"]


def test_leader_photo_can_still_be_deleted_after_temporary_file_error(tmp_path, monkeypatch):
    store = Store(tmp_path)
    project_id = store.create_project()["id"]
    monkeypatch.setattr(app, "store", store)
    url = f"/api/projects/{project_id}/leader-photo"
    with TestClient(app.app) as client:
        photo = client.post(url, files={"file": ("leader.png", b"photo", "image/png")}).json()["document_id"]
        original = Path(store.get_document(photo)["stored_path"])
        with monkeypatch.context() as fault:
            fail_unlink(fault, original)
            assert client.delete(url).status_code == 503
            assert store.get_project(project_id)["state"]["leader_photo"] == photo
        assert client.delete(url).json() == {"success": True}
    assert not original.exists() and store.get_document(photo) is None
    assert "leader_photo" not in store.get_project(project_id)["state"]


def test_empty_or_stale_photo_change_preserves_current_portrait(tmp_path, monkeypatch):
    store = Store(tmp_path)
    project_id = store.create_project()["id"]
    monkeypatch.setattr(app, "store", store)
    url = f"/api/projects/{project_id}/leader-photo"
    with TestClient(app.app) as client:
        empty_selection = {"X-Expected-Leader-Photo": "none"}
        first = client.post(url, headers=empty_selection, files={"file": ("a.png", b"first", "image/png")})
        current = first.json()["document_id"]
        assert client.post(url, headers=empty_selection, files={"file": ("b.png", b"second", "image/png")}).status_code == 409
        assert client.delete(url, headers=empty_selection).status_code == 409
        assert client.post(url, files={"file": ("empty.png", b"", "image/png")}).status_code == 400
        assert store.get_project(project_id)["state"]["leader_photo"] == current
        assert [doc["id"] for doc in store.list_documents(project_id)] == [current]
        assert client.get(f"/api/documents/{current}/file").content == b"first"
