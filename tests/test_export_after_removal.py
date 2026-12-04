"""The classic Word endpoints must agree on the lifetime of a local project."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


REQUEST = {"request_id": "a" * 32}


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("PROPOSAL_AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    from server import app
    from proposal.storage import Store
    from proposal.tools import ProposalTools

    store = Store(tmp_path)
    monkeypatch.setattr(app, "CLOUD_MODE", False)
    monkeypatch.setattr(app, "store", store)
    monkeypatch.setattr(app, "tools", ProposalTools(store))
    pid = store.create_project("临时导出项目")["id"]
    store.update_project(pid, outline=[{"id": "intro", "title": "项目简介"}],
                         sections={"intro": "这段正文只用于本地导出测试。"})
    with TestClient(app.app, raise_server_exceptions=False) as client:
        yield client, store, pid


@pytest.mark.parametrize("entry", ["api", "tool"])
def test_removed_project_folder_stays_absent_at_word_save(local, monkeypatch, entry):
    from proposal import exporter
    from proposal.tools import ProposalTools

    client, store, pid = local
    monkeypatch.setattr(exporter, "_append_draft", lambda *_a, **_kw: store.delete_project(pid))
    if entry == "api":
        response = client.post(f"/api/projects/{pid}/export", json=REQUEST)
        assert response.status_code == 404
    else:
        result = ProposalTools(store).export_docx(pid)
        assert result["success"] is False
    assert not (store.files_dir / pid).exists()
    assert not list(store.files_dir.rglob("*.docx"))


@pytest.mark.parametrize("at", ["after_folder_check", "after_save", "cleanup_pending"])
def test_tool_does_not_report_a_deleted_word_as_saved(local, monkeypatch, at):
    from docx.document import Document
    from proposal import exporter
    from proposal.tools import ProposalTools

    _, store, pid = local
    if at == "cleanup_pending":
        monkeypatch.setattr(store, "_finish_file_deletion", lambda _pid: None)
    if at == "after_folder_check":
        prepare = exporter.prepare_project_folder

        def prepare_then_remove(*args):
            folder = prepare(*args)
            store.delete_project(pid)
            return folder

        monkeypatch.setattr(exporter, "prepare_project_folder", prepare_then_remove)
    else:
        save = Document.save

        def save_then_remove(*args):
            save(*args)
            store.delete_project(pid)

        monkeypatch.setattr(Document, "save", save_then_remove)

    result = ProposalTools(store).export_docx(pid)
    assert result["success"] is False
    assert not list((store.files_dir / pid).glob("*.docx"))


def test_removed_at_publication_does_not_return_a_download_receipt(local, monkeypatch):
    client, store, pid = local
    update = store.update_project

    def publish_then_remove(project_id, **fields):
        saved = update(project_id, **fields)
        if "exported_docx_receipt" in fields.get("state", {}):
            store.delete_project(pid)
        return saved

    monkeypatch.setattr(store, "update_project", publish_then_remove)
    response = client.post(f"/api/projects/{pid}/export", json=REQUEST)
    assert response.status_code == 404
    assert "download_url" not in response.json()
    assert not (store.files_dir / pid).exists()


def test_removed_before_renderer_reads_project(local, monkeypatch):
    from proposal import export_api

    client, store, pid = local
    render = export_api.export_project

    def render_after_removal(*args):
        store.delete_project(pid)
        return render(*args)

    monkeypatch.setattr(export_api, "export_project", render_after_removal)
    base = f"/api/projects/{pid}"
    assert client.post(base + "/export", json=REQUEST).status_code == 404
    assert client.get(base + "/export/status/" + REQUEST["request_id"]).status_code == 404
    assert client.get(base + "/download").status_code == 404


def test_failed_render_discards_only_its_own_partial_output(local, monkeypatch):
    from proposal import export_api

    client, store, pid = local
    base = f"/api/projects/{pid}"
    client.post(base + "/export").raise_for_status()
    previous = client.get(base + "/download")
    previous.raise_for_status()
    original_files = set((store.files_dir / pid).iterdir())

    def partial_write(_store, _pid, path):
        path.write_bytes(b"partial")
        raise OSError("incomplete render")

    monkeypatch.setattr(export_api, "export_project", partial_write)
    assert client.post(base + "/export", json=REQUEST).status_code == 422
    assert client.get(base + "/export/status/" + REQUEST["request_id"]).json() == {"status": "failed"}
    assert set((store.files_dir / pid).iterdir()) == original_files
    assert client.get(base + "/download").content == previous.content


@pytest.mark.parametrize("route", ["status", "replay", "download"])
def test_removal_during_receipt_validation_returns_project_missing(local, monkeypatch, route):
    client, store, pid = local
    base = f"/api/projects/{pid}"
    client.post(base + "/export", json=REQUEST).raise_for_status()
    messages = store.messages

    def final_messages(*args, **kwargs):
        result = messages(*args, **kwargs)
        store.delete_project(pid)
        return result

    monkeypatch.setattr(store, "messages", final_messages)
    if route == "status":
        response = client.get(base + "/export/status/" + REQUEST["request_id"])
    elif route == "replay":
        response = client.post(base + "/export", json=REQUEST)
    else:
        response = client.get(base + "/download")
    assert response.status_code == 404
    assert "项目" in response.json()["detail"]


def test_download_handles_file_removed_before_open(local, monkeypatch):
    client, store, pid = local
    base = f"/api/projects/{pid}"
    client.post(base + "/export", json=REQUEST).raise_for_status()
    name = store.get_project(pid)["state"]["exported_docx_local_name"]
    path = store.files_dir / pid / name
    read = Path.read_bytes

    def read_after_removal(target):
        if target == path:
            store.delete_project(pid)
        return read(target)

    monkeypatch.setattr(Path, "read_bytes", read_after_removal)
    response = client.get(base + "/download")
    assert response.status_code == 404
    assert "项目" in response.json()["detail"]
