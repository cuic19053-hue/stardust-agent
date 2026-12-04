"""Upload feedback in Chrome with real temporary files and a disposable workbench."""
import base64

import pytest

from test_chapter_ui import expect, page, project
from test_workbench import password, workbench


def open_materials(page, student, pid):
    if page.url == "about:blank":
        page.goto(str(student.base_url), wait_until="domcontentloaded")
    page.locator(f'.project-item[data-id="{pid}"]').click()
    expect(page.locator("#projectHeading")).to_have_text(student.get(f"/api/projects/{pid}").json()["title"])
    page.locator('[data-target="panel-materials"]').click()


def choose(page, paths, button="#chooseFileBtn"):
    with page.expect_file_chooser() as chooser:
        page.locator(button).click()
    chooser.value.set_files(paths)


def names(student, pid):
    return sorted(doc["original_name"] for doc in student.get(f"/api/projects/{pid}").raise_for_status().json()["documents"])


@pytest.fixture
def workspace(page, workbench, tmp_path):
    student, _, _ = workbench
    a = project(student, "临时项目甲")
    b = project(student, "临时项目乙")
    open_materials(page, student, a)
    page.wait_for_load_state("networkidle")
    note = tmp_path / "note.txt"
    note.write_text("仅供本次上传测试")
    return student, a, b, note


def test_upload_result_follows_material_review_and_removal(page, workspace, tmp_path):
    student, pid, _, note = workspace
    keep = tmp_path / "keep.txt"
    keep.write_text("同批次另一份原件")
    choose(page, [note, keep])
    expect(page.locator("#documentPreviewDialog")).to_be_visible()
    page.locator("#closeDocumentPreviewBtn").click()
    documents = student.get(f"/api/projects/{pid}").json()["documents"]
    doc_id = next(doc["id"] for doc in documents if doc["original_name"] == note.name)
    card = page.locator(f'[data-document-id="{doc_id}"]')
    corrected = "这是核对过的项目材料文字"
    card.locator("textarea").fill(corrected)
    card.get_by_role("button", name="核对并确认入库").click()
    expect(card.locator(".doc-state")).to_contain_text("已入库")

    results = page.locator("#uploadResult")
    receipt = results.locator(".upload-result-item").filter(has_text=note.name)
    receipt.get_by_role("button", name="预览").click()
    expect(page.locator("#documentPreviewBody")).to_contain_text(corrected)
    page.locator("#closeDocumentPreviewBtn").click()
    page.route(f"**/api/projects/{pid}", lambda route: route.fulfill(status=503, json={"detail": "刷新失败"}), times=1)
    page.once("dialog", lambda dialog: dialog.accept())
    card.get_by_role("button", name="移除").click()
    expect(card).to_have_count(0)
    expect(page.locator("#toast")).to_contain_text("刷新")
    expect(receipt.get_by_role("button", name="预览")).to_have_count(0)
    results.locator(".upload-result-item").filter(has_text=keep.name).get_by_role("button", name="预览").click()
    expect(page.locator("#documentPreviewBody")).to_contain_text(keep.read_text())
    assert names(student, pid) == [keep.name]


def test_lost_material_delete_receipt_refreshes_without_another_delete(page, workspace):
    student, pid, _, note = workspace
    choose(page, note)
    expect(page.locator("#documentPreviewDialog")).to_be_visible()
    page.locator("#closeDocumentPreviewBtn").click()
    doc_id = student.get(f"/api/projects/{pid}").json()["documents"][0]["id"]
    attempts = []
    def lose_receipt(route):
        attempts.append(route.request.method)
        assert route.fetch().json() == {"deleted": True}
        route.abort()
    page.route(f"**/api/documents/{doc_id}", lose_receipt)
    page.once("dialog", lambda dialog: dialog.accept())
    card = page.locator(f'[data-document-id="{doc_id}"]')
    card.get_by_role("button", name="移除").click()
    expect(card).to_have_count(0)
    expect(page.locator("#uploadResult")).to_be_hidden()
    expect(page.locator("#toast")).to_contain_text("已删除")
    assert attempts == ["DELETE"] and not names(student, pid)


