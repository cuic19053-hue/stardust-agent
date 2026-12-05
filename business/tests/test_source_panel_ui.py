"""External reference search and confirmation through Chrome and the local workbench."""
import pytest

from test_chapter_ui import expect, page, project
from test_workbench import password, workbench

PAPER = {"title": "临时论文资料", "authors": ["Chen"], "year": 2024, "url": "https://example.org/paper"}
NOTICE = {"title": "临时学校通知", "url": "https://example.edu.cn/notice"}
SOURCE_TAB = '.workspace-tab-btn[data-target="sources-panel"]'


@pytest.fixture
def panel(page, workbench):
    student, _, _ = workbench
    first = project(student, "来源甲")
    second = project(student, "来源乙")
    page.goto(str(student.base_url), wait_until="domcontentloaded")
    page.locator(f'.project-item[data-id="{first}"]').click()
    expect(page.locator("#projectHeading")).to_have_text("来源甲")
    page.locator(SOURCE_TAB).click()
    return page, first, second


def query(page, kind, text):
    page.locator(f"#{kind}Query").fill(text)
    page.locator(f"#{kind}SearchBtn").click()


def test_student_can_read_crossref_abstract_before_confirming(panel):
    page, _, _ = panel
    abstract = "Measured seat occupancy in two reading rooms."
    page.route("**/search/papers", lambda route: route.fulfill(json={"results": [
        {**PAPER, "abstract": abstract, "content_checked": True},
        {**PAPER, "title": "无摘要的另一篇论文", "abstract": "", "content_checked": False},
    ]}))
    query(page, "paper", "阅览室座位")
    cards = page.locator("#sourceResults .source-card")
    expect(cards).to_have_count(2)
    cards.first.get_by_text("查看摘要", exact=True).click()
    expect(cards.first.get_by_text(abstract, exact=True)).to_be_visible()
    expect(cards.last.locator("summary")).to_have_count(0)
    expect(cards.last).to_contain_text("只有题名/元数据")
    expect(page.locator("#confirmedSources .source-card")).to_have_count(0)


def test_search_after_switch_does_not_wait_for_previous_project(panel):
    page, first, second = panel
    pending = []
    page.route(f"**/{first}/search/papers", lambda route: pending.append(route))
    with page.expect_request(f"**/{first}/search/papers"):
        query(page, "paper", "甲的论文")
    page.locator(f'.project-item[data-id="{second}"]').click()
    expect(page.locator("#projectHeading")).to_have_text("来源乙")
    expect(page.locator("#paperSearchBtn")).to_be_enabled()
    expect(page.locator("#paperQuery")).to_have_value("")
    page.route(f"**/{second}/search/papers", lambda route: route.fulfill(json={"results": [PAPER]}))
    query(page, "paper", "乙的论文")
    expect(page.locator("#sourceResults h3")).to_have_text(PAPER["title"])
    pending[0].fulfill(json={"results": [{"title": "甲项目的迟到结果"}]})
    page.wait_for_load_state("networkidle")
    expect(page.locator("#sourceResults h3")).to_have_text(PAPER["title"])


def test_repeated_paper_search_does_not_save_a_duplicate(panel, workbench):
    page, first, _ = panel
    page.route("**/search/papers", lambda route: route.fulfill(json={"results": [PAPER]}))
    query(page, "paper", "论文资料")
    add = page.locator("#sourceResults button")
    add.click()
    expect(page.locator("#confirmedSources h3")).to_contain_text(PAPER["title"])
    query(page, "paper", "再次检索论文")
    expect(add).to_have_text("已加入来源")
    project = workbench[0].get(f"/api/projects/{first}").json()
    assert len(project["state"]["references"]) == 1
    expect(add).to_be_disabled()

    second = {**PAPER, "title": "同一期刊目录中的另一篇论文"}
    page.route("**/search/papers", lambda route: route.fulfill(json={"results": [second]}), times=1)
    query(page, "paper", "同一期另一篇论文")
    expect(page.locator("#sourceResults h3")).to_have_text(second["title"])
    expect(add).to_be_enabled()
    add.click()
    expect(page.locator("#confirmedSources h3")).to_have_count(2)
    project = workbench[0].get(f"/api/projects/{first}").json()
    assert [row["title"] for row in project["state"]["references"]] == [PAPER["title"], second["title"]]


