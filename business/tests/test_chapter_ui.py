"""Chapter recovery through the workbench UI, real gateway and disposable SQLite workspace."""
import os
import shutil
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from test_workbench import password, workbench  # shared temporary-server fixtures

playwright = pytest.importorskip("playwright.sync_api")
expect = playwright.expect


@pytest.fixture
def page(workbench, password):
    student, _, _ = workbench
    origin = str(student.base_url)
    with playwright.sync_playwright() as pw:
        chrome = (os.environ.get("STARDUST_TEST_CHROME") or shutil.which("google-chrome")
                  or shutil.which("chromium") or pw.chromium.executable_path)
        if not Path(chrome).is_file():
            pytest.skip("set STARDUST_TEST_CHROME to a Chrome executable")
        browser = pw.chromium.launch(executable_path=chrome)
        context = browser.new_context(http_credentials={"username": "student", "password": password},
                                      viewport={"width": 1440, "height": 960}, service_workers="block")
        context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
        # Model availability is unrelated to these tests; never probe a user's Ollama.
        context.route("**/health", lambda r: r.fulfill(json={"status": "ok", "ollama_available": False}))
        context.add_init_script("localStorage.setItem('stardust_onboarding_dismissed','1')")
        tab = context.new_page()
        tab.set_default_timeout(8000)
        yield tab
        browser.close()


def project(student, title, skill="innovation-research"):
    pid = student.post("/api/projects", json={"title": title, "skill_id": skill}).raise_for_status().json()["id"]
    outline = [{"id": sid, "title": name} for sid, name in
               (("first", "项目背景"), ("second", "研究方法"), ("last", "经费预算"))]
    student.put(f"/api/projects/{pid}/outline", json={"outline": outline}).raise_for_status()
    return pid


def open_drafts(page, student, pid):
    if page.url == "about:blank":
        page.goto(str(student.base_url), wait_until="domcontentloaded")
    page.locator(f'.project-item[data-id="{pid}"]').click()
    expect(page.locator("#projectHeading")).to_have_text(student.get(f"/api/projects/{pid}").json()["title"])
    page.locator('[data-target="draft-panel"]').click()


def action(page, sid, name):
    return page.locator("#draft-sec-" + sid).get_by_role("button", name=name, exact=True)


def submitted(page):
    requests = []
    def record(request):
        if request.method == "POST" and request.url.endswith("/generate"):
            requests.append((urlsplit(request.url).path, request.headers.get("idempotency-key")))
    page.on("request", record)
    return requests


def settle(worker, task, content):
    worker.post(f"/internal/chapters/{task['id']}/finish", headers={"X-Job-Attempt": task["attempt"]},
                json={"receipt": str(uuid.uuid4()), "outcome": "completed",
                      "result": {"content": content}}).raise_for_status()


def claim(worker):
    return worker.post("/internal/chapters/claim").raise_for_status().json()


def test_old_view_cannot_consume_the_reopened_chapters_result(page, workbench):
    student, worker, _ = workbench
    a, b = project(student, "项目甲"), project(student, "项目乙", "national-scholarship")
    open_drafts(page, student, a)
    requests = submitted(page)
    held = []
    # Deliver a completed status to the old editor only after the replacement is on screen.
    page.route("**/sections/second/jobs/*", lambda route: held.append(route), times=1)
    with page.expect_request(lambda r: "/sections/second/jobs/" in r.url):
        action(page, "second", "生成草稿").click()
    open_drafts(page, student, b)
    expect(page.locator("#javaChapterQuota")).to_be_hidden()
    open_drafts(page, student, a)
    lookup = action(page, "second", "查看上次生成任务")
    expect(lookup).to_be_visible()
    task = claim(worker)
    settle(worker, task, "原任务交付的第二章")
    with page.expect_response(lambda r: r.url.endswith(task["id"])):
        held[0].fulfill(response=held[0].fetch())
    lookup.click()
    expect(page.locator("#draft-sec-second textarea")).to_have_value("原任务交付的第二章")
    expect(action(page, "second", "生成草稿")).to_be_enabled()
    assert len(requests) == 1
    assert student.get("/api/innovation/quota").json() == {"limit": 1, "spent": 1, "held": 0}


