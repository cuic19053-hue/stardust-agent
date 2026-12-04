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


def isolated_page(browser, student, password):
    origin = str(student.base_url)
    context = browser.new_context(http_credentials={"username": "student", "password": password},
                                  viewport={"width": 1440, "height": 960}, service_workers="block")
    context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(origin + "/") else r.abort())
    # Model availability is unrelated to these tests; never probe a user's Ollama.
    context.route("**/health", lambda r: r.fulfill(json={"status": "ok", "ollama_available": False}))
    context.add_init_script("localStorage.setItem('stardust_onboarding_dismissed','1')")
    tab = context.new_page()
    tab.set_default_timeout(8000)
    return tab


@pytest.fixture
def page(workbench, password):
    with playwright.sync_playwright() as pw:
        chrome = (os.environ.get("STARDUST_TEST_CHROME") or shutil.which("google-chrome")
                  or shutil.which("chromium") or pw.chromium.executable_path)
        if not Path(chrome).is_file():
            pytest.skip("set STARDUST_TEST_CHROME to a Chrome executable")
        browser = pw.chromium.launch(executable_path=chrome)
        yield isolated_page(browser, workbench[0], password)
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
        if request.method == "POST" and request.url.endswith(("/generate", "/jobs")):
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
    with page.expect_response(lambda r: r.url.endswith("/chapter-jobs/active") and r.ok) as listing:
        page.reload(wait_until="domcontentloaded")
    assert listing.value.json()["jobs"][0]["section_id"] == "second"
    page.locator('[data-target="draft-panel"]').click()
    task = claim(worker)
    settle(worker, task, "第二章的原始结果")
    page.get_by_role("button", name="查看待确认的章节任务").click()
    expect(page.locator("#draft-sec-second textarea")).to_have_value("第二章的原始结果")
    expect(page.locator("#batchGenerateSectionsBtn")).to_have_text("⚡ 批量生成所有章节")
    assert requests[0][1]
    assert requests == [(chapter + "/generate", requests[0][1])]
    assert student.get("/api/innovation/quota").json()["spent"] == 1


@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
def test_quota_rejection_refreshes_the_badge_even_with_an_older_response_in_flight(page, workbench, batch):
    student, worker, _ = workbench
    other = project(student, "另一窗口的项目")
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
    student.post(f"/api/projects/{other}/sections/last/generate", json={}).raise_for_status()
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


@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
def test_closed_tab_recovers_in_fresh_context_with_different_provider(page, workbench, password, batch):
    student, worker, _ = workbench
    pid = project(student, "关闭后继续")
    browser = page.context.browser
    open_drafts(page, student, pid)
    with page.expect_request(lambda r: "/second/jobs/" in r.url):
        action(page, "second", "生成草稿").click()
    page.context.close()

    tab = isolated_page(browser, student, password)
    tab.add_init_script("""sessionStorage.setItem('innovation-proposal-agent-llm-config',
        JSON.stringify({provider:'openai_compatible', model:'different-test-model'}))""")
    requests = submitted(tab)
    open_drafts(tab, student, pid)
    lookup = action(tab, "second", "查看上次生成任务")
    expect(lookup).to_be_visible()
    assert tab.evaluate("JSON.parse(sessionStorage.getItem('innovation-proposal-agent-llm-config')).provider") == "openai_compatible"
    task = claim(worker)
    # The job disappears from the active list before the user opens the result.
    settle(worker, task, "原标签页的正文")
    assert student.get(f"/api/projects/{pid}/chapter-jobs/active").json() == {"jobs": []}
    if batch:
        lookup = tab.get_by_role("button", name="查看待确认的章节任务")
    with tab.expect_response(lambda r: r.url.endswith(task["id"]) and r.request.method == "GET"):
        lookup.click()
    expect(tab.locator("#draft-sec-second textarea")).to_have_value("原标签页的正文")
    expect(tab.locator("#draft-sec-first textarea")).to_have_value("")
    expect(tab.locator("#draft-sec-last textarea")).to_have_value("")
    assert requests == []


