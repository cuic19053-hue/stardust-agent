"""Compare workbench material search with the frozen inputs of a real Java chapter job."""
from contextlib import suppress

import pytest

from test_workbench import password, project_with_material, submit, workbench
from material_worker import SnapshotRetriever, hydrate
from proposal.documents import located_chunks, split_into_chunks
from proposal.materials import MaterialConflict
from proposal.retrieval import ProjectRetriever


OLD_CODE = "amberstation"
NEW_CODE = "cobaltstation"
NEW_TEXT = f"复核后的观察点编号为 {NEW_CODE}。"


def review(student, doc, confirmed, text=None):
    payload = {"expected_revision": doc["review_revision"], "confirmed": confirmed}
    if text is not None:
        payload["corrected_text"] = text
    return student.patch(f"/api/documents/{doc['id']}/confirm", json=payload).raise_for_status().json()["document"]


def search_materials(student, project, query):
    return student.post(project + "/search/materials", json={"query": query}).raise_for_status().json()["results"]


@pytest.fixture
def indexed_source(workbench):
    student, _, _ = workbench
    project = project_with_material(student)
    # The old index has a second passage that must disappear when the review shortens the text.
    original = "每小时记录一次座位使用情况。" * 80 + f"观察点编号为 {OLD_CODE}。"
    upload = student.post(project + "/documents", files={"files": ("观察记录.txt", original.encode(), "text/plain")})
    doc = review(student, upload.raise_for_status().json()["documents"][0]["document"], True)
    assert any(hit["document_id"] == doc["id"] and OLD_CODE in hit["text"]
               for hit in search_materials(student, project, OLD_CODE))
    return project, doc


def assert_chapter_inputs(workbench, project, document_id, folder, *, confirmed, text=NEW_TEXT):
    student, worker, _ = workbench
    docs = student.get(project).raise_for_status().json()["documents"]
    live, = [doc for doc in docs if doc["id"] == document_id]
    assert live["confirmed"] is confirmed
    assert live["extracted_text"] == text

    job_id = submit(student, project + "/sections/six", "check-index")
    task = worker.post("/internal/chapters/claim").raise_for_status().json()
    assert task["id"] == job_id
    payload = task["payload"]
    frozen, = [doc for doc in payload["documents"] if doc["id"] == document_id]
    visible_text = live["extracted_text"] if confirmed else ""
    assert frozen["confirmed"] == confirmed
    assert frozen["review_revision"] == live["review_revision"]
    assert frozen["extracted_text"] == visible_text
    expected_chunks = located_chunks(visible_text)
    store, _ = hydrate(task, folder)
    retriever = SnapshotRetriever(store, task["project_id"], None)
    for code in (OLD_CODE, NEW_CODE):
        worker_hits = retriever.search(task["project_id"], code)["results"]
        for hits in (worker_hits, search_materials(student, project, code)):
            passages = [(h["source_ref"], h["text"]) for h in hits if h["document_id"] == document_id]
            assert all(passage in expected_chunks for passage in passages), passages
            assert any(code in body for _, body in passages) == (confirmed and code == NEW_CODE)
    chunks = [(c["source_ref"], c["content"]) for c in payload["chunks"] if c["document_id"] == document_id]
    assert chunks == expected_chunks


@pytest.mark.parametrize("stage", ["corrected", "withdrawn", "reconfirmed"])
def test_chapter_uses_latest_material_review(workbench, indexed_source, tmp_path, stage):
    student, _, _ = workbench
    project, doc = indexed_source
    reviewed = review(student, doc, stage == "corrected", NEW_TEXT)
    if stage == "reconfirmed":
        review(student, reviewed, True)
    assert_chapter_inputs(workbench, project, doc["id"], tmp_path / "chapter", confirmed=stage != "withdrawn")


@pytest.mark.parametrize("in_flight", [False, True], ids=["late-start", "late-write"])
def test_old_index_cannot_replace_reviewed_chapter_evidence(workbench, indexed_source, tmp_path, monkeypatch, in_flight):
    student, _, store = workbench
    project, old = indexed_source
    indexer = ProjectRetriever(store, embedder=object())
    if in_flight:
        prepare = indexer.prepare_document_index

        def prepare_before_review(project_id, text):
            # Finish the old index calculation, then publish the student's review before the SQLite write.
            rows, mode = prepare(project_id, text)
            review(student, old, True, NEW_TEXT)
            return rows, mode

        monkeypatch.setattr(indexer, "prepare_document_index", prepare_before_review)
    else:
        review(student, old, True, NEW_TEXT)

    with pytest.raises(MaterialConflict):
        indexer.index_document(old["id"], old["extracted_text"])
    assert_chapter_inputs(workbench, project, old["id"], tmp_path / "chapter", confirmed=True)


def test_old_page_index_after_reconfirming_identical_text(workbench, indexed_source, tmp_path, monkeypatch):
    student, _, store = workbench
    project, doc = indexed_source
    text = f"[第 1 页]\n记录观察时段。\n\n[第 2 页]\n{NEW_TEXT}"
    first = review(student, doc, True, text)
    indexer = ProjectRetriever(store, embedder=object())

    def previous_page_index(_project_id, extracted_text):
        # The previous indexer combined short pages and cited the first page for the entire passage.
        combined, = split_into_chunks(extracted_text)
        withdrawn = review(student, first, False)
        review(student, withdrawn, True)
        return [{"source_ref": "第 1 页", "content": combined}], "keyword_fallback"

    monkeypatch.setattr(indexer, "prepare_document_index", previous_page_index)
    with suppress(MaterialConflict):
        indexer.index_document(doc["id"], text)
    assert_chapter_inputs(workbench, project, doc["id"], tmp_path / "chapter", confirmed=True, text=text)
