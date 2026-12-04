"""Safe hybrid retrieval, routing metadata, and failure behaviour."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

from proposal.retrieval import ProjectRetriever
from utils.skill_cards import build_skill_cards, infer_task_type


class MemoryStore:
    def __init__(self, rows):
        self.rows = rows

    def chunks_for_project(self, project_id):
        return [r for r in self.rows if r["project_id"] == project_id and r.get("confirmed", True)]


def chunk(id, text, vector, model="bge-m3", project="one", confirmed=True, revision="model-rev-1"):
    return {"id": id, "project_id": project, "confirmed": confirmed, "content": text,
            "source_name": "材料", "source_ref": "段落 1", "document_id": id,
            "embedding": vector, "embedding_model": model, "embedding_revision": revision}


class Embed:
    model = "bge-m3"

    def revision(self):
        return "model-rev-1"

    def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]


def test_rrf_combines_keyword_and_embedding_and_respects_project_scope():
    store = MemoryStore([
        chunk("lexical", "项目预算用途", [0.0, 1.0]),
        chunk("semantic", "经费分配", [1.0, 0.0]),
        chunk("other", "项目预算用途", [1.0, 0.0], project="other"),
        chunk("unconfirmed", "项目预算用途", [1.0, 0.0], confirmed=False),
    ])
    result = ProjectRetriever(store, Embed()).search("one", "项目预算")
    assert result["retrieval_mode"] == "hybrid"
    assert {r["chunk_id"] for r in result["results"]} == {"lexical", "semantic"}


def test_unversioned_or_wrong_model_vectors_are_not_compared():
    store = MemoryStore([chunk("x", "其他内容", [1.0, 0.0], model="old-model"),
                         chunk("y", "另外内容", [1.0, 0.0], revision="old-revision"),
                         chunk("z", "其他说明", [1.0, 0.0], revision="")])
    result = ProjectRetriever(store, Embed()).search("one", "项目预算")
    assert result["retrieval_mode"] == "keyword_fallback"
    assert result["results"] == []


def test_model_change_during_embedding_is_fail_closed():
    class Changing(Embed):
        calls = 0
        def revision(self):
            self.calls += 1
            return "version-one" if self.calls == 1 else "version-two"
    store = MemoryStore([chunk("x", "其他内容", [1.0, 0.0], revision="version-one")])
    result = ProjectRetriever(store, Changing()).search("one", "完全不同查询")
    assert result["retrieval_mode"] == "keyword_fallback"
    assert result["results"] == []


def test_reranker_reorders_only_existing_candidates_and_degrades_on_failure():
    store = MemoryStore([chunk("a", "项目经费", []), chunk("b", "项目预算", [])])

    class Rerank:
        def rerank(self, query, documents):
            return list(reversed(range(len(documents))))

    first = ProjectRetriever(store, Embed()).search("one", "项目")
    second = ProjectRetriever(store, Embed(), Rerank()).search("one", "项目")
    assert second["reranked"] is True
    assert [r["chunk_id"] for r in second["results"]] == list(reversed([r["chunk_id"] for r in first["results"]]))

    class Broken:
        def rerank(self, query, documents):
            raise TimeoutError("failed")

    fallback = ProjectRetriever(store, Embed(), Broken()).search("one", "项目")
    assert fallback["reranked"] is False
    assert fallback["fallback_reason"]
    assert fallback["results"] == first["results"]


def test_routing_cards_cover_catalog_without_inventing_eligibility():
    skills = json.loads((ROOT / "index.json").read_text(encoding="utf-8"))["skills"]
    cards = build_skill_cards(skills)
    assert len(cards) == 35
    assert {card["id"] for card in cards} == {skill["name"] for skill in skills}
    assert all(card["aliases"] and not card["eligibility"] for card in cards)
    assert infer_task_type("国家奖学金和励志奖学金有什么区别") == "compare"
    assert infer_task_type("润色这份申请书") == "revise"


def test_database_failure_falls_back_without_losing_scope(monkeypatch):
    class Store(MemoryStore):
        def search_project_chunks(self, *args):
            raise RuntimeError("unavailable")

    monkeypatch.setenv("RAG_DB_SEARCH_ENABLED", "true")
    store = Store([chunk("a", "项目经费", []), chunk("b", "项目经费", [], project="other")])
    result = ProjectRetriever(store, Embed()).search("one", "项目")
    assert [r["chunk_id"] for r in result["results"]] == ["a"]
    assert result["fallback_reason"]


def test_empty_project_skips_embedding_but_not_store_errors(monkeypatch):
    import pytest
    monkeypatch.delenv("RAG_DB_SEARCH_ENABLED", raising=False)
    class UnavailableEmbedding(Embed):
        def embed(self, texts):
            pytest.fail("空项目不应调用嵌入模型")
    result = ProjectRetriever(MemoryStore([]), UnavailableEmbedding()).search("one", "研究背景")
    assert result["retrieval_mode"] == "empty" and result["results"] == []
    class BrokenStore(MemoryStore):
        def chunks_for_project(self, _project_id):
            raise RuntimeError("数据不可用")
    with pytest.raises(RuntimeError, match="数据不可用"):
        ProjectRetriever(BrokenStore([]), UnavailableEmbedding()).search("one", "研究背景")


def test_remote_compatibility_retrieval_is_scoped_and_does_not_hide_materials(monkeypatch, tmp_path):
    from proposal.supabase_store import SupabaseStore
    monkeypatch.delenv("RAG_DB_SEARCH_ENABLED", raising=False)
    store = SupabaseStore("https://example.supabase.co", "test-key", tmp_path, service_role_key="")
    calls = []
    rows = []
    def rest(table, **kwargs):
        params = dict(kwargs["params"])
        calls.append((table, params))
        offset = int(params.get("offset", 0))
        return rows[offset:offset + int(params.get("limit", 500))]
    monkeypatch.setattr(store, "_rest", rest)
    class NoEmbed(Embed):
        def embed(self, texts):
            raise AssertionError("空项目无需嵌入")
    assert ProjectRetriever(store, NoEmbed()).search("project-a", "研究背景")["retrieval_mode"] == "empty"
    assert calls[0][1]["project_id"] == "eq.project-a"
    assert calls[0][1]["documents.confirmation_origin"] == "eq.user"
    rows.append({**chunk("a", "项目研究背景", [1.0, 0.0]), "embedding_json": [1.0, 0.0], "documents": {}})
    result = ProjectRetriever(store, Embed()).search("project-a", "研究背景")
    assert [item["chunk_id"] for item in result["results"]] == ["a"]


def test_database_vector_search_does_not_rely_on_compatibility_rows(monkeypatch):
    monkeypatch.setenv("RAG_DB_SEARCH_ENABLED", "true")
    class DBStore(MemoryStore):
        def chunks_for_project(self, _project_id):
            raise AssertionError("数据库搜索可用时不应先扫描兼容存储")
        def search_project_chunks(self, project_id, _terms, vector, _model, _revision):
            assert project_id == "one" and vector == [1.0, 0.0]
            return [dict(chunk("database", "项目背景", [1.0, 0.0]), lexical_score=1, vector_score=1)]
    result = ProjectRetriever(DBStore([]), Embed()).search("one", "背景")
    assert [item["chunk_id"] for item in result["results"]] == ["database"]


def test_remote_adapter_refuses_private_data_and_invalid_free_configuration(monkeypatch):
    import urllib.request
    import pytest
    from proposal.rag_models import PublicModelClient

    with pytest.raises(ValueError):
        PublicModelClient("https://provider.example/v1", "key", "model")
    with pytest.raises(ValueError):
        PublicModelClient("http://provider.example/v1", "key", "model", free_tier_verified=True)
    client = PublicModelClient("https://provider.example/v1", "key", "model", free_tier_verified=True)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("must not send private data"))
    assert client.embed_public(["private"], scope="private") is None
    assert client.rerank_public("private", ["private"], scope="private") is None


def test_indexing_requires_exact_explicitly_confirmed_text(tmp_path):
    from proposal.storage import Store
    store = Store(tmp_path)
    project = store.create_project()
    doc = store.add_document(project["id"], "data.txt", str(tmp_path / "data.txt"), "source", "text/plain")
    store.update_document_extraction(doc["id"], "用户核对的文字", "ready", confirmed=False)
    retriever = ProjectRetriever(store, Embed())
    assert retriever.index_document(doc["id"], "用户核对的文字") == 0
    store.update_document_extraction(doc["id"], "用户核对的文字", "ready", confirmed=True, confirmed_by_user=True)
    import pytest
    from proposal.materials import MaterialConflict
    with pytest.raises(MaterialConflict):
        retriever.index_document(doc["id"], "被替换的文字")
    assert retriever.index_document(doc["id"], "用户核对的文字") == 1
    assert store.chunks_for_project(project["id"])[0]["content"] == "用户核对的文字"


def test_reindex_pdf_keeps_every_passage_on_its_source_page(tmp_path):
    from proposal.storage import Store
    store = Store(tmp_path)
    project_id = store.create_project()["id"]
    doc = store.add_document(project_id, "指南.pdf", str(tmp_path / "指南.pdf"), "official", "application/pdf")
    team = "创新训练项目允许五人组队。"
    deadline = "学院推荐截止日期是五月九日。"
    # A skipped blank page and a long physical page both occur in PDF extraction.
    long_page = "预算说明和材料明细。" * 145 + deadline
    text = f"[第 1 页]\n{team}\n\n[第 3 页]\n{long_page}"
    store.update_document_extraction(doc["id"], text, "ready", confirmed=True, confirmed_by_user=True)
    store.replace_chunks(doc["id"], [{"source_ref": "第 1 页", "content": text}], expected_text=text)
    retriever = ProjectRetriever(store, object())
    retriever.index_document(doc["id"], text)
    chunks = store.chunks_for_project(project_id)
    assert [(c["source_ref"], c["content"]) for c in chunks if team in c["content"]] == [
        ("第 1 页", f"[第 1 页]\n{team}")
    ]
    third_page = [c["content"] for c in chunks if c["source_ref"] == "第 3 页"]
    assert len(third_page) > 1 and all(part in f"[第 3 页]\n{long_page}" for part in third_page)
    assert retriever.search(project_id, "第 1 页", top_k=1)["results"][0]["source_ref"] == "第 1 页"
    hit = retriever.search(project_id, "学院推荐截止日期", top_k=1)["results"][0]
    assert hit["source_ref"] == "第 3 页" and deadline in hit["text"]


@pytest.mark.parametrize("db_search", [False, True])
def test_rare_qualification_terms_outrank_short_generic_headings(monkeypatch, db_search):
    monkeypatch.setenv("RAG_DB_SEARCH_ENABLED", str(db_search).lower())
    headings = ["指导教师审核", "指导教师审核进度", "指导教师审核流程", "指导教师审核入口"]
    rows = [dict(chunk(str(i), heading, []), lexical_score=2) for i, heading in enumerate(headings)]
    rows.append(dict(chunk("rule", "指导教师应具有副高及以上职称或博士学位，评审还会核对近两年的项目结题记录。", []),
                     lexical_score=1))

    class CandidateStore(MemoryStore):
        def search_project_chunks(self, project_id, *_):
            return self.chunks_for_project(project_id)

    hits = ProjectRetriever(CandidateStore(rows), object()).search("one", "指导教师审核的职称或学位有哪些要求？")
    assert hits["results"][0]["chunk_id"] == "rule"


def test_database_substring_hit_survives_token_reranking(monkeypatch):
    monkeypatch.setenv("RAG_DB_SEARCH_ENABLED", "true")

    class CandidateStore(MemoryStore):
        def search_project_chunks(self, *_):
            return [dict(chunk("substring", "浙江大学", []), lexical_score=1)]

    hits = ProjectRetriever(CandidateStore([]), object()).search("one", "浙")
    assert [hit["chunk_id"] for hit in hits["results"]] == ["substring"]