def test_discovery_and_poll_failures_only_retry_reads(page, workbench):
    student, worker, _ = workbench
    pid = project(student, "恢复请求中断")
    chapter = f"/api/projects/{pid}/sections/second"
    student.post(chapter + "/generate", json={}).raise_for_status()
    requests = submitted(page)
    path = "**/chapter-jobs/active"
    page.route(path, lambda route: route.fulfill(status=503, json={"detail": "暂忙"}))
    open_drafts(page, student, pid)
    retry = "重试查询已有章节任务"
    expect(action(page, "first", retry)).to_be_visible()
    page.locator("#batchGenerateSectionsBtn").click()
    expect(page.locator("#batchGenerateSectionsBtn")).to_have_text(retry)
    page.unroute(path)
    action(page, "first", retry).click()
    lookup = action(page, "second", "查看上次生成任务")
    expect(lookup).to_be_visible()
    task = claim(worker)
    settle(worker, task, "查询恢复后取回的草稿")
    page.route("**/jobs/" + task["id"], lambda r: r.fulfill(status=404, json={"detail": "任务暂不可见"}), times=1)
    lookup.click()
    expect(lookup).to_be_enabled()
    lookup.click()
    expect(page.locator("#draft-sec-second textarea")).to_have_value("查询恢复后取回的草稿")
    assert requests == []


def test_late_active_listing_cannot_revive_an_observed_result(page, workbench):
    student, worker, _ = workbench
    pid = project(student, "迟到的任务列表")
    open_drafts(page, student, pid)
    requests = submitted(page)
    with page.expect_request(lambda r: "/second/jobs/" in r.url):
        action(page, "second", "生成草稿").click()
    task = claim(worker)
    active_url = f"/api/projects/{pid}/chapter-jobs/active"
    stale = student.get(active_url).raise_for_status().json()
    assert stale["jobs"][0]["id"] == task["id"]
    delayed = []
    page.route("**" + active_url, lambda r: delayed.append(r), times=1)
    with page.expect_request(lambda r: r.url.endswith(active_url)):
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    settle(worker, task, "已经取回的稿件")
    expect(page.locator("#draft-sec-second textarea")).to_have_value("已经取回的稿件")
    with page.expect_request_finished(lambda r: r.url.endswith(active_url)):
        delayed[0].fulfill(json=stale)
    expect(action(page, "second", "生成草稿")).to_be_visible()
    expect(page.locator("#batchGenerateSectionsBtn")).to_have_text("⚡ 批量生成所有章节")
    assert len(requests) == 1


def test_other_project_listing_arrives_after_switch(page, workbench):
    student, worker, _ = workbench
    a, b = project(student, "切换前"), project(student, "切换后")
    student.post(f"/api/projects/{a}/sections/second/generate", json={}).raise_for_status()
    task = claim(worker)
    url = f"/api/projects/{a}/chapter-jobs/active"
    old = student.get(url).raise_for_status().json()
    requests = submitted(page)
    delayed = []
    page.route("**" + url, lambda r: delayed.append(r))
    open_drafts(page, student, a)
    expect(action(page, "second", "正在查询已有章节任务…")).to_be_visible()
    open_drafts(page, student, b)
    settle(worker, task, "已在原项目交付")
    for route in delayed:
        route.fulfill(json=old)
    page.unroute("**" + url)
    expect(action(page, "second", "生成草稿")).to_be_visible()
    open_drafts(page, student, a)
    expect(action(page, "second", "生成草稿")).to_be_visible()
    expect(page.locator("#draft-sec-second textarea")).to_have_value("已在原项目交付")
    assert not requests


def test_key_only_batch_never_replays_an_unconfirmed_submission(page, workbench):
    student, worker, _ = workbench
    pid = project(student, "仅剩请求编号")
    chapter = f"/api/projects/{pid}/sections/second"
    open_drafts(page, student, pid)
    requests = submitted(page)

    def lose_ack(route):
        response = route.fetch()
        assert response.status == 202
        route.abort()

    page.route("**" + chapter + "/generate", lose_ack, times=1)
    action(page, "second", "生成草稿").click()
    expect(action(page, "second", "查看上次生成任务")).to_be_enabled()
    settle(worker, claim(worker), "回执丢失前已登记的任务")
    page.add_init_script("""sessionStorage.setItem('innovation-proposal-agent-llm-config',
        JSON.stringify({provider:'openai_compatible', model:'other-provider'}))""")
    with page.expect_response(lambda r: r.url.endswith("/chapter-jobs/active")) as listing:
        page.reload(wait_until="domcontentloaded")
    assert listing.value.json() == {"jobs": []}
    page.locator('[data-target="draft-panel"]').click()
    page.get_by_role("button", name="查看待确认的章节任务").click()
    expect(page.locator("#toast")).to_contain_text("只保留了请求编号")
    assert len(requests) == 1
    lookup = action(page, "second", "查看上次生成任务")
    prompts = []
    def answer(dialog):
        prompts.append(dialog.message)
        if len(prompts) == 1:
            dialog.dismiss()
        else:
            dialog.accept()
    page.on("dialog", answer)
    with page.expect_event("dialog"):
        lookup.click()
    assert len(requests) == 1
    with page.expect_response(lambda r: r.url.endswith(chapter + "/jobs") and r.status == 202):
        lookup.click()
    assert len(prompts) == 2
    expect(action(page, "second", "生成草稿")).to_be_enabled()
    assert requests == [(chapter + "/generate", requests[0][1]), (chapter + "/jobs", requests[0][1])]
    assert student.get("/api/innovation/quota").json()["spent"] == 1