@pytest.mark.parametrize("lost_ack", [False, True], ids=["known-job", "lost-submit-response"])
def test_refresh_then_batch_recovers_only_the_submitted_chapter(page, workbench, lost_ack):
    student, worker, _ = workbench
    pid = project(student, "批量恢复")
    open_drafts(page, student, pid)
    requests = submitted(page)
    chapter = f"/api/projects/{pid}/sections/second"
    if lost_ack:
        def lose_response(route):
            assert route.fetch().status == 202
            route.abort()
        page.route("**" + chapter + "/generate", lose_response, times=1)
        action(page, "second", "生成草稿").click()
        expect(action(page, "second", "查看上次生成任务")).to_be_enabled()
    else:
        with page.expect_request(lambda r: chapter + "/jobs/" in r.url):
            action(page, "second", "生成草稿").click()
    page.reload(wait_until="domcontentloaded")
    page.locator('[data-target="draft-panel"]').click()
    task = claim(worker)
    settle(worker, task, "第二章的原始结果")
    page.get_by_role("button", name="查看待确认的章节任务").click()
    expect(page.locator("#draft-sec-second textarea")).to_have_value("第二章的原始结果")
    expect(page.locator("#batchGenerateSectionsBtn")).to_have_text("⚡ 批量生成所有章节")
    assert requests[0][1]
    assert requests == [(chapter + "/generate", requests[0][1])] * (2 if lost_ack else 1)
    assert student.get("/api/innovation/quota").json()["spent"] == 1


@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
def test_quota_rejection_refreshes_the_badge_even_with_an_older_response_in_flight(page, workbench, batch):
    student, worker, _ = workbench
    pid = project(student, "额度刷新")
    open_drafts(page, student, pid)
    badge = page.locator("#javaChapterQuota")
    expect(badge).to_have_text("本地生成剩余 1 次 · 预留 0 次")
    delayed = []
    old = student.get("/api/innovation/quota").raise_for_status().json()
    page.route("**/api/innovation/quota", lambda route: delayed.append(route), times=1)
    with page.expect_request(lambda r: r.url.endswith("/api/innovation/quota")):
        page.locator(f'.project-item[data-id="{pid}"]').click()
    # A second client uses the last slot while the on-screen quota still says one.
    student.post(f"/api/projects/{pid}/sections/last/generate", json={}).raise_for_status()
    settle(worker, claim(worker), "其他窗口已经完成的章节")
    button = page.locator("#batchGenerateSectionsBtn") if batch else action(page, "first", "生成草稿")
    with page.expect_response(lambda r: r.url.endswith("/first/generate") and r.status == 402):
        button.click()
    expect(badge).to_have_text("本地生成剩余 0 次 · 预留 0 次")
    assert old["spent"] == 0
    with page.expect_request_finished(lambda r: r.url.endswith("/api/innovation/quota")):
        delayed[0].fulfill(json=old)
    expect(page.locator("#toast")).to_contain_text("次数已用完")
    expect(badge).to_have_text("本地生成剩余 0 次 · 预留 0 次")


