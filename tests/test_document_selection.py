"""Generic document removal and project selection, using a temporary SQLite database."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import server.app as app
from proposal.document_selection import document_removal_fields
from proposal.storage import Store


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("MATERIAL_PIPELINE_ENABLED", raising=False)
    monkeypatch.setattr(app, "CLOUD_MODE", False)
    store = Store(tmp_path)
    monkeypatch.setattr(app, "store", store)
    return store


@pytest.mark.parametrize("kind", ["template", "photo"])
def test_delete_selected_upload(store, kind, monkeypatch):
    monkeypatch.setattr(app, "_clear_removed_document_references",
                        lambda _: pytest.fail("local cleanup must finish inside Store.delete_document"))
    pid = store.create_project()["id"]
    state = {"confirmed_facts": {"school": "示例大学"}, "fact_sources": {"school": "学生确认"}}
    store.update_project(pid, state=state)
    with TestClient(app.app) as client:
        if kind == "template":
            uploaded = client.post(f"/api/projects/{pid}/documents?kind=template",
                                   files={"files": ("学校模板.txt", "课题名称", "text/plain")})
            assert uploaded.status_code == 200, uploaded.text
            doc = uploaded.json()["documents"][0]["document"]
            assert store.get_project(pid)["template_document_id"] == doc["id"]
        else:
            uploaded = client.post(f"/api/projects/{pid}/leader-photo",
                                   files={"file": ("负责人.png", b"photo", "image/png")})
            assert uploaded.status_code == 200, uploaded.text
            doc = uploaded.json()["document"]
            assert store.get_project(pid)["state"]["confirmed_facts"]["leader_photo"] == doc["id"]

        response = client.delete(f"/api/documents/{doc['id']}")
        assert response.status_code == 200, response.text
        assert response.json() == {"deleted": True}
    project = store.get_project(pid)
    assert project["template_document_id"] is None
    expected = {**state, "template_preference": "not_asked"} if kind == "template" else state
    assert project["state"] == expected


def test_removal_fields_combine_legacy_references_and_official_url_without_mutation():
    url = "https://school.example/notice"
    retained = ["旧格式", {"url": url + "/next"}]
    document = {"kind": "official", "id": "old", "extracted_text": f"[来源链接] {url}\n[来源链接] {url}/next"}
    project = {
        "template_document_id": "old",
        "state": {"leader_photo": "old", "confirmed_facts": {"leader_photo": "old", "name": "学生"},
                  "fact_sources": {"leader_photo": "上传", "name": "学生填写"},
                  "official_sources": [{"url": url}, *retained, {"url": url, "title": "重复条目"}]},
    }
    original = deepcopy(project)
    fields = document_removal_fields(project, document)
    assert fields == {"template_document_id": None, "state": {
        "confirmed_facts": {"name": "学生"}, "fact_sources": {"name": "学生填写"}, "official_sources": retained,
    }}
    assert project == original
    assert document_removal_fields({**project, **fields}, document) == {}


@pytest.mark.parametrize(("selected", "confirmed"), [
    ("old", "new"), ("new", "old"), (None, "old"), ("old", None),
])
def test_partial_photo_selection_preserves_surviving_value_and_source(selected, confirmed):
    state = {"fact_sources": {"leader_photo": "上传记录"}}
    if selected:
        state["leader_photo"] = selected
    if confirmed:
        state["confirmed_facts"] = {"leader_photo": confirmed}
    document = {"id": "old", "kind": "photo"}
    fields = document_removal_fields({"state": state}, document)
    result = fields["state"]
    assert result.get("leader_photo") == ("new" if selected == "new" else None)
    assert result.get("confirmed_facts", {}).get("leader_photo") == ("new" if confirmed == "new" else None)
    assert result["fact_sources"] == ({"leader_photo": "上传记录"} if "new" in (selected, confirmed) else {})
    assert document_removal_fields(fields, document) == {}


def test_template_removal_preserves_personal_answer_and_other_selection_with_same_filename():
    document = {"id": "old", "kind": "template", "original_name": "学校模板.docx"}
    state = {"template_preference": "has_template", "template_answer": "我还有学校模板"}
    assert document_removal_fields({"template_document_id": "old", "state": state}, document) == {
        "template_document_id": None,
    }
    state["template_answer"] = "已上传模板：学校模板.docx"
    assert document_removal_fields({"template_document_id": "new", "state": state}, document) == {}
    assert document_removal_fields({"template_document_id": None, "state": state}, document) == {
        "state": {"template_preference": "not_asked"},
    }


@pytest.mark.parametrize(("kind", "text"), [
    ("source", "[来源链接] https://school.example/notice"),
    ("official", "https://school.example/notice"),
    ("official", "[来源链接] http://school.example/notice"),
])
def test_official_source_rule_requires_original_kind_marker_and_https(kind, text):
    project = {"state": {"official_sources": [{"url": "https://school.example/notice"},
                                              {"url": "http://school.example/notice"}]}}
    assert document_removal_fields(project, {"id": "old", "kind": kind, "extracted_text": text}) == {}


@pytest.mark.parametrize("kind", ["template", "photo", "official"])
def test_remote_delete_recomputes_fields_after_sqlite_revision_conflict(store, monkeypatch, kind):
    pid = store.create_project()["id"]
    peer = Store(store.data_dir)
    name = "同名材料"
    old = store.add_document(pid, name, "old", kind, "text/plain")["id"]
    new = store.add_document(pid, name, "new", kind, "text/plain")["id"]
    url = "https://school.example/old"
    other_url = "https://school.example/new"
    if kind == "template":
        initial = {"template_preference": "has_template", "template_answer": f"已上传模板：{name}"}
        store.update_project(pid, state=initial, template_document_id=old)
    elif kind == "photo":
        initial = {"leader_photo": old, "confirmed_facts": {"leader_photo": old},
                   "fact_sources": {"leader_photo": "旧照片来源"}}
        store.update_project(pid, state=initial)
    else:
        store.update_document_extraction(old, f"[来源链接] {url}", "ready")
        initial = {"official_sources": [{"url": url}]}
        store.update_project(pid, state=initial)

    # Model the remote delete receipt and its ON DELETE SET NULL effect. All
    # project reads, writes and revision conflicts use independent SQLite transactions.
    def remote_delete(document_id):
        with store.connect() as db:
            row = db.execute("DELETE FROM documents WHERE id=? RETURNING *", (document_id,)).fetchone()
            db.execute("UPDATE projects SET template_document_id=NULL, material_revision=material_revision+1 "
                       "WHERE id=? AND template_document_id=?", (pid, document_id))
        return dict(row)

    revisions = []

    def update_with_parallel_edit(project_id, *, expected_revision, **fields):
        if not revisions:
            state = {**initial, "advisor_name": "新导师"}
            if kind == "template":
                peer.update_project(pid, state=state, template_document_id=new)
            elif kind == "photo":
                peer.update_project(pid, state={**state, "leader_photo": new, "confirmed_facts": {"leader_photo": new},
                                                "fact_sources": {"leader_photo": "新照片来源"}})
            else:
                peer.update_project(pid, state={**state, "official_sources": [*state["official_sources"],
                                                                              {"url": other_url}]})
        revisions.append(expected_revision)
        return store.update_project(project_id, expected_revision=expected_revision, **fields)

    remote = SimpleNamespace(delete_document=remote_delete, get_project=store.get_project,
                             update_project=update_with_parallel_edit)
    monkeypatch.setattr(app, "store", remote)
    with TestClient(app.app) as client:
        response = client.delete(f"/api/documents/{old}")
        assert response.status_code == 200, response.text
    project = store.get_project(pid)
    state = project["state"]
    assert state["advisor_name"] == "新导师"
    if kind == "template":
        assert project["template_document_id"] == new
        assert state["template_preference"] == "has_template" and state["template_answer"] == f"已上传模板：{name}"
    elif kind == "photo":
        assert state["leader_photo"] == state["confirmed_facts"]["leader_photo"] == new
        assert state["fact_sources"]["leader_photo"] == "新照片来源"
    else:
        assert state["official_sources"] == [{"url": other_url}]
    assert len(revisions) == (2 if kind == "official" else 1)