def test_local_known_job_is_not_replaced_by_another_active_job_in_same_chapter(page, workbench):
    student, worker, _ = workbench
    pid = project(student, "同一章的两个任务")
    chapter = f"/api/projects/{pid}/sections/second"
    open_drafts(page, student, pid)
    requests = submitted(page)
    with page.expect_request(lambda r: chapter + "/jobs/" in r.url):
        action(page, "second", "生成草稿").click()
    original = claim(worker)
    page.goto("about:blank")
    worker.post(f"/internal/chapters/{original['id']}/finish", headers={"X-Job-Attempt": original["attempt"]},
                json={"receipt": str(uuid.uuid4()), "outcome": "failed", "result": {}}).raise_for_status()
    another = student.post(chapter + "/generate", json={}).raise_for_status().json()["job_id"]
    assert another != original["id"]
    open_drafts(page, student, pid)
    lookup = action(page, "second", "查看上次生成任务")
    with page.expect_response(lambda r: r.url.endswith(original["id"])):
        lookup.click()
    expect(action(page, "second", "生成草稿")).to_be_enabled()
    # A fresh generation click finds the other active task even without reloading the page.
    with page.expect_request(lambda r: r.url.endswith(another) and r.method == "GET"):
        action(page, "second", "生成草稿").click()
    settle(worker, claim(worker), "另一次已登记的任务")
    expect(page.locator("#draft-sec-second textarea")).to_have_value("另一次已登记的任务")
    assert len(requests) == 1


@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
def test_job_finishing_before_first_listing_refreshes_stale_editor_without_submitting(page, workbench, batch):
    student, worker, _ = workbench
    pid = project(student, "任务刚好完成")
    chapter = f"/api/projects/{pid}/sections/second"
    student.post(chapter + "/generate", json={}).raise_for_status()
    task = claim(worker)
    requests = submitted(page)
    url = f"/api/projects/{pid}/chapter-jobs/active"
    def complete_before_query(route):
        settle(worker, task, "取目录后、查任务前到达的正文")
        route.continue_()
    page.route("**" + url, complete_before_query, times=1)
    with page.expect_response(lambda r: r.url.endswith(url)) as listing:
        page.goto(str(student.base_url), wait_until="domcontentloaded")
    assert listing.value.json() == {"jobs": []}
    page.locator('[data-target="draft-panel"]').click()
    expect(page.locator("#draft-sec-second textarea")).to_have_value("")
    button = page.locator("#batchGenerateSectionsBtn") if batch else action(page, "second", "生成草稿")
    button.click()
    expect(page.locator("#draft-sec-second textarea")).to_have_value("取目录后、查任务前到达的正文")
    assert requests == []


def test_new_context_can_release_a_discovered_expired_task(page, workbench):
    student, worker, store = workbench
    pid = project(student, "找回待核对任务")
    chapter = f"/api/projects/{pid}/sections/second"
    student.post(chapter + "/generate", json={}).raise_for_status()
    task = claim(worker)
    with store.connect() as db:
        db.execute("UPDATE java_chapter_jobs SET deadline=0 WHERE id=?", (task["id"],))
    requests = submitted(page)
    open_drafts(page, student, pid)
    release = action(page, "second", "关闭任务并释放预留")
    expect(release).to_be_visible()
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response(lambda r: r.url.endswith(task["id"] + "/cancel?release_uncertain=true") and r.ok):
        release.click()
    expect(release).to_be_hidden()
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 1 次 · 预留 0 次")
    assert requests == []


def save_outline(page):
    with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/outline")) as saved:
        page.locator("#saveOutlineBtn").click()
    assert saved.value.ok
    page.locator('[data-target="draft-panel"]').click()


