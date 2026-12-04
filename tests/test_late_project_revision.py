"""Late legacy chapter writes must respect local deletion and cloud shadow storage."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("PROPOSAL_AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    from server import app
    from proposal.jobs import GenerationJobRunner
    from proposal.storage import Store

    store = Store(tmp_path)
    runner = GenerationJobRunner(store, max_workers=1)
    monkeypatch.setattr(app, "store", store)
    monkeypatch.setattr(app, "job_runner", runner)
    monkeypatch.setattr(app, "CLOUD_MODE", False)
    with TestClient(app.app) as client:
        pid = client.post("/api/projects", json={"title": "临时草稿"}).raise_for_status().json()["id"]
        try:
            yield app, client, store, pid
        finally:
            runner.executor.shutdown(wait=True)


@pytest.mark.parametrize(("entry", "stage", "incomplete"), [
    ("jobs", "create_generation_job", False),
    ("jobs", "save_section_version", False),
    ("jobs", "save_section_version", True),
    ("jobs", "model", False),
    ("generate", "save_section_version", False),
    ("generate", "save_section_version", True),
    ("generate", "model", False),
])
def test_delete_between_project_read_and_chapter_write(local, monkeypatch, entry, stage, incomplete):
    app, client, store, pid = local
    base = f"/api/projects/{pid}"
    calls = []
    reached, resume = Event(), Event()

    def pause():
        reached.set()
        assert resume.wait(10)

    def generate(*_args):
        calls.append(pid)
        if stage == "model":
            pause()
        return {"content": "迟到的生成结果", "review_incomplete": incomplete}

    monkeypatch.setattr(app, "_metered_invoke", generate)
    if stage != "model":
        write = getattr(store, stage)

        def delayed_write(*args, **kwargs):
            pause()
            return write(*args, **kwargs)

        monkeypatch.setattr(store, stage, delayed_write)

    with ThreadPoolExecutor(max_workers=1) as requests:
        pending = requests.submit(client.post, f"{base}/sections/intro/{entry}")
        try:
            assert reached.wait(10)
            assert client.delete(base).raise_for_status().json()["deleted"]
        finally:
            resume.set()
        response = pending.result(timeout=10)
    app.job_runner.executor.shutdown(wait=True)

    with store.connect() as db:
        for table in ("generation_jobs", "section_versions"):
            assert not db.execute(f"SELECT id FROM {table} WHERE project_id=?", (pid,)).fetchall(), table
    assert calls == ([] if stage == "create_generation_job" else [pid])
    if entry == "jobs" and stage != "create_generation_job":
        job_id = response.raise_for_status().json()["id"]
        assert client.get(f"{base}/sections/intro/jobs/{job_id}").status_code == 404
    else:
        assert response.status_code == 404


def test_cloud_runner_keeps_jobs_and_legacy_history_without_local_project(tmp_path, monkeypatch):
    from server.proposal.jobs import GenerationJobRunner
    from server.proposal.supabase_store import SupabaseStore

    cloud = SupabaseStore("https://example.invalid", "test", tmp_path)
    pid = "cloud-only"
    legacy = cloud._job_store.save_section_version(pid, "intro", "之前的备选", source="ai_generated_alternative")
    monkeypatch.setattr(cloud, "get_project", lambda _: {"id": pid, "sections": {}})
    posted = []

    def save_revision(table, method, *, payload):
        assert (table, method) == ("material_revisions", "POST")
        posted.append(payload)
        return [{"id": 42, **payload}]

    monkeypatch.setattr(cloud, "_rest", save_revision)
    runner = GenerationJobRunner(cloud)
    try:
        job = runner.submit_job(pid, "intro", lambda: {"content": "新备选", "review_incomplete": True})
    finally:
        runner.executor.shutdown(wait=True)
    reopened = SupabaseStore("https://example.invalid", "test", tmp_path)
    monkeypatch.setattr(reopened, "get_project", cloud.get_project)
    assert reopened._job_store.get_project(pid) is None
    assert reopened.get_section_version(legacy["id"]) == legacy
    saved = reopened.get_generation_job(job["id"])
    assert saved["status"] == "completed" and saved["result"]["alternative_version_id"] == "42"
    assert [v["content"] for v in posted] == ["新备选"]


def test_delete_before_archiving_chat_replacement(local, monkeypatch):
    _, client, store, pid = local
    base = f"/api/projects/{pid}"
    store.update_project(pid, outline=[{"id": "intro", "title": "项目目的"}], sections={"intro": "学生原文"})
    store.add_message(pid, "assistant", '<WritingBlock id="draft" variant="document">## 项目目的\n\n对话草稿。</WritingBlock>')
    preview = client.get(base + "/chat-drafts").raise_for_status().json()
    item, = preview["items"]
    assert item["section_id"] == "intro" and item["conflict"]
    body = {"snapshot": preview["snapshot"], "items": [{"id": item["id"], "replace_existing": True}]}

    save = store.save_section_version

    def save_during_delete(*args, **kwargs):
        assert kwargs["source"] == "before_chat_replacement"
        assert client.delete(base).raise_for_status().json()["deleted"]
        return save(*args, **kwargs)

    monkeypatch.setattr(store, "save_section_version", save_during_delete)
    assert client.post(base + "/chat-drafts/confirm", json=body).status_code == 404
    assert client.get(base).status_code == 404
    assert not store.list_section_versions(pid, "intro")
