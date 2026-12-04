"""Files belonging to a deleted local project must follow its database records."""
import shutil

import pytest
from fastapi.testclient import TestClient

import server.app as app
from proposal.storage import Store


@pytest.mark.parametrize("restart", [False, True], ids=["retry-delete", "reopen-store"])
def test_failed_cleanup_remains_recoverable(tmp_path, monkeypatch, restart):
    store = Store(tmp_path)
    pid = store.create_project("需重试的删除")["id"]
    folder = store.files_dir / pid
    (folder / "upload.txt").write_text("已删除的材料")
    other = store.create_project("其他项目")["id"]
    unrelated = store.files_dir / other / "手稿.txt"
    unrelated.write_text("保留")
    monkeypatch.setattr(app, "store", store)

    with TestClient(app.app, raise_server_exceptions=False) as client:
        with monkeypatch.context() as fault:
            original_rmtree = shutil.rmtree

            def unavailable(path, *args, **kwargs):
                if path == folder:
                    raise PermissionError("temporary failure")
                return original_rmtree(path, *args, **kwargs)

            fault.setattr(shutil, "rmtree", unavailable)
            response = client.delete(f"/api/projects/{pid}")
            assert response.status_code == 503
            assert folder.is_dir() and store.get_project(pid) is None
        if restart:
            Store(tmp_path)
        else:
            assert client.delete(f"/api/projects/{pid}").json() == {"deleted": True}
        assert not folder.exists()
        assert client.delete(f"/api/projects/{pid}").json() == {"deleted": False}
    assert unrelated.read_text() == "保留"
    # An unregistered directory is never eligible for a cleanup retry.
    unowned = store.files_dir / "unregistered"
    unowned.mkdir()
    assert not store.delete_project(unowned.name) and unowned.is_dir()


def test_deletion_during_file_validation_does_not_recreate_the_upload(tmp_path, monkeypatch):
    from starlette.datastructures import UploadFile

    store = Store(tmp_path)
    pid = store.create_project("上传中被删除的项目")["id"]
    monkeypatch.setattr(app, "store", store)
    original_check = app._safe_project
    checked = False

    def check_project(project_id):
        nonlocal checked
        project = original_check(project_id)
        checked = True
        return project

    monkeypatch.setattr(app, "_safe_project", check_project)
    original_seek = UploadFile.seek

    async def finish_validation(file, offset):
        await original_seek(file, offset)
        if checked and file.filename == "temporary.txt":
            assert store.delete_project(pid)

    monkeypatch.setattr(UploadFile, "seek", finish_validation)
    with TestClient(app.app, raise_server_exceptions=False) as client:
        response = client.post(f"/api/projects/{pid}/documents", files={"files": ("temporary.txt", b"private notes")})
    assert response.status_code == 404
    assert not (store.files_dir / pid).exists()


def test_deletion_during_extraction_is_not_reported_as_a_saved_upload(tmp_path, monkeypatch):
    store = Store(tmp_path)
    pid = store.create_project("提取中的材料")["id"]
    monkeypatch.setattr(app, "store", store)
    extract = app._extract_uploaded_document

    def delete_then_extract(name, content, kind):
        assert store.delete_project(pid)
        return extract(name, content, kind)

    monkeypatch.setattr(app, "_extract_uploaded_document", delete_then_extract)
    with TestClient(app.app, raise_server_exceptions=False) as client:
        response = client.post(f"/api/projects/{pid}/documents", files={"files": ("notes.txt", b"draft")})
    assert response.status_code == 404 and response.json()["detail"] == "项目已删除"
    assert not (store.files_dir / pid).exists()


@pytest.mark.parametrize("stage", ["before_restore", "restore"])
def test_restore_after_deletion_cannot_recreate_version_history(tmp_path, monkeypatch, stage):
    store = Store(tmp_path)
    pid = store.create_project("恢复期间删除")["id"]
    store.update_project(pid, outline=[{"id": "intro", "title": "概述"}], sections={"intro": "当前正文"})
    earlier = store.save_section_version(pid, "intro", "早期正文")
    monkeypatch.setattr(app, "store", store)
    save = store.save_section_version

    def delete_before_version(project_id, sid, content, source):
        if source == stage:
            assert store.delete_project(pid)
        return save(project_id, sid, content, source=source)

    monkeypatch.setattr(store, "save_section_version", delete_before_version)
    with TestClient(app.app, raise_server_exceptions=False) as client:
        restored = client.post(f"/api/projects/{pid}/sections/intro/versions/{earlier['id']}/restore")
    assert restored.status_code == 404
    assert store.list_section_versions(pid, "intro") == []