def test_preview_supersedes_slow_search_and_search_errors_stay_visible(panel):
    page, _, _ = panel
    pending = []
    page.route("**/search/papers", lambda route: pending.append(route))
    with page.expect_request("**/search/papers"):
        query(page, "paper", "旧的检索")
    page.route("**/official/preview", lambda route: route.fulfill(json={**NOTICE, "content": "临时通知原文"}))
    page.locator("#officialUrl").fill(NOTICE["url"])
    page.locator("#officialUrlBtn").click()
    expect(page.locator("#sourceResults h3")).to_have_text(NOTICE["title"])
    pending[0].fulfill(json={"results": [PAPER]})
    page.wait_for_load_state("networkidle")
    expect(page.locator("#sourceResults h3")).to_have_text(NOTICE["title"])

    page.route("**/search/official", lambda route: route.fulfill(json={"results": [], "error": "官方检索暂不可用"}))
    query(page, "official", "学校通知")
    expect(page.locator("#sourceResults")).to_have_text("官方检索暂不可用")
    expect(page.locator("#officialSearchBtn")).to_be_enabled()


@pytest.mark.parametrize("bad_receipt", [
    {"confirmed": False},
    {"confirmed": True, "source_type": "paper", "references": [NOTICE]},
    {"confirmed": True, "source_type": "official", "references": [{"title": "无关通知", "url": "https://example.edu.cn/b"}]},
])
def test_invalid_receipt_is_not_reported_as_saved_and_can_be_retried(panel, workbench, bad_receipt):
    page, first, _ = panel
    page.route("**/search/official", lambda route: route.fulfill(json={"results": [NOTICE]}))
    page.route("**/references/confirm", lambda route: route.fulfill(json=bad_receipt), times=1)
    query(page, "official", "学校通知")
    add = page.locator("#sourceResults button")
    add.click()
    expect(page.locator("#toast.error")).to_contain_text("回执")
    expect(page.locator("#confirmedSources .source-card")).to_have_count(0)
    expect(add).to_be_enabled()
    add.click()
    expect(add).to_have_text("已加入来源")
    expect(page.locator("#confirmedSources h3")).to_have_text("官方立项通知：" + NOTICE["title"])
    project = workbench[0].get(f"/api/projects/{first}").json()
    assert [row["url"] for row in project["state"]["official_sources"]] == [NOTICE["url"]]


def test_lost_receipt_after_commit_shows_one_saved_paper_on_reload(panel, workbench):
    page, first, _ = panel
    writes = []

    def drop_receipt(route):
        writes.append(route.request.post_data_json)
        response = route.fetch()
        assert response.ok, response.text()
        route.abort()

    page.route("**/references/confirm", drop_receipt)
    page.route("**/search/papers", lambda route: route.fulfill(json={"results": [PAPER]}))
    query(page, "paper", "临时论文")
    page.locator("#sourceResults button").dblclick()
    expect(page.locator("#confirmedSources h3")).to_contain_text(PAPER["title"])
    expect(page.locator("#sourceResults button")).to_be_disabled()
    page.reload()
    expect(page.locator("#projectHeading")).to_have_text("来源甲")
    page.locator(SOURCE_TAB).click()
    expect(page.locator("#confirmedSources a")).to_have_attribute("href", PAPER["url"])
    query(page, "paper", "再次搜论文")
    expect(page.locator("#sourceResults button")).to_be_disabled()
    assert len(writes) == 1
    assert len(workbench[0].get(f"/api/projects/{first}").json()["state"]["references"]) == 1


def test_valid_receipt_survives_failed_project_refresh(panel):
    page, first, _ = panel
    page.route("**/search/official", lambda route: route.fulfill(json={"results": [NOTICE]}))
    query(page, "official", "学校通知")
    page.route(f"**/api/projects/{first}", lambda route: route.fulfill(status=503, json={"detail": "刷新失败"}))
    page.locator("#sourceResults button").click()
    expect(page.locator("#toast")).to_contain_text("来源已保存，项目刷新失败")
    expect(page.locator("#confirmedSources h3")).to_contain_text(NOTICE["title"])
    expect(page.locator("#sourceResults button")).to_be_disabled()


def test_pending_confirmation_is_scoped_across_search_and_navigation(panel):
    page, first, second = panel
    pending = []
    page.route(f"**/{first}/references/confirm", lambda route: pending.append(route))
    page.route("**/search/official", lambda route: route.fulfill(json={"results": [NOTICE]}))
    query(page, "official", "甲的通知")
    add = page.locator("#sourceResults button")
    with page.expect_request(f"**/{first}/references/confirm"):
        add.click()
    query(page, "official", "重新检索")
    expect(add).to_be_disabled()
    page.locator(f'.project-item[data-id="{second}"]').click()
    expect(page.locator("#projectHeading")).to_have_text("来源乙")
    query(page, "official", "乙的通知")
    expect(add).to_be_enabled()
    pending[0].fulfill(response=pending[0].fetch())
    page.wait_for_load_state("networkidle")
    expect(page.locator("#projectHeading")).to_have_text("来源乙")
    expect(page.locator("#confirmedSources .source-card")).to_have_count(0)
    expect(add).to_be_enabled()
    page.locator(f'.project-item[data-id="{first}"]').click()
    expect(page.locator("#confirmedSources h3")).to_contain_text(NOTICE["title"])
    assert len(pending) == 1


