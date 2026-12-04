"""Delete projects through the gateway while chapter jobs and durable receipts still exist."""
import os
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import httpx
import pytest

from test_java_chapter_worker import model_response, model_server
from test_workbench import password, project_with_material, running_workbench, submit
from java_chapter_worker import deliver, run_once, save_receipt, try_deliver


def claim(worker, job):
    task = worker.post("/internal/chapters/claim").raise_for_status().json()
    assert task["id"] == job
    return task


def draft(text):
    return {"content": text, "usage_events": [{"model": "fixture", "total_tokens": 7}]}


def assert_ledger(student, store, limit, states):
    with store.connect() as db:
        assert dict(db.execute("SELECT job_id,state FROM java_chapter_quota")) == states
    entries = list(states.values())
    assert student.get("/api/innovation/quota").raise_for_status().json() == {
        "limit": limit, "held": entries.count("held"), "spent": entries.count("spent"),
    }


def assert_deleted(student, store, base, job):
    assert student.get(base).status_code == 404
    assert student.get(f"{base}/sections/six/jobs/{job}").status_code == 404
    assert student.get(base + "/chapter-jobs/active").raise_for_status().json() == {"jobs": []}
    with store.connect() as db:
        for table in ("java_chapter_jobs", "java_chapter_requests", "section_versions", "token_usages"):
            assert not db.execute(f"SELECT 1 FROM {table} WHERE project_id=?", (base.split("/")[-1],)).fetchone(), table


def test_delete_mixed_jobs_then_restart_and_drain_receipts(tmp_path, password):
    spool = tmp_path / "chapter-receipts"
    spool.mkdir()
    with running_workbench(tmp_path, password, limit=6) as (student, worker, store):
        old = project_with_material(student)
        live = project_with_material(student)
        queued = project_with_material(student)
        old_chapter = old + "/sections/six"
        student.put(old + "/outline", json={"outline": [
            {"id": "six", "title": "研究方法"}, {"id": "review", "title": "待核对"}, {"id": "queued", "title": "进度"},
        ]}).raise_for_status()

        spent = submit(student, old_chapter, "first")
        task = claim(worker, spent)
        save_receipt(spool, task, "completed", draft("已结算正文"))

        # Drop the acknowledgement only after the real gateway has committed the receipt.
        def lose_ack(response):
            assert response.status_code == 204
            raise httpx.ReadError("lost finish acknowledgement", request=response.request)

        worker.event_hooks["response"].append(lose_ack)
        try:
            try_deliver(worker, spool / f"{spent}.json")
        finally:
            worker.event_hooks["response"].remove(lose_ack)
        assert student.get(old).raise_for_status().json()["sections"]["six"] == "已结算正文"
        assert store.get_token_stats(task["project_id"])["grand_total_tokens"] == 7

        running = submit(student, old_chapter, "again")
        save_receipt(spool, claim(worker, running), "completed", draft("尚未投递的旧稿"))
        review = submit(student, old + "/sections/review", "review")
        save_receipt(spool, claim(worker, review), "needs_review", {})
        deliver(worker, spool / f"{review}.json")

        # A valid receipt and pending work for surviving projects share the recovery pass.
        live_receipt = submit(student, live + "/sections/six", "first")
        save_receipt(spool, claim(worker, live_receipt), "completed", draft("保留项目的正文"))
        pending = submit(student, old + "/sections/queued", "queued")
        live_next = submit(student, queued + "/sections/six", "first")
        states = {spent: "spent", running: "held", review: "held", pending: "held", live_receipt: "held", live_next: "held"}
        assert_ledger(student, store, 6, states)

        assert student.delete(old).raise_for_status().json() == {"deleted": True}
        states.update({running: "released", review: "released", pending: "released"})
        assert_ledger(student, store, 6, states)
        assert_deleted(student, store, old, spent)

    with running_workbench(tmp_path, password, limit=6) as (student, worker, store):
        assert_ledger(student, store, 6, states)
        assert_deleted(student, store, old, spent)
        assert {p.stem for p in spool.glob("*.json")} == {spent, running, live_receipt}
        responses = []
        worker.event_hooks["response"].append(lambda r: responses.append((r.request.url.path, r.status_code)))
        generated = []

        def generate(task, _folder):
            generated.append((task["project_id"], task["id"]))
            return draft("保留项目的下一节")

        assert run_once(worker, spool, generate)
        assert not list(spool.iterdir())
        assert not run_once(worker, spool, generate)
        assert generated == [(queued.split("/")[-1], live_next)]
        assert sorted(responses) == sorted([
            (f"/internal/chapters/{spent}/finish", 404), (f"/internal/chapters/{running}/finish", 404),
            (f"/internal/chapters/{live_receipt}/finish", 204), (f"/internal/chapters/{live_next}/finish", 204),
            ("/internal/chapters/claim", 200), ("/internal/chapters/claim", 204),
        ])
        states.update({live_receipt: "spent", live_next: "spent"})
        assert_ledger(student, store, 6, states)
        assert_deleted(student, store, old, spent)
        for base, job, content in ((live, live_receipt, "保留项目的正文"), (queued, live_next, "保留项目的下一节")):
            assert student.get(base).raise_for_status().json()["sections"]["six"] == content
            assert store.get_token_stats(base.split("/")[-1])["grand_total_tokens"] == 7
            versions = student.get(f"{base}/sections/six/versions").raise_for_status().json()["versions"]
            assert [(v["id"], v["content"]) for v in versions] == [(job, content)]


