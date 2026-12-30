"""Project deletion from real Chrome against the disposable Java workbench."""
import pytest

from test_chapter_ui import expect, open_drafts, page, project
from test_workbench import password, workbench


def item(page, pid):
    return page.locator(f'.project-item[data-id="{pid}"]')


def sidebar_delete(page, pid):
    row = item(page, pid)
    row.hover()
    row.locator(".proj-del-icon").click()


def toolbar_delete(page):
    page.locator("#projectActionsBtn").click()
    page.locator("#deleteProjectBtn").click()


@pytest.fixture
def projects(page, workbench):
    student, _, _ = workbench
    survivor = project(student, "保留的项目")
    target = project(student, "准备删除的项目")
    student.post(f"/api/projects/{target}/sections/first/generate", json={}).raise_for_status()
    open_drafts(page, student, target)
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 0 次 · 预留 1 次")
    page.wait_for_load_state("networkidle")
    return target, survivor


def check_removed(page, student, target, survivor):
    assert student.get(f"/api/projects/{target}").status_code == 404
    listing = student.get("/api/projects").raise_for_status().json()["projects"]
    assert [row["id"] for row in listing] == [survivor]
    assert student.get("/api/innovation/quota").raise_for_status().json() == {"limit": 1, "held": 0, "spent": 0}
    expect(item(page, target)).to_have_count(0)
    expect(item(page, survivor)).to_have_count(1)
    expect(page.locator("#projectCountBadge")).to_have_text("1")


def test_repeat_click_then_switch_before_delete_finishes(page, workbench, projects):
    student, _, _ = workbench
    target, survivor = projects
    path = f"/api/projects/{target}"
    held, deletes, confirmations = [], [], []

    def confirm(dialog):
        confirmations.append(dialog.message)
        dialog.accept()

    page.on("dialog", confirm)
    page.on("request", lambda r: deletes.append(r.url) if r.method == "DELETE" else None)
    page.route("**" + path, lambda route: held.append(route), times=1)
    with page.expect_request(lambda r: r.method == "DELETE"):
        toolbar_delete(page)
    sidebar_delete(page, target)
    open_drafts(page, student, survivor)
    page.locator("#chatInput").fill("保留项目中未发送的内容")
    expect(page.locator("#deleteProjectBtn")).to_be_enabled()
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 0 次 · 预留 1 次")

    with page.expect_response(lambda r: r.request.method == "DELETE") as ack:
        held[0].continue_()
    assert ack.value.json() == {"deleted": True}
    check_removed(page, student, target, survivor)
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 1 次 · 预留 0 次")
    expect(page.locator("#projectHeading")).to_have_text("保留的项目")
    expect(page.locator(".project-item.active")).to_have_attribute("data-id", survivor)
    expect(page.locator("#chatInput")).to_have_value("保留项目中未发送的内容")
    assert deletes == [str(student.base_url) + path]
    assert len(confirmations) == 1


@pytest.mark.parametrize("committed", [False, True], ids=["request-held", "receipt-held"])
def test_delete_timeout_checks_original_project_before_clearing_it(page, workbench, projects, committed):
    student, _, _ = workbench
    target, survivor = projects
    path = f"/api/projects/{target}"
    held, deletes = [], []

    page.clock.install()
    page.on("dialog", lambda dialog: dialog.accept())
    page.on("request", lambda r: deletes.append(r.url) if r.method == "DELETE" else None)
    page.route("**" + path, lambda route: held.append(route), times=1)
    page.locator("#chatInput").fill("删除尚未确认时保留草稿")
    with page.expect_request(lambda r: r.method == "DELETE"):
        toolbar_delete(page)
    if committed:
        assert held[0].fetch().json() == {"deleted": True}
    page.clock.fast_forward(60_000)
    if not committed:
        expect(page.locator("#toast")).to_contain_text("重试")
        expect(page.locator("#projectHeading")).to_have_text("准备删除的项目")
        expect(page.locator("#chatInput")).to_have_value("删除尚未确认时保留草稿")
        expect(page.locator("#projectCountBadge")).to_have_text("2")
        expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 0 次 · 预留 1 次")
        assert student.get(path).status_code == 200
        assert deletes == [str(student.base_url) + path]
        with page.expect_response(lambda r: r.request.method == "DELETE") as retry:
            sidebar_delete(page, target)
        assert retry.value.json() == {"deleted": True}
    expect(page.locator("#welcome")).to_be_visible()
    expect(page.locator("#workspace")).to_be_hidden()
    if committed:
        expect(page.locator("#toast")).to_have_text("“准备删除的项目”已不存在。")
    check_removed(page, student, target, survivor)
    assert len(deletes) == (1 if committed else 2)
    open_drafts(page, student, survivor)
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 1 次 · 预留 0 次")
    expect(page.locator("#chatInput")).to_have_value("")
    held[0].abort()