def test_read_before_retry_when_both_receipt_and_refresh_were_lost(panel, workbench):
    page, first, _ = panel
    writes = []
    paper = {**PAPER, "url": ""}

    def lose_receipt_and_readback(route):
        writes.append(route.request.post_data_json)
        response = route.fetch()
        assert response.ok, response.text()
        page.route(f"**/api/projects/{first}", lambda read: read.abort(), times=1)
        route.abort()

    page.route("**/references/confirm", lose_receipt_and_readback)
    page.route("**/search/papers", lambda route: route.fulfill(json={"results": [paper]}))
    query(page, "paper", "只有书目信息的论文")
    add = page.locator("#sourceResults button")
    add.click()
    expect(page.locator("#toast.error")).to_contain_text("保存结果待核对")
    expect(page.locator("#confirmedSources .source-card")).to_have_count(0)
    add.click()
    saved = page.locator("#confirmedSources .source-card")
    expect(saved).to_contain_text("缺少链接")
    expect(saved.locator("a")).to_have_count(0)
    expect(add).to_have_text("已加入来源")
    assert len(writes) == 1
    assert len(workbench[0].get(f"/api/projects/{first}").json()["state"]["references"]) == 1


def test_document_link_still_allows_an_independent_external_reference(panel, workbench):
    page, first, _ = panel
    project_url = f"/api/projects/{first}"
    snapshot = workbench[0].get(project_url).raise_for_status().json()
    snapshot["state"]["official_sources"] = [
        {**NOTICE, "title": "已核对材料附带的链接", "document_id": "fixture", "source_type": "official"}
    ]
    page.route(f"**{project_url}", lambda route: route.fulfill(json=snapshot), times=1)
    page.locator(f'.project-item[data-id="{first}"]').click()
    expect(page.locator("#confirmedSources h3")).to_contain_text("已核对材料附带的链接")
    page.route("**/search/official", lambda route: route.fulfill(json={"results": [NOTICE]}))
    query(page, "official", "另存外部参考")
    with page.expect_response("**/references/confirm"):
        page.locator("#sourceResults button").click()
    expect(page.locator("#confirmedSources h3")).to_have_text("官方立项通知：" + NOTICE["title"])
    expect(page.locator("#sourceResults button")).to_have_text("已加入来源")


def test_knowledge_lookup_does_not_clear_consent_in_another_project(panel):
    page, first, second = panel
    pending = []
    page.route(f"**/{first}/search/knowledge", lambda route: pending.append(route))
    consent = page.locator("#knowledgeExternalConsent")
    consent.check()
    with page.expect_request(f"**/{first}/search/knowledge"):
        query(page, "knowledge", "甲项目资料")
    page.locator(f'.project-item[data-id="{second}"]').click()
    expect(page.locator("#projectHeading")).to_have_text("来源乙")
    expect(consent).not_to_be_checked()
    expect(page.locator("#knowledgeSearchBtn")).to_be_enabled()
    consent.check()
    pending[0].fulfill(json={"message": "甲的结果", "results": []})
    page.wait_for_load_state("networkidle")
    expect(consent).to_be_checked()
    expect(page.locator("#knowledgeResults")).to_be_empty()


def test_failed_navigation_keeps_completed_search_in_displayed_project(panel):
    page, first, second = panel
    search, navigation = [], []
    page.route(f"**/{first}/search/papers", lambda route: search.append(route))
    page.route(f"**/api/projects/{second}", lambda route: navigation.append(route), times=1)
    with page.expect_request(f"**/{first}/search/papers"):
        query(page, "paper", "甲项目的论文")
    with page.expect_request(f"**/api/projects/{second}"):
        page.locator(f'.project-item[data-id="{second}"]').click()
    with page.expect_request_finished(lambda request: request.url.endswith("/search/papers")):
        search[0].fulfill(json={"results": [PAPER]})
    expect(page.locator("#paperSearchBtn")).to_be_enabled()
    navigation[0].fulfill(status=503, json={"detail": "项目暂时不可读取"})
    expect(page.locator("#toast.error")).to_contain_text("项目暂时不可读取")
    expect(page.locator("#projectHeading")).to_have_text("来源甲")
    expect(page.locator("#sourceResults h3")).to_have_text(PAPER["title"])
