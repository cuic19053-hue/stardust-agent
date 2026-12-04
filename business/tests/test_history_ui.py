"""Chapter version pagination through Chrome, the local gateway and disposable storage."""
from urllib.parse import quote
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest

from test_chapter_ui import action, expect, open_drafts, page, project
from test_workbench import password, workbench


def history_texts(page, sid="first"):
    return page.locator(f"#draft-sec-{sid} .section-versions pre")


def version_ids(versions):
    return [version["id"] for version in versions]


def test_retry_page_then_restore_and_export_oldest_draft(page, workbench):
    student, _, store = workbench
    pid = project(student, "分页恢复并导出")
    chapter = f"/api/projects/{pid}/sections/first"
    original = "最早的手稿，采用样方观察。"
    current = "正在编辑的手稿，采用问卷调查。"
    for content in (original, current):
        student.put(chapter, json={"content": content}).raise_for_status()
    for i in range(1, 24):
        store.save_section_version(pid, "first", f"第{i:02d}份观察记录。", "ai_generated_alternative")
    opening = store.list_section_versions(pid, "first", limit=100)
    oldest = opening[-1]
    assert oldest["content"] == original
    assert current not in [v["content"] for v in opening]
    rows = history_texts(page)
    more = action(page, "first", "查看更早版本")
    open_drafts(page, student, pid)
    with page.expect_response(lambda r: r.url.endswith(chapter + "/versions")) as first:
        action(page, "first", "历史版本").click()
    first_page = first.value.json()
    shown = first_page["versions"]
    assert version_ids(shown) == version_ids(opening[:10])
    expect(rows).to_have_text([v["content"] for v in shown])
    cursor = first_page["next_cursor"]
    assert cursor == shown[-1]["id"]
    page_url = str(student.base_url) + chapter + "/versions?before="

    # A manual save archives the replaced text using its previous timestamp.
    edited = "翻页时保存的新正文。"
    editor = page.locator("#draft-sec-first textarea")
    editor.fill(edited)
    with page.expect_response(lambda r: r.url.endswith(chapter) and r.request.method == "PUT" and r.ok):
        action(page, "first", "保存").click()
    new_alternative = store.save_section_version(pid, "first", "翻页期间刚写入的备选稿。", "ai_generated_alternative")
    after_save = store.list_section_versions(pid, "first", limit=100)
    archived = next(v for v in after_save if v["content"] == current)
    assert archived["id"] not in version_ids(opening)
    boundary = version_ids(after_save).index(cursor)
    expected = opening[:10] + after_save[boundary + 1:]
    second_url = page_url + quote(cursor, safe="")
    page.route(second_url, lambda route: route.fulfill(status=503, json={"detail": "临时读取失败"}), times=1)
    with page.expect_response(lambda r: r.url == second_url and r.status == 503):
        more.click()
    expect(page.locator("#toast")).to_contain_text("临时读取失败")
    expect(rows).to_have_text([v["content"] for v in shown])
    for offset in range(len(shown), len(expected), 10):
        url = page_url + quote(cursor, safe="")
        with page.expect_response(lambda r: r.url == url and r.ok) as response:
            more.click()
        result = response.value.json()
        batch = result["versions"]
        assert version_ids(batch) == version_ids(expected[offset:offset + 10])
        shown.extend(batch)
        expect(rows).to_have_text([v["content"] for v in shown])
        cursor = result["next_cursor"]
        assert cursor == (batch[-1]["id"] if len(shown) < len(expected) else None)
    ids = version_ids(shown)
    assert len(ids) == len(set(ids))
    assert set(version_ids(opening)).issubset(ids)
    assert new_alternative["id"] not in ids
    expect(more).to_have_count(0)

    row = page.locator("#draft-sec-first .section-versions > div").filter(
        has=page.get_by_text(oldest["content"], exact=True))
    with page.expect_response(lambda r: r.url.endswith(f"/{oldest['id']}/restore") and r.ok):
        row.get_by_role("button", name="恢复并保存").click()
    expect(editor).to_have_value(oldest["content"])
    assert student.get(f"/api/projects/{pid}").raise_for_status().json()["sections"]["first"] == oldest["content"]
    page.locator('[data-target="finish-panel"]').click()
    with page.expect_download() as download:
        page.locator("#exportBtn").click()
    with ZipFile(download.value.path()) as docx:
        text = "".join(ElementTree.fromstring(docx.read("word/document.xml")).itertext())
    assert oldest["content"] in text
    assert current not in text
    assert edited not in text


def test_next_request_encodes_the_opaque_version_id(page, workbench, monkeypatch):
    student, _, store = workbench
    pid = project(student, "游标编码")
    old = store.save_section_version(pid, "first", "最后一页的早期记录。")
    with monkeypatch.context() as patch:
        patch.setattr("proposal.storage.new_id", lambda: "版本+ &?#")
        boundary = store.save_section_version(pid, "first", "首页末尾。")
    for i in range(9):
        store.save_section_version(pid, "first", f"新稿{i}。")
    open_drafts(page, student, pid)
    action(page, "first", "历史版本").click()
    suffix = f"/sections/first/versions?before={quote(boundary['id'], safe='')}"
    with page.expect_response(lambda r: r.url.endswith(suffix) and r.ok) as response:
        action(page, "first", "查看更早版本").click()
    assert version_ids(response.value.json()["versions"]) == [old["id"]]
    expect(history_texts(page).last).to_have_text(old["content"])


@pytest.mark.parametrize("switch_project", [False, True], ids=["reopen", "switch-project"])
def test_late_history_page_stays_with_original_view(page, workbench, switch_project):
    student, _, store = workbench
    pid = project(student, "历史请求的原项目")
    target = project(student, "另一个项目") if switch_project else pid
    texts = [f"原项目第{i:02d}稿。" for i in range(12)]
    for text in texts:
        store.save_section_version(pid, "first", text)
    second_text = "第二章的独立记录。"
    store.save_section_version(target, "second", second_text)
    open_drafts(page, student, pid)
    action(page, "first", "历史版本").click()
    expect(history_texts(page)).to_have_text(texts[::-1][:10])
    delayed = []
    next_url = f"/api/projects/{pid}/sections/first/versions?before="
    page.route("**" + next_url + "*", lambda route: delayed.append(route), times=1)
    with page.expect_request(lambda r: next_url in r.url):
        action(page, "first", "查看更早版本").click()

    fresh = "刚写入的新首页记录。"
    store.save_section_version(target, "first", fresh)
    if switch_project:
        open_drafts(page, student, target)
    else:
        action(page, "first", "历史版本").click()
        expect(history_texts(page)).to_have_count(0)
    action(page, "second", "历史版本").click()
    expect(history_texts(page, "second")).to_have_text([second_text])
    action(page, "first", "历史版本").click()
    current = [fresh] if switch_project else [fresh, *reversed(texts)]
    expect(history_texts(page)).to_have_text(current[:10])
    with page.expect_request_finished(lambda r: next_url in r.url):
        delayed[0].fulfill(response=delayed[0].fetch())
    expect(history_texts(page, "second")).to_have_text([second_text])
    if not switch_project:
        action(page, "first", "查看更早版本").click()
    expect(history_texts(page)).to_have_text(current)
    expect(action(page, "first", "查看更早版本")).to_have_count(0)
