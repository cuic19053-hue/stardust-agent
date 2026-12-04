"""Document-derived citations and explicitly saved references have independent lifetimes."""
import json
import pytest
from fastapi.testclient import TestClient

import server.app as app
from proposal.storage import Store


URL = "https://school.example.edu.cn/notice"
NEXT = "https://school.example.edu.cn/correction"


@pytest.fixture
def project(tmp_path, monkeypatch):
    store = Store(tmp_path)
    pid = store.create_project()["id"]
    monkeypatch.setattr(app, "store", store)
    return store, pid


def notice(store, pid, name="notice.txt"):
    return store.add_document(pid, name, "unused", "official", "text/plain")["id"]


def review(store, doc_id, url, confirmed=True):
    revision = store.get_document(doc_id)["review_revision"]
    return store.apply_document_review(doc_id, revision, f"[来源链接] {url}", "ready", confirmed, [])


def sources(store, pid):
    return store.get_project(pid)["state"].get("official_sources", [])


def test_stale_project_state_cannot_resurrect_corrected_or_withdrawn_source(project):
    store, pid = project
    doc = notice(store, pid)
    review(store, doc, URL)
    previous = store.get_project(pid)["state"]
    assert [item["url"] for item in sources(store, pid)] == [URL]
    review(store, doc, NEXT)
    store.update_project(pid, state={**previous, "school_note": "改用新版通知"})
    assert [item["url"] for item in sources(store, pid)] == [NEXT]
    review(store, doc, NEXT, False)
    store.update_project(pid, state=previous)
    assert sources(store, pid) == []


@pytest.mark.parametrize("manual_first", [False, True])
def test_explicit_source_survives_document_removal_in_both_orders(project, manual_first):
    store, pid = project
    doc = notice(store, pid)
    ref = {"title": "学校手动核对的通知", "url": URL, "source_type": "school_notice", "year": 2026}
    with TestClient(app.app) as client:
        if not manual_first:
            review(store, doc, URL)
        response = client.post(f"/api/projects/{pid}/references/confirm", json=ref)
        assert response.status_code == 200
        if manual_first:
            review(store, doc, URL)
    assert len(sources(store, pid)) == 1
    store.delete_document(doc)
    saved, = sources(store, pid)
    assert (saved["title"], saved["url"], saved["year"]) == (ref["title"], URL, 2026)


def test_reopening_legacy_database_backfills_only_document_citations(project):
    store, pid = project
    doc = notice(store, pid, "存留通知.txt")
    untouched = {"title": "会议通知", "url": URL + "/manual", "year": 2026}
    state = {"official_sources": [{"title": "已撤通知", "url": URL, "source_type": "official"}, untouched]}
    with store.connect() as db:
        db.execute("DELETE FROM local_schema_migrations WHERE name='reviewed_notice_sources'")
        db.execute("UPDATE projects SET state_json=? WHERE id=?", (json.dumps(state), pid))
        db.execute("UPDATE documents SET confirmed=1, confirmation_origin='user', extracted_text=? WHERE id=?",
                   (f"[来源链接] {NEXT}", doc))
    reopened = Store(store.data_dir)
    assert sources(reopened, pid) == [untouched, {"title": "存留通知", "url": NEXT,
                                                   "source_type": "official", "document_id": doc}]
    revision = reopened.get_project(pid)["material_revision"]
    assert Store(store.data_dir).get_project(pid)["material_revision"] == revision


def test_simultaneous_manual_confirmations_merge_and_replay(project, monkeypatch):
    store, pid = project
    peer = Store(store.data_dir)
    update = store.update_project
    winner = {"title": "另一份通知", "url": NEXT, "year": 2026}
    revisions = []

    def update_with_competing_write(project_id, *, expected_revision, **fields):
        if not revisions:
            current = peer.get_project(pid)["state"]
            peer.update_project(pid, state={**current, "advisor": "已填写", "official_sources": [winner]})
        revisions.append(expected_revision)
        return update(project_id, expected_revision=expected_revision, **fields)

    monkeypatch.setattr(store, "update_project", update_with_competing_write)
    ref = {"title": "另一页添加的通知", "url": URL, "source_type": "official"}
    with TestClient(app.app) as client:
        for _ in range(2):
            response = client.post(f"/api/projects/{pid}/references/confirm", json=ref)
            assert response.status_code == 200
    assert len(revisions) == 2 and revisions[1] > revisions[0]
    state = store.get_project(pid)["state"]
    assert state["advisor"] == "已填写"
    assert [s["url"] for s in state["official_sources"]] == [NEXT, URL]


def test_failed_reindex_revokes_stale_notice_reference(project, monkeypatch):
    from proposal.document_review import review_document
    from types import SimpleNamespace
    store, pid = project
    doc = notice(store, pid)
    previous = review(store, doc, URL)
    def fail(*_):
        raise RuntimeError("embedding service unavailable")

    with pytest.raises(RuntimeError, match="embedding"):
        review_document(store, SimpleNamespace(prepare_document_index=fail), previous,
                        f"[来源链接] {NEXT}", True)
    assert not store.get_document(doc)["confirmed"] and not sources(store, pid)


def test_distinct_papers_on_one_proceedings_page_and_replayed_selection(project):
    store, pid = project
    titles = ["第一篇论文", "第二篇论文"]
    with TestClient(app.app) as client:
        for title in [*titles, titles[0]]:
            response = client.post(f"/api/projects/{pid}/references/confirm",
                                   json={"title": title, "url": URL, "source_type": "paper"})
            assert response.status_code == 200
    assert [ref["title"] for ref in store.get_project(pid)["state"]["references"]] == titles


@pytest.mark.parametrize("entry", ["http", "agent"])
def test_fact_confirm_preserves_source_added_by_another_session(project, monkeypatch, entry):
    from proposal.tools import ProposalTools
    store, pid = project
    peer = Store(store.data_dir)
    source = {"title": "手工登记的通知", "url": URL, "published_at": "2026-01-01"}
    quote = "已经完成问卷调研"
    store.add_message(pid, "user", quote)
    store.add_message(pid, "user", "确认")
    update = store.update_project
    def competing_write(project_id, **fields):
        state = peer.get_project(pid)["state"]
        peer.update_project(pid, state={**state, "official_sources": [source]})
        return update(project_id, **fields)

    monkeypatch.setattr(store, "update_project", competing_write)
    fact = {"key": "method", "value": quote, "source_quote": quote}
    if entry == "http":
        with TestClient(app.app) as client:
            response = client.post(f"/api/projects/{pid}/facts/confirm", json=fact)
        assert response.status_code == 409
    else:
        assert "error" in ProposalTools(store, None).save_project_fact(pid, **fact)
    assert sources(store, pid) == [source]
