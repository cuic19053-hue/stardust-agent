"""A material job must capture documents, chunks and consented retrieval from one review."""
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from proposal import material_api, materials
from proposal.document_review import review_document
from proposal.material_jobs import MaterialJobs
from proposal.private_embeddings import private_embedding_consent, private_embedding_project
from proposal.retrieval import ProjectRetriever
from proposal.storage import Store


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("PROPOSAL_AGENT_DATA_DIR", str(tmp_path / "default"))
    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "true")
    monkeypatch.setenv("MATERIAL_WORKER_READY", "true")
    from app import material_conflict

    store = Store(tmp_path / "data")
    project = store.create_project()["id"]
    document = store.add_document(project, "观察.txt", "", "source", "text/plain")
    retriever = ProjectRetriever(store, object())
    review_document(store, retriever, document, "研究方法采用旧版观察表。", True)
    api = FastAPI(exception_handlers={materials.MaterialConflict: material_conflict})
    material_api.register_material_api(api, lambda: store, lambda config: config, lambda: retriever)
    with TestClient(api) as client:
        yield client, store, retriever, project, document["id"]


def submit(client, store, project):
    return client.post(f"/api/projects/{project}/material/jobs", json={
        "kind": "outline", "revision": store.get_project(project)["material_revision"],
        "confirm_paid": True, "llm_config": {"provider": "ollama"}, "idempotency_key": "same-request",
    })


def test_review_between_document_and_chunk_reads_never_enqueues_mixed_text(workspace, monkeypatch):
    client, store, retriever, project, document_id = workspace
    committed, resume = Event(), Event()
    touch = materials.touch_document
    read_chunks = store.chunks_for_project
    new_text = "研究方法采用新版观察表。"
    queue = MaterialJobs(store)

    # Pause the reviewer after the text and chunks commit, before the project counter advances.
    def track_after_submit(*args):
        committed.set()
        assert resume.wait(10)
        touch(*args)

    with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as patch:
        patch.setattr(materials, "touch_document", track_after_submit)

        def interleave(project_id):
            nonlocal review
            if review is None:
                review = pool.submit(review_document, store, retriever, store.get_document(document_id), new_text, True)
                assert committed.wait(10)
            return read_chunks(project_id)

        review = None
        patch.setattr(store, "chunks_for_project", interleave)
        try:
            response = submit(client, store, project)
        finally:
            resume.set()
        review.result(timeout=10)
    assert response.status_code == 409
    assert queue.find(project, "same-request") is None
    assert submit(client, store, project).status_code == 202
    payload = queue.claim_local()["payload"]
    assert payload["documents"][0]["extracted_text"] == payload["chunks"][0]["content"] == new_text


@pytest.mark.parametrize("change", ["reindexed", "added-then-removed", "stale-hit"])
def test_changed_index_during_consented_private_search_requires_retry(workspace, monkeypatch, change):
    client, store, retriever, project, document_id = workspace
    queue = Mock(cloud=True)
    queue.find.return_value = None
    queue.submit.return_value = {"id": "accepted"}
    monkeypatch.setattr(material_api, "MaterialJobs", lambda _: queue)
    monkeypatch.setattr(store, "_identity", lambda: {"user_id": "test-owner"}, raising=False)
    search = retriever.search
    text = store.get_document(document_id)["extracted_text"]

    def search_new_index(*args, **kwargs):
        if change == "stale-hit":
            found = search(*args, **kwargs)
            found["results"][0]["text"] = "另一版的私有检索结果。"
            return {**found, "retrieval_mode": "hybrid"}
        if change == "added-then-removed":
            temporary = store.add_document(project, "短期材料.txt", "", "source", "text/plain")
            review_document(store, retriever, temporary, text, True)
            found = search(*args, **kwargs)
            assert any(hit["document_id"] == temporary["id"] for hit in found["results"])
            store.delete_document(temporary["id"])
            return {**found, "retrieval_mode": "hybrid"}
        store.replace_chunks(document_id, [{"source_ref": "新版页码", "content": text}], expected_text=text)
        return {**search(*args, **kwargs), "retrieval_mode": "hybrid"}

    consent = private_embedding_consent.set(True)
    scope = private_embedding_project.set(project)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(retriever, "search", search_new_index)
            response = submit(client, store, project)
        assert response.status_code == 409
        queue.submit.assert_not_called()
        monkeypatch.setattr(retriever, "search", lambda *a, **kw: {**search(*a, **kw), "retrieval_mode": "hybrid"})
        assert submit(client, store, project).status_code == 202
    finally:
        private_embedding_project.reset(scope)
        private_embedding_consent.reset(consent)
    payload = queue.submit.call_args.args[3]
    hit, = payload["private_retrieval"]["result"]["results"]
    chunk, = payload["chunks"]
    assert hit["chunk_id"] == chunk["id"]
    assert hit["source_ref"] == chunk["source_ref"]


@pytest.mark.parametrize("mixed", ["neither", "chunks", "private"])
def test_worker_consumes_queued_legacy_snapshot(workspace, monkeypatch, mixed):
    from material_worker import run_one
    from proposal.agent import OllamaAgent

    _, store, retriever, project, document_id = workspace
    docs = store.list_documents(project)
    chunks = store.chunks_for_project(project)
    # Historical chunkers folded whitespace and could supply custom citation labels.
    docs[0]["extracted_text"] = "研究方法\n\n  采用旧版观察表。"
    chunk, = chunks
    chunk.update(content="研究方法\n采用旧版观察表。", source_ref="历史页签 B")
    query = "研究方法"
    hit = {"chunk_id": chunk["id"], "document_id": document_id, "source_ref": chunk["source_ref"],
           "text": chunk["content"], "source_name": docs[0]["original_name"]}
    if mixed == "chunks":
        chunk["content"] = "来自另一版的片段。"
    elif mixed == "private":
        hit["text"] = "另一版的私有检索结果。"
    header = store.get_project(project)
    payload = {"project": header, "job_id": "b" * 32, "base_revision": header["material_revision"],
               "documents": docs, "chunks": chunks, "config": {"provider": "ollama"}, "paid": True,
               "input_snapshot": "legacy", "private_retrieval": {"query": query, "result": {"results": [hit]}}}
    queue = MaterialJobs(store)
    job = queue.submit(project, "outline", "", payload, "old-request")
    review_document(store, retriever, store.get_document(document_id), "在任务入队后再次修改。", True)
    calls = []

    def outline(agent, pid):
        calls.append(pid)
        cached, = agent.tools.retriever.search(pid, query)["results"]
        fallback, = agent.tools.retriever.search(pid, "旧版观察表")["results"]
        assert cached["text"] == fallback["text"] == "研究方法\n采用旧版观察表。"
        assert cached["source_ref"] == fallback["source_ref"] == "历史页签 B"
        return [{"id": "method", "title": "研究方法"}]

    monkeypatch.setattr(OllamaAgent, "propose_outline", outline)
    assert run_one(local_store=store)
    saved = queue.call("get", project_id=project, id=job["id"])
    if mixed == "neither":
        assert calls == [project] and saved["status"] == "completed"
    else:
        assert calls == []
        assert saved["status"] == "needs_review" and "重新提交" in saved["error"]