def test_release_requires_confirmation_targets_original_job_and_allows_new_generation(page, workbench):
    student, worker, store = workbench
    pid = project(student, "释放原任务")
    chapter = f"/api/projects/{pid}/sections/second"
    open_drafts(page, student, pid)
    requests = submitted(page)
    with page.expect_request(lambda r: chapter + "/jobs/" in r.url):
        action(page, "second", "生成草稿").click()
    original = claim(worker)
    with store.connect() as db:
        db.execute("UPDATE java_chapter_jobs SET deadline=0 WHERE id=?", (original["id"],))
    release = action(page, "second", "关闭任务并释放预留")
    expect(release).to_be_visible()
    page.reload(wait_until="domcontentloaded")
    page.locator('[data-target="draft-panel"]').click()
    expect(release).to_be_visible()
    expect(action(page, "first", "关闭任务并释放预留")).to_be_hidden()
    dialogs, cancels = [], []
    def dismiss(dialog):
        dialogs.append(dialog.message)
        dialog.dismiss()
    page.on("request", lambda r: cancels.append(r.url) if "/cancel?" in r.url else None)
    page.once("dialog", dismiss)
    release.click()
    assert "研究方法" in dialogs[0] and "仍在执行" in dialogs[0] and "不会被采纳" in dialogs[0]
    assert not cancels
    assert student.get("/api/innovation/quota").json()["held"] == 1
    page.once("dialog", lambda dialog: dialog.accept())
    release.click()
    expect(release).to_be_hidden()
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 1 次 · 预留 0 次")
    assert cancels == [f"{student.base_url}{chapter}/jobs/{original['id']}/cancel?release_uncertain=true"]
    assert student.get(f"{chapter}/jobs/{original['id']}").json()["status"] == "cancelled"
    assert len(requests) == 1
    with page.expect_response(lambda r: r.url.endswith(chapter + "/generate") and r.status == 202):
        action(page, "second", "生成草稿").click()
    new = claim(worker)
    assert new["id"] != original["id"] and requests[0][1] != requests[1][1]
    settle(worker, original, "原任务迟到的正文")
    settle(worker, new, "学生确认重新生成的正文")
    expect(page.locator("#draft-sec-second textarea")).to_have_value("学生确认重新生成的正文")
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 0 次 · 预留 0 次")
    versions = student.get(chapter + "/versions").json()["versions"]
    assert [version["id"] for version in versions] == [new["id"]]


def test_batch_lookup_shares_a_single_submission_while_its_ack_is_in_flight(page, workbench):
    student, worker, _ = workbench
    pid = project(student, "同时查看")
    open_drafts(page, student, pid)
    requests = submitted(page)
    held = []
    page.route("**/second/generate", lambda route: held.append(route), times=1)
    with page.expect_request(lambda r: r.url.endswith("/second/generate")):
        action(page, "second", "生成草稿").click()
    page.get_by_role("button", name="查看待确认的章节任务").click()
    expect(page.locator("#batchProgressText")).to_contain_text("正在查询 [1/1]")
    with page.expect_request(lambda r: "/second/jobs/" in r.url):
        held[0].continue_()
    settle(worker, claim(worker), "两个入口共同查看的结果")
    expect(page.locator("#draft-sec-second textarea")).to_have_value("两个入口共同查看的结果")
    expect(page.locator("#batchGenerateSectionsBtn")).to_have_text("⚡ 批量生成所有章节")
    assert len(requests) == 1


def test_completion_before_release_keeps_result_available_for_lookup(page, workbench):
    student, worker, store = workbench
    pid = project(student, "回执先到")
    open_drafts(page, student, pid)
    requests = submitted(page)
    with page.expect_request(lambda r: "/second/jobs/" in r.url):
        action(page, "second", "生成草稿").click()
    task = claim(worker)
    with store.connect() as db:
        db.execute("UPDATE java_chapter_jobs SET deadline=0 WHERE id=?", (task["id"],))
    release = action(page, "second", "关闭任务并释放预留")
    expect(release).to_be_visible()
    settle(worker, task, "关闭前已交付的结果")
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response(lambda r: "/cancel?" in r.url and r.status == 409):
        release.click()
    expect(release).to_be_hidden()
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 0 次 · 预留 0 次")
    action(page, "second", "查看上次生成任务").click()
    expect(page.locator("#draft-sec-second textarea")).to_have_value("关闭前已交付的结果")
    assert len(requests) == 1
