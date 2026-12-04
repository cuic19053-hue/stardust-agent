"""Material card edits through Chrome, the Java gateway and a temporary SQLite store."""
import pytest

from test_chapter_ui import expect, page, project
from test_upload_feedback_ui import open_materials
from test_workbench import password, workbench


@pytest.fixture
def materials(page, workbench):
    student, _, _ = workbench
    a, b = project(student, "校对甲"), project(student, "校对乙")
    doc = student.post(f"/api/projects/{a}/documents", files={
        "files": ("观察记录.txt", "原始观察记录".encode(), "text/plain")
    }).raise_for_status().json()["documents"][0]["document"]
    open_materials(page, student, a)
    card = page.locator(f'#documentsList [data-document-id="{doc["id"]}"]')
    return student, a, b, doc, card


def hold_first_receipt(page, doc, *, truncate=False):
    path = f'/api/documents/{doc["id"]}/confirm'
    # Delay delivery to the card only after the real PATCH has reached the database.
    page.evaluate("""([path, truncate]) => {
        const fetch = window.fetch.bind(window);
        let first = true;
        window.fetch = async (...args) => {
            const response = await fetch(...args);
            if (first && new URL(response.url).pathname === path) {
                first = false;
                await new Promise(resolve => { window.releaseReview = resolve; });
                if (truncate) return new Response('{"document":', {
                    headers: {"Content-Type": "application/json"}
                });
            }
            return response;
        };
    }""", [path, truncate])
    requests = []
    page.on("request", lambda r: requests.append(r.post_data_json)
            if r.method == "PATCH" and r.url.endswith(path) else None)
    return requests


def test_old_receipt_preserves_explicit_choice_against_newer_server_text(page, materials):
    student, a, b, doc, card = materials
    editor = card.get_by_role("textbox")
    requests = hold_first_receipt(page, doc)
    local, remote = "本页核对后的观察记录", "另一窗口后来保存的观察记录"
    editor.fill(local)
    card.get_by_role("button", name="核对并确认入库").click()
    page.wait_for_function("typeof releaseReview === 'function'")

    url = f'/api/documents/{doc["id"]}/confirm'
    newer = student.patch(url, json={"confirmed": True, "corrected_text": remote,
                                     "expected_revision": doc["review_revision"] + 1}).raise_for_status().json()["document"]
    open_materials(page, student, b)
    open_materials(page, student, a)
    expect(card.locator("pre")).to_have_text(remote)
    card.get_by_role("button", name="保留本页文字").click()
    save = card.get_by_role("button", name="确认修改并重新索引")
    expect(save).to_be_disabled()
    page.evaluate("releaseReview()")
    expect(save).to_be_enabled()
    # Reopen the card once the old request settles. The student's choice must survive.
    open_materials(page, student, b)
    open_materials(page, student, a)
    expect(editor).to_have_value(local)
    expect(card.locator(".section-versions")).to_be_hidden()
    assert len(requests) == 1
    assert student.get(f"/api/projects/{a}").json()["documents"][0]["extracted_text"] == remote
    card.get_by_role("button", name="确认修改并重新索引").click()
    expect(editor).to_have_attribute("readonly", "")
    assert requests[-1]["expected_revision"] == newer["review_revision"]
    saved = student.get(f"/api/projects/{a}").json()["documents"][0]
    assert (saved["extracted_text"], saved["review_revision"]) == (local, newer["review_revision"] + 1)


@pytest.mark.parametrize("truncate", [False, True], ids=["delayed", "truncated"])
def test_typing_back_original_while_saving_survives_refresh(page, materials, truncate):
    student, a, _, doc, card = materials
    editor = card.get_by_role("textbox")
    initial = editor.input_value()
    revision = doc["review_revision"]
    requests = hold_first_receipt(page, doc, truncate=truncate)
    editor.fill("第一份已核对的记录")
    confirm = card.get_by_role("button", name="核对并确认入库")
    confirm.dblclick()
    page.wait_for_function("typeof releaseReview === 'function'")
    expect(confirm).to_be_disabled()

    editor.fill(initial)
    editor.evaluate("input => input.setSelectionRange(0, 0)")
    page.evaluate("releaseReview()")
    save = card.get_by_role("button", name="确认修改并重新索引")
    expect(save).to_be_enabled()
    expect(editor).to_have_value(initial)
    expect(editor).to_be_focused()
    page.keyboard.insert_text("再次校对：")
    final = "再次校对：" + initial
    expect(editor).to_have_value(final)
    assert len(requests) == 1

    page.reload(wait_until="domcontentloaded")
    page.locator('[data-target="panel-materials"]').click()
    expect(editor).to_have_value(final)
    save.click()
    expect(editor).to_have_attribute("readonly", "")
    assert [(r["expected_revision"], r["corrected_text"]) for r in requests] == [
        (revision, "第一份已核对的记录"), (revision + 1, final)
    ]
    stored = student.get(f"/api/projects/{a}").raise_for_status().json()["documents"][0]
    assert (stored["review_revision"], stored["extracted_text"]) == (revision + 2, final)