@pytest.mark.parametrize("button", ["#chooseFileBtn", "#chatAttachBtn"], ids=["materials", "chat"])
def test_mixed_batch_distinguishes_saved_failed_and_unverified(page, workbench, workspace, tmp_path, button):
    student, a, _, note = workspace
    _, _, store = workbench
    broken, failed, uncertain, pending = [tmp_path / name for name in ("broken.docx", "failed.txt", "uncertain.txt", "pending.txt")]
    for path in (broken, failed, uncertain, pending):
        path.write_text("临时测试内容")
    with store.connect() as db:
        db.execute("""CREATE TRIGGER reject_one BEFORE INSERT ON documents WHEN NEW.original_name='failed.txt'
                      BEGIN SELECT RAISE(ABORT, 'temporary write failure'); END""")
        db.execute("""CREATE TRIGGER defer_processing BEFORE UPDATE OF extraction_status ON documents
                      WHEN NEW.original_name='pending.txt' BEGIN SELECT RAISE(ABORT, 'pending'); END""")

    # Chrome sends the original multipart body. Hide just one committed file's receipt from the UI.
    page.evaluate("""path => {
        const fetch = window.fetch.bind(window);
        window.fetch = async (...args) => {
            const response = await fetch(...args);
            if (!response.url.includes(path)) return response;
            const body = await response.json();
            body.documents[3] = {document:{original_name:'uncertain.txt'}, save_status:'unknown', error:'无法核实写入结果'};
            return Response.json(body);
        };
    }""", f"/{a}/documents?")
    chat = []
    def reply(route):
        chat.append(route.request.post_data_json["message"])
        route.fulfill(content_type="text/event-stream", body='event: done\ndata: {"message":"测试回复"}\n\n')

    page.route("**/chat?stream=true", reply)
    with page.expect_response(lambda r: f"/{a}/documents?" in r.url) as receipt:
        choose(page, [note, broken, failed, uncertain, pending], button)
    assert receipt.value.ok, receipt.value.text()
    results = receipt.value.json()["documents"]
    assert results[0]["document"]["extraction_status"] == "ready"
    assert results[1]["document"]["extraction_status"] == "error"
    assert results[2]["save_status"] == "failed"
    assert results[3]["document"]["id"]
    assert results[4]["processing_status"] == "unknown"
    box = page.locator("#uploadResult")
    expect(box).to_contain_text("1 个成功，2 个处理失败，1 个保存结果待确认，1 个识别进度待确认")
    rows = box.locator(".upload-result-item")
    expect(rows.nth(0)).to_contain_text("上传成功")
    expect(rows.nth(1)).to_contain_text("已保存，识别失败")
    expect(rows.nth(2)).to_contain_text("上传失败")
    expect(rows.nth(3)).to_contain_text("保存结果待确认")
    expect(rows.nth(3)).not_to_contain_text("上传失败")
    expect(rows.nth(4)).to_contain_text("已保存，识别进度待确认")
    if button == "#chatAttachBtn":
        expect(page.locator("#chatMessages")).to_contain_text("测试回复")
        expect(page.locator("#chatMessages")).to_contain_text("uncertain.txt — 保存结果待确认")
        expect(page.locator("#chatMessages")).to_contain_text("pending.txt — 已保存，识别进度待确认")
        assert len(chat) == 1 and note.name in chat[0]
        assert all(path.name not in chat[0] for path in (broken, failed, uncertain, pending))
    else:
        assert chat == []
    expect(page.locator("#documentPreviewDialog")).to_be_hidden()
    rows.nth(4).get_by_role("button", name="预览").click()
    expect(page.locator("#documentPreviewTitle")).to_have_text(pending.name)
    expect(page.locator("#documentPreviewStatus")).to_contain_text("识别进度待确认")
    expect(page.locator("#documentsList .document-card").filter(has_text=pending.name)).to_contain_text("已保存，识别进度待确认")
    assert names(student, a) == sorted([note.name, broken.name, uncertain.name, pending.name])


def test_acknowledged_upload_survives_list_refresh_failure(page, workspace):
    student, a, _, note = workspace
    held = []
    page.route(f"**/api/projects/{a}", lambda r: held.append(r), times=1)
    with page.expect_request(lambda r: r.url.endswith("/api/projects/" + a)):
        choose(page, note)
    expect(page.locator("#uploadResult")).to_contain_text("1 个成功")
    expect(page.locator("#chooseFileBtn")).to_be_enabled()
    held[0].fulfill(status=503, json={"detail": "暂时读不到项目"})
    expect(page.locator("#uploadResult")).to_contain_text("刷新")
    expect(page.locator("#uploadResult")).not_to_contain_text("上传失败")
    assert names(student, a) == [note.name]


