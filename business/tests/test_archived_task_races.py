"""Real Chrome and gateway regressions for removed chapters with outstanding jobs."""
import uuid

import pytest

from test_chapter_ui import (
    action, archived_task, claim, expect, open_drafts, page, project,
    remove_running_chapter, save_outline, settle, submitted,
)
from test_workbench import password, workbench


def expire(store, job):
    with store.connect() as db:
        db.execute("UPDATE java_chapter_jobs SET deadline=0 WHERE id=?", (job["id"],))


@pytest.fixture
def archived(page, workbench):
    student, worker, store = workbench
    other = project(student, "对照项目")
    pid = project(student, "目录外任务")
    job = remove_running_chapter(page, student, worker, pid)
    expire(store, job)
    row = archived_task(page)
    row.get_by_role("button", name="查看任务状态").click()
    expect(row.get_by_role("button", name="关闭任务并释放预留")).to_be_visible()
    return pid, other, job


def hold_responses(page, *paths):
    # Let Chrome finish each real HTTP request. Delay only delivery of the first matching response to the UI.
    page.evaluate("""paths => {
        const waiting = new Set(paths);
        const fetch = window.fetch.bind(window);
        window.heldChapterResponses = {};
        window.fetch = async (...args) => {
            const input = args[0] instanceof Request ? args[0].url : args[0];
            const url = new URL(input, location.href);
            const path = url.pathname + url.search;
            if (!waiting.delete(path)) return fetch(...args);
            const response = await fetch(...args);
            const body = await response.clone().json();
            await new Promise(resume => { window.heldChapterResponses[path] = { body, resume }; });
            return response;
        };
    }""", list(paths))


def held_body(page, path):
    page.wait_for_function("path => Boolean(window.heldChapterResponses[path])", arg=path)
    return page.evaluate("path => window.heldChapterResponses[path].body", path)


def deliver_response(page, path):
    page.evaluate("path => window.heldChapterResponses[path].resume()", path)


def confirm_release(page):
    page.once("dialog", lambda dialog: dialog.accept())
    archived_task(page).get_by_role("button", name="关闭任务并释放预留").click()


def test_archived_row_releases_current_job_and_preserves_original_for_restored_editor(page, workbench, archived):
    student, worker, store = workbench
    pid, other, original = archived
    base = f"/api/projects/{pid}"
    chapter = base + "/sections/second"
    outline = student.get(base).raise_for_status().json()["outline"]
    submissions = submitted(page)
    # A request for more material leaves a real result to recover and frees the only slot.
    original_content = "请补充观察记录。"
    worker.post(f"/internal/chapters/{original['id']}/finish", headers={"X-Job-Attempt": original["attempt"]},
                json={"receipt": str(uuid.uuid4()), "outcome": "completed",
                      "result": {"content": original_content, "requires_student_input": True}}).raise_for_status()
    restored = [outline[0], {"id": "second", "title": "研究方法"}, *outline[1:]]
    student.put(base + "/outline", json={"outline": restored}).raise_for_status()
    student.post(chapter + "/generate", json={}).raise_for_status()
    replacement = claim(worker)
    assert replacement["id"] != original["id"]
    student.put(base + "/outline", json={"outline": outline}).raise_for_status()
    expire(store, replacement)

    open_drafts(page, student, other)
    with page.expect_response(lambda r: r.url.endswith(base + "/chapter-jobs/active")) as listing:
        open_drafts(page, student, pid)
    assert [job["id"] for job in listing.value.json()["jobs"]] == [replacement["id"]]
    row = archived_task(page)
    expect(row.get_by_role("button", name="查看任务状态")).to_have_attribute("title", "查询原任务 " + replacement["id"])
    with page.expect_response(lambda r: "/cancel?" in r.url) as receipt:
        confirm_release(page)
    assert receipt.value.ok and receipt.value.json()["job"]["id"] == replacement["id"]
    expect(row).to_have_count(0)
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 1 次 · 预留 0 次")
    assert student.get(base + "/chapter-jobs/active").json() == {"jobs": []}

    page.locator('[data-target="outline-panel"]').click()
    page.get_by_text("已移出的章节", exact=True).click()
    page.get_by_role("button", name="恢复「研究方法」").click()
    save_outline(page)
    with page.expect_response(lambda r: r.url.endswith("/jobs/" + original["id"])) as original_result:
        action(page, "second", "查看上次生成任务").click()
    assert original_result.value.json()["result"]["content"] == original_content
    assert submissions == []