def remove_running_chapter(page, student, worker, pid):
    open_drafts(page, student, pid)
    with page.expect_request(lambda r: "/second/jobs/" in r.url):
        action(page, "second", "生成草稿").click()
    task = claim(worker)
    page.locator('[data-target="outline-panel"]').click()
    page.locator("#outlineList .outline-row").nth(1).get_by_title("移出目录").click()
    save_outline(page)
    expect(page.locator("#draft-sec-second")).to_have_count(0)
    return task


def archived_task(page):
    return page.locator("#draftSections .draft-section-head").filter(has_text="已移出目录 · 研究方法")


def test_removed_chapter_releases_original_hold_from_fresh_context(page, workbench, password):
    student, worker, store = workbench
    pid = project(student, "移出后的预留")
    browser = page.context.browser
    job = remove_running_chapter(page, student, worker, pid)["id"]
    page.context.close()
    tab = isolated_page(browser, student, password)
    tab.add_init_script("""sessionStorage.setItem('innovation-proposal-agent-llm-config',
        JSON.stringify({provider:'openai_compatible', model:'different-test-model'}))""")
    submissions = submitted(tab)
    project_path = f"/api/projects/{pid}"
    job_path = project_path + "/sections/second/jobs/" + job
    directory_writes, cancels = [], []
    def record(request):
        if request.method == "PUT" and request.url.endswith("/outline"):
            directory_writes.append(request.url)
        if request.method == "POST" and "/cancel?" in request.url:
            cancels.append(request.url)
    tab.on("request", record)
    open_drafts(tab, student, pid)
    row = archived_task(tab)
    lookup = row.get_by_role("button", name="查看任务状态")
    release = row.get_by_role("button", name="关闭任务并释放预留")
    expect(row).to_contain_text("模型生成中")
    expect(lookup).to_have_attribute("title", "查询原任务 " + job)
    expect(release).to_be_hidden()
    with tab.expect_response(lambda r: r.request.method == "GET" and r.url.endswith(job_path)) as status:
        tab.get_by_role("button", name="查看待确认的章节任务").click()
    assert status.value.json()["status"] == "running"
    with store.connect() as db:
        db.execute("UPDATE java_chapter_jobs SET deadline=0 WHERE id=?", (job,))
    with tab.expect_response(lambda r: r.request.method == "GET" and r.url.endswith(job_path)):
        lookup.click()
    expect(row).to_contain_text("结果待核对")
    dialogs = []
    def dismiss(dialog):
        dialogs.append(dialog.message)
        dialog.dismiss()
    tab.once("dialog", dismiss)
    release.click()
    assert all(text in dialogs[0] for text in ("研究方法", job, "仍在执行", "不会被采纳"))
    assert cancels == []
    expect(tab.locator("#javaChapterQuota")).to_contain_text("预留 1 次")
    tab.once("dialog", lambda dialog: dialog.accept())
    release.click()
    expect(row).to_have_count(0)
    expect(tab.locator("#javaChapterQuota")).to_have_text("本地生成剩余 1 次 · 预留 0 次")
    expect(tab.locator("#batchGenerateSectionsBtn")).to_have_text("⚡ 批量生成所有章节")
    assert cancels == [str(student.base_url) + job_path + "/cancel?release_uncertain=true"]
    assert student.get(job_path).json()["status"] == "cancelled"
    assert [s["id"] for s in student.get(project_path).json()["outline"]] == ["first", "last"]
    assert directory_writes == submissions == []


@pytest.mark.parametrize("restore_during_lookup", [False, True], ids=["stay-removed", "restore-during-lookup"])
def test_removed_chapter_completion_is_scoped_to_its_outline_view(page, workbench, restore_during_lookup):
    student, worker, _ = workbench
    pid = project(student, "目录切换期间任务交付")
    submissions = submitted(page)
    task = remove_running_chapter(page, student, worker, pid)
    row = archived_task(page)
    held = []
    job_path = f"/api/projects/{pid}/sections/second/jobs/{task['id']}"
    page.route("**" + job_path, lambda r: held.append(r), times=1)
    with page.expect_request(lambda r: r.url.endswith(job_path)):
        row.get_by_role("button", name="查看任务状态").click()
    settle(worker, task, "移出目录期间交付的原始版本")
    if restore_during_lookup:
        page.locator('[data-target="outline-panel"]').click()
        page.get_by_text("已移出的章节", exact=True).click()
        page.get_by_role("button", name="恢复「研究方法」").click()
        save_outline(page)
        expect(row).to_have_count(0)
    with page.expect_response(lambda r: r.url.endswith(job_path)):
        held[0].fulfill(response=held[0].fetch())
    if restore_during_lookup:
        restored = action(page, "second", "查看上次生成任务")
        with page.expect_response(lambda r: r.request.method == "GET" and r.url.endswith(job_path)):
            restored.click()
        expect(action(page, "second", "生成草稿")).to_be_enabled()
    else:
        expect(row).to_have_count(0)
        expect(page.locator("#toast")).to_contain_text("已移出的章节")
        expect(page.locator("#draft-sec-second")).to_have_count(0)
        outline = student.get(f"/api/projects/{pid}").json()["outline"]
        assert [s["id"] for s in outline] == ["first", "last"]
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 0 次 · 预留 0 次")
    versions = student.get(f"/api/projects/{pid}/sections/second/versions").json()["versions"]
    assert [version["id"] for version in versions] == [task["id"]]
    assert len(submissions) == 1