def test_late_receipt_leaves_other_projects_same_named_card_editable(page, materials):
    student, a, b, doc, card = materials
    other = student.post(f"/api/projects/{b}/documents", files={
        "files": (doc["original_name"], "乙的原文".encode(), "text/plain")
    }).raise_for_status().json()["documents"][0]["document"]
    requests = hold_first_receipt(page, doc)
    card.get_by_role("textbox").fill("甲已提交")
    card.get_by_role("button", name="核对并确认入库").click()
    page.wait_for_function("typeof releaseReview === 'function'")
    card.get_by_role("textbox").fill("甲尚未提交的修改")
    open_materials(page, student, b)
    other_card = page.locator(f'#documentsList [data-document-id="{other["id"]}"]')
    editor = other_card.get_by_role("textbox")
    editor.fill("乙独立校对")
    page.evaluate("releaseReview()")
    expect(editor).to_be_focused()
    other_card.get_by_role("button", name="核对并确认入库").click()
    expect(editor).to_have_attribute("readonly", "")
    expect(editor).to_have_value("乙独立校对")

    open_materials(page, student, a)
    expect(card.get_by_role("textbox")).to_have_value("甲尚未提交的修改")
    expect(card.locator(".section-versions")).to_be_hidden()
    assert len(requests) == 1
    assert student.get(f"/api/projects/{a}").json()["documents"][0]["extracted_text"] == "甲已提交"


def test_accepting_server_text_after_conflict_restores_read_only_card(page, materials):
    student, a, _, doc, card = materials
    url = f'/api/documents/{doc["id"]}/confirm'
    editor = card.get_by_role("textbox")
    editor.fill("没有提交成功的本页草稿")
    remote = "另一窗口先保存的版本"
    saved = student.patch(url, json={"confirmed": True, "corrected_text": remote,
                                     "expected_revision": doc["review_revision"]}).raise_for_status().json()["document"]
    with page.expect_response(lambda r: r.url.endswith(url)) as response:
        card.get_by_role("button", name="核对并确认入库").click()
    assert response.value.status == 409
    expect(editor).to_have_value("没有提交成功的本页草稿")
    expect(card.locator("pre")).to_have_text(remote)
    card.get_by_role("button", name="使用服务器文字").click()
    expect(editor).to_have_value(remote)
    expect(editor).to_have_attribute("readonly", "")
    expect(card.get_by_role("button", name="确认修改并重新索引")).to_be_hidden()
    assert student.get(f"/api/projects/{a}").json()["documents"][0]["review_revision"] == saved["review_revision"]


def test_committed_review_survives_failed_project_refresh(page, materials):
    student, a, _, doc, card = materials
    requests = hold_first_receipt(page, doc)
    editor = card.get_by_role("textbox")
    editor.fill("已经确认的第一版")
    card.get_by_role("button", name="核对并确认入库").click()
    page.wait_for_function("typeof releaseReview === 'function'")
    editor.fill("第二版尚在编辑")
    page.route(f"**/api/projects/{a}", lambda r: r.fulfill(status=503, json={"detail": "临时读取失败"}), times=1)
    page.evaluate("releaseReview()")
    expect(card.get_by_role("button", name="确认修改并重新索引")).to_be_enabled()
    expect(card.locator(".doc-state")).to_contain_text("已入库")
    expect(editor).to_have_value("第二版尚在编辑")
    expect(card.locator(".section-versions")).to_be_hidden()
    assert len(requests) == 1
    assert student.get(f"/api/projects/{a}").json()["documents"][0]["extracted_text"] == "已经确认的第一版"


def test_receipt_for_another_document_cannot_acknowledge_this_draft(page, materials):
    student, a, b, doc, card = materials
    text = "两份同名材料具有相同校对文字"
    other = student.post(f"/api/projects/{b}/documents", files={
        "files": (doc["original_name"], text.encode(), "text/plain")
    }).raise_for_status().json()["documents"][0]["document"]
    receipt = student.patch(f'/api/documents/{other["id"]}/confirm', json={
        "confirmed": True, "corrected_text": text, "expected_revision": other["review_revision"]
    }).raise_for_status().json()
    page.route(f'**/api/documents/{doc["id"]}/confirm', lambda r: r.fulfill(json=receipt), times=1)
    editor = card.get_by_role("textbox")
    editor.fill(text)
    with page.expect_response(lambda r: r.url.endswith(f"/api/projects/{a}")):
        card.get_by_role("button", name="核对并确认入库").click()
    expect(card.get_by_role("button", name="核对并确认入库")).to_be_enabled()
    expect(editor).to_have_value(text)
    stored = student.get(f"/api/projects/{a}").json()["documents"][0]
    assert not stored["confirmed"] and stored["review_revision"] == doc["review_revision"]