@pytest.mark.parametrize("button,input_id", [("#chooseFileBtn", "#fileInput"), ("#chatAttachBtn", "#chatFileInput")])
def test_reselect_identical_rejected_selection_fires_change_twice(page, workspace, tmp_path, button, input_id):
    student, a, _, _ = workspace
    files = []
    for i in range(13):
        path = tmp_path / f"input-{i}.txt"
        path.write_text("临时")
        files.append(path)
    page.locator(input_id).evaluate("""input => { input.dataset.changes = 0;
        input.addEventListener('change', () => input.dataset.changes++); }""")
    for changes in (1, 2):
        choose(page, files, button)
        expect(page.locator("#toast")).to_contain_text("一次最多上传 12 个文件")
        expect(page.locator(input_id)).to_have_attribute("data-changes", str(changes))
    assert names(student, a) == []


def test_concurrent_uploads_are_scoped_to_their_projects(page, workspace, tmp_path):
    student, a, b, first = workspace
    second = tmp_path / "second.txt"
    second.write_text("项目乙的临时材料")
    posts, chats = [], []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" and "/documents?" in r.url else None)
    def unexpected_chat(route):
        chats.append(route.request.url)
        route.fulfill(status=503, json={"detail": "测试不调用模型"})

    page.route("**/chat?stream=true", unexpected_chat)
    # Let Chrome send each real file, then control the order in which the UI receives the acknowledgements.
    page.evaluate("""() => {
        window.uploadReceipts = {};
        const fetch = window.fetch.bind(window);
        window.fetch = async (...args) => {
            const response = await fetch(...args);
            const project = new URL(response.url).pathname.match(/projects\\/([^/]+)\\/documents$/)?.[1];
            if (project) await new Promise(resolve => { window.uploadReceipts[project] = resolve; });
            return response;
        };
    }""")
    choose(page, first, "#chatAttachBtn")
    page.wait_for_function("id => Boolean(uploadReceipts[id])", arg=a)
    expect(page.locator("#chooseFileBtn")).to_be_disabled()
    # The drop zone remains reachable while the picker is disabled.
    page.locator("#dropZone").evaluate("""el => { const files = new DataTransfer();
        files.items.add(new File(['duplicate'], 'duplicate.txt'));
        el.dispatchEvent(new DragEvent('drop', {bubbles:true, dataTransfer:files})); }""")
    expect(page.locator("#toast")).to_contain_text("正在上传")
    open_materials(page, student, b)
    expect(page.locator("#chooseFileBtn")).to_be_enabled()
    choose(page, second)
    page.wait_for_function("id => Boolean(uploadReceipts[id])", arg=b)
    open_materials(page, student, a)
    expect(page.locator("#chatAttachBtn")).to_be_disabled()
    expect(page.locator("#uploadResult")).to_contain_text("正在上传")
    open_materials(page, student, b)
    page.evaluate("id => uploadReceipts[id]()", a)
    expect(page.locator("#chooseFileBtn")).to_be_disabled()
    expect(page.locator("#uploadResult")).not_to_contain_text(first.name)
    expect(page.locator("#documentPreviewDialog")).to_be_hidden()
    page.evaluate("id => uploadReceipts[id]()", b)
    expect(page.locator("#uploadResult")).to_contain_text(second.name + " — 上传成功")
    expect(page.locator("#documentPreviewDialog")).to_be_hidden()
    page.locator("#uploadResult").get_by_role("button", name="预览").click()
    expect(page.locator("#documentPreviewTitle")).to_have_text(second.name)
    page.locator("#closeDocumentPreviewBtn").click()
    open_materials(page, student, a)
    expect(page.locator("#uploadResult")).to_contain_text(first.name)
    expect(page.locator("#documentsList")).to_contain_text(first.name)
    expect(page.locator("#chooseFileBtn")).to_be_enabled()
    assert names(student, a) == [first.name] and names(student, b) == [second.name]
    assert len(posts) == 2 and chats == []


def test_retry_same_single_file_after_definite_failure(page, workspace):
    student, a, _, note = workspace
    posts = []
    page.on("request", lambda r: posts.append(r.url) if f"/{a}/documents?" in r.url else None)
    page.route(f"**/{a}/documents?*", lambda r: r.fulfill(status=415, json={"detail": "文件校验失败"}), times=1)
    choose(page, note)
    expect(page.locator("#uploadResult")).to_contain_text("上传失败：文件校验失败")
    assert names(student, a) == []
    choose(page, note)
    expect(page.locator("#documentPreviewTitle")).to_have_text(note.name)
    expect(page.locator("#uploadResult")).to_contain_text("1 个成功，0 个处理失败")
    assert len(posts) == 2 and names(student, a) == [note.name]