def test_failed_verification_keeps_the_new_view_and_allows_manual_retry(page, workbench, projects):
    student, _, _ = workbench
    target, survivor = projects
    path = f"/api/projects/{target}"
    held = []
    def interrupt(route):
        if route.request.method == "DELETE":
            held.append(route)
        else:
            route.fulfill(status=503, json={"detail": "项目查询暂不可用"})

    page.on("dialog", lambda dialog: dialog.accept())
    page.route("**" + path, interrupt, times=2)
    with page.expect_request(lambda r: r.method == "DELETE"):
        toolbar_delete(page)
    open_drafts(page, student, survivor)
    page.locator("#chatInput").fill("另一项目的草稿")
    with page.expect_response(lambda r: r.request.method == "GET" and r.url.endswith(path)):
        held[0].abort("timedout")
    expect(page.locator("#toast")).to_contain_text("暂时无法确认删除结果")
    assert student.get(path).status_code == 200
    expect(page.locator("#projectCountBadge")).to_have_text("2")
    expect(page.locator(".project-item.active")).to_have_attribute("data-id", survivor)
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 0 次 · 预留 1 次")
    with page.expect_response(lambda r: r.request.method == "DELETE"):
        sidebar_delete(page, target)
    check_removed(page, student, target, survivor)
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 1 次 · 预留 0 次")
    expect(page.locator("#chatInput")).to_have_value("另一项目的草稿")


def test_sidebar_delete_updates_filtered_list_and_quota_when_list_refresh_fails(page, workbench, projects):
    student, _, _ = workbench
    target, survivor = projects
    open_drafts(page, student, survivor)
    page.wait_for_load_state("networkidle")
    search = page.locator("#projectSearchInput")
    search.fill("准备删除")
    expect(item(page, survivor)).to_have_count(0)
    page.route("**/api/projects", lambda r: r.fulfill(status=503, json={"detail": "临时不可用"}))
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response(lambda r: r.request.method == "DELETE"):
        sidebar_delete(page, target)
    expect(page.locator("#projectCountBadge")).to_have_text("0")
    expect(page.locator("#projectList")).to_have_text("未找到匹配的项目")
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 1 次 · 预留 0 次")
    expect(search).to_have_value("准备删除")
    search.fill("")
    check_removed(page, student, target, survivor)
    expect(page.locator(".project-item.active")).to_have_attribute("data-id", survivor)


def test_second_tab_deletes_from_stale_project_view(page, workbench, projects):
    student, _, _ = workbench
    target, survivor = projects
    other = page.context.new_page()
    open_drafts(other, student, survivor)
    other.once("dialog", lambda dialog: dialog.accept())
    with other.expect_response(lambda r: r.request.method == "DELETE") as first:
        sidebar_delete(other, target)
    assert first.value.json() == {"deleted": True}
    expect(item(other, target)).to_have_count(0)

    # The first tab still displays the project that was deleted in the other tab.
    expect(page.locator("#projectHeading")).to_have_text("准备删除的项目")
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response(lambda r: r.request.method == "DELETE") as repeated:
        toolbar_delete(page)
    assert repeated.value.json() == {"deleted": False}
    expect(page.locator("#welcome")).to_be_visible()
    check_removed(page, student, target, survivor)
    expect(other.locator("#javaChapterQuota")).to_have_text("本地生成剩余 1 次 · 预留 0 次")


def test_cleanup_503_reports_partial_deletion_and_retries_only_that_project(page, workbench, projects, tmp_path):
    student, _, store = workbench
    target, survivor = projects
    path = f"/api/projects/{target}"
    folder = store.files_dir / target
    (folder / "temporary.txt").write_text("临时附件")
    # A regular file in place of the directory makes rmtree fail even under privileged CI users.
    saved = folder.rename(tmp_path / "saved-attachments")
    folder.write_text("模拟附件目录故障")
    open_drafts(page, student, survivor)
    page.locator("#chatInput").fill("保留项目的草稿")
    deletes = []
    page.on("request", lambda r: deletes.append(r.url) if r.method == "DELETE" else None)
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response(lambda r: r.request.method == "DELETE") as partial:
        sidebar_delete(page, target)
    assert partial.value.status == 503
    body = partial.value.json()
    assert body["code"] == "project_cleanup_pending"
    expect(page.locator("#toast")).to_contain_text(body["detail"])
    check_removed(page, student, target, survivor)
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 1 次 · 预留 0 次")
    assert deletes == [str(student.base_url) + path]

    folder.unlink()
    saved.rename(folder)
    with page.expect_response(lambda r: r.request.method == "DELETE") as retry:
        page.get_by_role("button", name="重试清理附件").click()
    assert retry.value.json() == {"deleted": True}
    expect(page.locator("#toast")).to_contain_text("附件已清理")
    assert not folder.exists()
    assert deletes == [str(student.base_url) + path] * 2
    expect(page.locator("#projectHeading")).to_have_text("保留的项目")
    expect(page.locator("#chatInput")).to_have_value("保留项目的草稿")