def test_archived_older_status_cannot_restore_release_after_conflict(page, workbench, archived):
    student, worker, _ = workbench
    pid, _, job = archived
    chapter = f"/api/projects/{pid}/sections/second"
    path = f"{chapter}/jobs/{job['id']}"
    row = archived_task(page)
    lookup = row.get_by_role("button", name="查看任务状态")
    release = row.get_by_role("button", name="关闭任务并释放预留")
    active = f"/api/projects/{pid}/chapter-jobs/active"
    hold_responses(page, path, active)
    lookup.click()
    assert held_body(page, path)["status"] == "needs_review"
    expect(lookup).to_be_disabled()
    settle(worker, job, "关闭前已交付的研究方法")
    with page.expect_response(lambda r: "/cancel?" in r.url) as conflict:
        confirm_release(page)
    assert conflict.value.status == 409
    expect(release).to_be_hidden()
    # Keep the row mounted until the old status handler's finally block has run.
    deliver_response(page, path)
    expect(lookup).to_be_enabled()
    expect(release).to_be_hidden()
    assert held_body(page, active) == {"jobs": []}
    deliver_response(page, active)
    expect(row).to_have_count(0)
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 0 次 · 预留 0 次")
    assert student.get(path).json()["status"] == "completed"
    assert [v["id"] for v in student.get(chapter + "/versions").json()["versions"]] == [job["id"]]


def test_archived_release_ack_arriving_in_other_project_clears_only_original_hold(page, workbench, archived):
    student, worker, _ = workbench
    pid, other, job = archived
    base = f"/api/projects/{pid}"
    path = f"{base}/sections/second/jobs/{job['id']}/cancel?release_uncertain=true"
    original_button = archived_task(page).get_by_role("button", name="关闭任务并释放预留").element_handle()
    hold_responses(page, path)
    confirm_release(page)
    assert held_body(page, path)["job"]["status"] == "cancelled"
    other_chapter = f"/api/projects/{other}/sections/second"
    student.post(other_chapter + "/generate", json={}).raise_for_status()
    other_job = claim(worker)
    open_drafts(page, student, other)
    expect(action(page, "second", "查看上次生成任务")).to_be_visible()
    deliver_response(page, path)
    page.wait_for_function("button => !button.disabled", arg=original_button)
    expect(action(page, "second", "查看上次生成任务")).to_be_visible()
    expect(page.locator("#toast")).not_to_contain_text("已关闭本次任务")
    with page.expect_response(lambda r: r.url.endswith(base + "/chapter-jobs/active")) as listing:
        open_drafts(page, student, pid)
    assert listing.value.json() == {"jobs": []}
    expect(archived_task(page)).to_have_count(0)
    expect(page.locator("#batchGenerateSectionsBtn")).to_have_text("⚡ 批量生成所有章节")
    assert student.get(other_chapter + "/jobs/" + other_job["id"]).json()["status"] == "running"
    assert student.get("/api/innovation/quota").json() == {"limit": 1, "held": 1, "spent": 0}


def test_archived_release_finishes_after_return_to_original_project(page, workbench, archived):
    student, _, _ = workbench
    pid, other, job = archived
    base = f"/api/projects/{pid}"
    path = f"{base}/sections/second/jobs/{job['id']}/cancel?release_uncertain=true"
    delayed = []
    page.route("**" + path, lambda route: delayed.append(route), times=1)
    with page.expect_request(lambda r: r.url.endswith(path)):
        confirm_release(page)
    open_drafts(page, student, other)
    open_drafts(page, student, pid)
    row = archived_task(page)
    expect(row.get_by_role("button", name="关闭任务并释放预留")).to_be_visible()
    with page.expect_response(lambda r: r.url.endswith(path)) as receipt:
        delayed[0].continue_()
    assert receipt.value.json()["job"]["id"] == job["id"]
    expect(row).to_have_count(0)
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 1 次 · 预留 0 次")
    assert student.get(base + "/chapter-jobs/active").json() == {"jobs": []}
