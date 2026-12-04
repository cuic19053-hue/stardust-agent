"""A completed index may publish only against the document review that started it."""
import pytest

from server.proposal.materials import MaterialConflict
from server.proposal.retrieval import ProjectRetriever
from server.proposal.storage import Store


@pytest.fixture
def material(tmp_path):
    store = Store(tmp_path)
    project = store.create_project()["id"]
    doc = store.add_document(project, "访谈.txt", "unused", "source", "text/plain")["id"]
    retriever = ProjectRetriever(store, embedder=object())
    text = "早期访谈：参与者十人"
    store.update_document_extraction(doc, text, "ready", confirmed=True, confirmed_by_user=True)
    retriever.index_document(doc, text)
    return store, project, doc, text, retriever


def test_extraction_change_and_reconfirmation_remove_previous_passages(material):
    store, project, doc, _, retriever = material
    corrected = "复核记录：样本四十人"
    store.update_document_extraction(doc, corrected, "ready")
    store.update_document_extraction(doc, corrected, "ready", confirmed=True, confirmed_by_user=True)
    assert retriever.search(project, "早期访谈")["results"] == []
    retriever.index_document(doc, corrected)
    assert store.chunks_for_project(project)[0]["content"] == corrected


@pytest.mark.parametrize("empty", [False, True])
def test_old_index_cannot_overwrite_reconfirmed_same_text(material, monkeypatch, empty):
    store, project, doc, text, retriever = material
    expected_ids = []

    def slow_index(_project, _text):
        revision = store.get_document(doc)["review_revision"]
        revoked = store.apply_document_review(doc, revision, text, "ready", False, [])
        refreshed = [{"source_ref": "复核后的段落", "content": text}]
        store.apply_document_review(doc, revoked["review_revision"], text, "ready", True, refreshed)
        expected_ids.extend(row["id"] for row in store.chunks_for_project(project))
        delayed = [] if empty else [{"source_ref": "旧定位", "content": text}]
        return delayed, "keyword_fallback"

    monkeypatch.setattr(retriever, "prepare_document_index", slow_index)
    with pytest.raises(MaterialConflict):
        retriever.index_document_result(doc, text)
    assert [row["id"] for row in store.chunks_for_project(project)] == expected_ids


def test_removed_material_does_not_report_index_success(material, monkeypatch):
    store, _, doc, text, retriever = material

    def slow_index(_project, _text):
        store.delete_document(doc)
        return [{"source_ref": "旧定位", "content": text}], "keyword_fallback"

    monkeypatch.setattr(retriever, "prepare_document_index", slow_index)
    with pytest.raises(MaterialConflict):
        retriever.index_document_result(doc, text)


def test_upgrade_removes_obsolete_chunks_but_keeps_valid_citations_and_vectors(material):
    store, project, doc, _, _ = material
    body = "核准结果\n\n  样本四十人"
    good = {"source_ref": "片段 1", "content": "核准结果\n样本四十人", "embedding": [0.3, 0.7]}
    store.update_document_extraction(doc, body, "ready", confirmed=True, confirmed_by_user=True)
    store.replace_chunks(doc, [good], expected_text=body)
    original = store.chunks_for_project(project)
    with store.connect() as db:
        # Recreate an old database containing a valid chunk and one from a previous review.
        db.execute("DROP TRIGGER IF EXISTS invalidate_reviewed_document_chunks")
        db.execute("DELETE FROM local_schema_migrations WHERE name='invalidate_stale_chunks'")
        db.execute("""INSERT INTO chunks (id, project_id, document_id, content, source_ref, source_name, created_at)
                      VALUES ('obsolete', ?, ?, '已被更正的文字', '片段 2', '访谈.txt', datetime('now'))""", (project, doc))
    for _ in range(2):
        assert Store(store.data_dir).chunks_for_project(project) == original


def test_upgrade_keeps_legacy_automatic_chunks_hidden_until_explicit_review(material):
    store, project, _, _, _ = material
    doc = store.add_document(project, "旧表.txt", "unused", "source", "text/plain")["id"]
    store.update_document_extraction(doc, "旧索引", "ready", confirmed=True)
    store.replace_chunks(doc, [{"content": "旧索引", "source_ref": "表 1", "embedding": [0.4]}])
    with store.connect() as db:
        db.execute("DELETE FROM local_schema_migrations WHERE name='invalidate_stale_chunks'")
        before = dict(db.execute("SELECT * FROM chunks WHERE document_id=?", (doc,)).fetchone())
    reopened = Store(store.data_dir)
    with reopened.connect() as db:
        assert dict(db.execute("SELECT * FROM chunks WHERE document_id=?", (doc,)).fetchone()) == before
    assert doc not in {c["document_id"] for c in reopened.chunks_for_project(project)}
    reviewer = reopened.get_document(doc)
    reopened.apply_document_review(doc, reviewer["review_revision"], "新证据", "ready", True,
                                   [{"content": "新证据", "source_ref": "新表格"}])
    assert [(c["content"], c["source_ref"]) for c in reopened.chunks_for_project(project)
            if c["document_id"] == doc] == [("新证据", "新表格")]