def test_saving_removed_chapter_rechecks_jobs_started_in_another_window(page, workbench):
    student, worker, _ = workbench
    pid = project(student, "保存目录期间的外部任务")
    base = f"/api/projects/{pid}"
    active = base + "/chapter-jobs/active"
    stale = []
    def delay_first_listing(route):
        response = route.fetch()
        stale.append((route, response))
        page.evaluate("window.firstListingHeld = true")
    page.route("**" + active, delay_first_listing, times=1)
    page.goto(str(student.base_url), wait_until="domcontentloaded")
    # The browser request can fire before the gateway has produced its snapshot.
    page.wait_for_function("window.firstListingHeld === true")
    assert stale[0][1].json() == {"jobs": []}
    submissions = submitted(page)
    student.post(base + "/sections/second/generate", json={}).raise_for_status()
    job = claim(worker)["id"]
    page.locator('[data-target="outline-panel"]').click()
    page.locator("#outlineList .outline-row").nth(1).get_by_title("移出目录").click()
    with page.expect_response(lambda r: r.url.endswith(active)) as listing:
        save_outline(page)
    assert listing.value.json()["jobs"] == [{"id": job, "section_id": "second", "status": "running"}]
    row = archived_task(page)
    expect(row).to_contain_text("模型生成中")
    with page.expect_response(lambda r: r.url.endswith(active)):
        route, response = stale[0]
        route.fulfill(response=response)
    with page.expect_response(lambda r: r.url.endswith("/second/jobs/" + job)):
        row.get_by_role("button", name="查看任务状态").click()
    expect(row).to_contain_text("模型生成中")
    expect(page.locator("#draft-sec-second")).to_have_count(0)
    assert submissions == []


def test_previous_batch_response_cannot_change_next_projects_progress(page, workbench):
    student, worker, store = workbench
    first = project(student, "甲项目进度")
    second = project(student, "乙项目进度")
    task = remove_running_chapter(page, student, worker, first)
    first_job = f"/api/projects/{first}/sections/second/jobs/{task['id']}"
    first_status = []
    page.route("**" + first_job, lambda route: first_status.append(route), times=1)
    batch = page.locator("#batchGenerateSectionsBtn")
    progress = page.locator("#batchProgressWrapper")
    with page.expect_request(lambda r: r.url.endswith(first_job)):
        batch.click()
    expect(progress).to_contain_text("研究方法")
    with store.connect() as db:
        db.execute("UPDATE java_chapter_jobs SET deadline=0 WHERE id=?", (task["id"],))
    student.post(first_job + "/cancel?release_uncertain=true").raise_for_status()
    open_drafts(page, student, second)
    expect(progress).to_be_hidden()
    expect(batch).to_be_enabled()
    expect(page.locator("#batchProgressText")).to_have_text("")

    lookup = f"/api/projects/{second}/sections/first/jobs/"
    with page.expect_request(lambda r: lookup in r.url and r.method == "GET"):
        batch.click()
    expect(progress).to_contain_text("项目背景")
    with page.expect_request_finished(lambda r: r.url.endswith(first_job)):
        first_status[0].fulfill(response=first_status[0].fetch())
    expect(batch).to_be_disabled()
    expect(progress).to_be_visible()
    expect(progress).to_contain_text("项目背景")
    page.locator("#cancelBatchBtn").click()
    settle(worker, claim(worker), "乙项目独立生成的正文")
    expect(batch).to_be_enabled()
    assert student.get(f"/api/projects/{second}").json()["sections"]["first"] == "乙项目独立生成的正文"