def test_delete_during_background_generation_reuses_only_the_released_slot(tmp_path, password, monkeypatch):
    claimed, resume = Event(), Event()
    spool = tmp_path / "chapter-receipts"
    calls = []

    def respond(handler, payload):
        model = payload["model"]
        calls.append(model)
        if model == "old-model":
            claimed.set()
            assert resume.wait(30)
        model_response(handler, model + " 生成的草稿", done_reason="length")

    with model_server(monkeypatch, respond), running_workbench(
        tmp_path, password, ollama_host=os.environ["OLLAMA_HOST"],
    ) as (student, worker, store):
        old = project_with_material(student)
        live = project_with_material(student)
        job = submit(student, old + "/sections/six", "same-key", "old-model")
        try:
            assert claimed.wait(15)
            assert student.delete(old).raise_for_status().json() == {"deleted": True}
            other = submit(student, live + "/sections/six", "same-key", "live-model")
            assert_ledger(student, store, 1, {job: "released", other: "held"})
        finally:
            resume.set()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            status = student.get(f"{live}/sections/six/jobs/{other}").raise_for_status().json()
            if status["status"] == "completed" and not list(spool.glob("*.json")):
                break
            time.sleep(0.1)
        else:
            pytest.fail(f"background worker did not settle the surviving job: {status}")
        assert status["result"]["content"] == "live-model 生成的草稿"
        assert calls == ["old-model", "live-model"]
        assert not list(spool.glob("*.rejected"))
        assert_deleted(student, store, old, job)
        assert_ledger(student, store, 1, {job: "released", other: "spent"})
        assert store.get_token_stats(live.split("/")[-1])["grand_total_tokens"] == 12
        assert worker.post("/internal/chapters/claim").status_code == 204


def test_claim_racing_delete_can_still_claim_the_surviving_job_once(tmp_path, password):
    with running_workbench(tmp_path, password, limit=2) as (student, worker, store):
        old = project_with_material(student)
        live = project_with_material(student)
        removed = submit(student, old + "/sections/six", "first")
        surviving = submit(student, live + "/sections/six", "first")
        start = Barrier(2, timeout=10)

        def poll():
            start.wait()
            return worker.post("/internal/chapters/claim").raise_for_status().json()

        with ThreadPoolExecutor(max_workers=1) as pool:
            polling = pool.submit(poll)
            start.wait()
            assert student.delete(old).raise_for_status().json() == {"deleted": True}
            task = polling.result(timeout=30)

        if task["id"] == removed:
            # Claim committed first. The old attempt can no longer settle.
            save_receipt(tmp_path, task, "completed", draft("迟到的回执"))
            path = tmp_path / f"{removed}.json"
            deliver(worker, path)
            assert not path.exists()
            task = claim(worker, surviving)
        assert (task["id"], task["project_id"]) == (surviving, live.split("/")[-1])
        assert worker.post("/internal/chapters/claim").status_code == 204
        assert_ledger(student, store, 2, {removed: "released", surviving: "held"})
        assert_deleted(student, store, old, removed)