def test_committed_multipart_with_truncated_200_json_needs_verification(page, workspace):
    student, a, _, note = workspace
    url = f"{student.base_url}/api/projects/{a}/documents?kind=source"
    posts = []
    page.on("request", lambda r: posts.append(r) if r.method == "POST" and r.url == url else None)
    # Intercept only the response, so the real multipart bytes reach the gateway exactly once.
    cdp = page.context.new_cdp_session(page)
    truncated = b'{"documents":['
    def truncate(event):
        request_id = event["requestId"]
        if event.get("responseStatusCode") != 200:
            cdp.send("Fetch.continueRequest", {"requestId": request_id})
            return
        cdp.send("Fetch.fulfillRequest", {
            "requestId": request_id, "responseCode": 200,
            "responseHeaders": [{"name": "Content-Type", "value": "application/json"}],
            "body": base64.b64encode(truncated).decode("ascii"),
        })

    cdp.on("Fetch.requestPaused", truncate)
    cdp.send("Fetch.enable", {"patterns": [{"urlPattern": url, "requestStage": "Response"}]})
    try:
        with page.expect_response(lambda r: r.url == url) as receipt:
            choose(page, note)
        assert receipt.value.status == 200 and receipt.value.body() == truncated
        box = page.locator("#uploadResult")
        expect(box).to_contain_text("note.txt — 保存结果待确认")
        expect(box).not_to_contain_text("上传失败")
        expect(box).not_to_contain_text("重试")
        expect(page.locator("#documentsList")).to_contain_text(note.name)
        expect(page.locator("#documentPreviewDialog")).to_be_hidden()
        docs = student.get(f"/api/projects/{a}").raise_for_status().json()["documents"]
        assert len(docs) == len(posts) == 1
        assert note.read_text() in docs[0]["extracted_text"]
    finally:
        cdp.detach()


def test_short_receipt_keeps_order_and_distinct_previews_for_identical_names(page, workspace, tmp_path):
    student, a, _, _ = workspace
    filenames = ["same.txt", "omitted.txt", "same.txt", "placeholder.txt", "same.txt", "broken.txt", "last.txt"]
    files = []
    for i, name in enumerate(filenames):
        folder = tmp_path / str(i)
        folder.mkdir()
        path = folder / name
        path.write_text(f"临时材料第 {i} 项")
        files.append(path)
    page.evaluate("""path => {
        const fetch = window.fetch.bind(window);
        window.fetch = async (...args) => {
            const response = await fetch(...args);
            if (!response.url.includes(path)) return response;
            const {documents: rows} = await response.json();
            return Response.json({documents: [rows[0], rows[2], null, rows[4], {document:{original_name:'broken.txt'}}]});
        };
    }""", f"/{a}/documents?")
    choose(page, files)
    box = page.locator("#uploadResult")
    expect(box).to_contain_text("3 个成功，0 个处理失败，4 个保存结果待确认")
    rows = box.locator(".upload-result-item")
    expect(rows).to_have_count(len(files))
    for i, name in enumerate(filenames):
        row = rows.nth(i)
        if name == "same.txt":
            expect(row).to_contain_text("same.txt — 上传成功")
            row.get_by_role("button", name="预览").click()
            expect(page.locator("#documentPreviewBody")).to_contain_text(files[i].read_text())
            page.locator("#closeDocumentPreviewBtn").click()
        else:
            expect(row).to_contain_text(name + " — 保存结果待确认")
            expect(row.get_by_role("button", name="预览")).to_have_count(0)
    assert names(student, a) == sorted(filenames)


@pytest.mark.parametrize("keep_slot", [False, True], ids=["short-ambiguous", "aligned-with-placeholder"])
def test_missing_first_of_two_same_named_receipts(page, workspace, tmp_path, keep_slot):
    _, a, _, first = workspace
    folder = tmp_path / "second"
    folder.mkdir()
    second = folder / first.name
    second.write_text("只能归属于第二份文件的内容")
    page.evaluate("""([path, keepSlot]) => {
        const fetch = window.fetch.bind(window);
        window.fetch = async (...args) => {
            const response = await fetch(...args);
            if (!response.url.includes(path)) return response;
            const {documents: [, second]} = await response.json();
            return Response.json({documents: keepSlot ? [null, second] : [second]});
        };
    }""", [f"/{a}/documents?", keep_slot])
    choose(page, [first, second])
    rows = page.locator("#uploadResult .upload-result-item")
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text("保存结果待确认")
    expect(rows.first.get_by_role("button")).to_have_count(0)
    if keep_slot:
        rows.last.get_by_role("button", name="预览").click()
        expect(page.locator("#documentPreviewBody")).to_contain_text(second.read_text())
    else:
        expect(rows.last).to_contain_text("保存结果待确认")
        expect(rows.last.get_by_role("button")).to_have_count(0)
