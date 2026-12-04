"""An in-flight generation preflight must leave an active chapter editor usable."""
from urllib.parse import urlsplit

import pytest

from test_chapter_ui import action, expect, page, project
from test_workbench import password, workbench


@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
@pytest.mark.parametrize("composing", [False, True], ids=["selection", "chinese-ime"])
def test_remote_edit_preserves_live_editor_during_project_get(page, workbench, batch, composing):
    student, _, _ = workbench
    pid = project(student, "核对正文期间继续编辑")
    project_url = f"{student.base_url}/api/projects/{pid}"
    chapter = f"/api/projects/{pid}/sections/second"
    # The fresh workspace opens its only project automatically. Reopening it here races startup.
    with page.expect_response(lambda r: r.url == project_url + "/chapter-jobs/active") as discovery:
        page.goto(str(student.base_url), wait_until="domcontentloaded")
    assert discovery.value.json() == {"jobs": []}
    page.locator('[data-target="draft-panel"]').click()
    section = page.locator("#draft-sec-second")
    editor = section.locator("textarea")
    generate = action(page, "second", "生成草稿")
    expect(generate).to_be_visible()  # Initial chapter-job discovery has settled.
    button = page.locator("#batchGenerateSectionsBtn") if batch else generate

    writes = []

    def record_write(request):
        path = urlsplit(request.url).path
        if path.startswith("/api/") and request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            writes.append((request.method, path))

    page.on("request", record_write)
    held = []
    page.route(project_url, lambda route: held.append(route), times=1)
    with page.expect_request(lambda r: r.method == "GET" and r.url == project_url):
        button.click()

    prefix, middle, suffix = "我的", "待改", "手稿。"
    editor.click()
    page.keyboard.insert_text(prefix + middle + suffix)
    original = editor.element_handle()
    original.evaluate("(el, [a, b]) => el.setSelectionRange(a, b, 'backward')",
                      [len(prefix), len(prefix + middle)])
    selection = "el => [el.selectionStart, el.selectionEnd, el.selectionDirection]"
    selected = original.evaluate(selection)
    assert selected == [len(prefix), len(prefix + middle), "backward"]
    if composing:
        # Chrome owns this marked text. Refocusing a replacement textarea would end the IME session.
        cdp = page.context.new_cdp_session(page)
        events = original.evaluate_handle("""el => {
            const events = [];
            for (const type of ['compositionstart', 'compositionend']) {
                el.addEventListener(type, () => events.push(type));
            }
            return events;
        }""")
        middle = "研九"
        cdp.send("Input.imeSetComposition", {"text": middle, "selectionStart": 0, "selectionEnd": 1})
        assert events.json_value() == ["compositionstart"]
        selected = original.evaluate(selection)
        assert selected[:2] == [len(prefix), len(prefix) + 1]

    remote = "另一端已保存的研究方法。"
    student.put(chapter, json={"content": remote}).raise_for_status()
    # Let the original GET reach the real gateway only after the independent client has written.
    with page.expect_response(lambda r: r.request.method == "GET" and r.url == project_url) as snapshot:
        held[0].continue_()
    assert snapshot.value.json()["sections"]["second"] == remote
    expect(page.locator("#toast")).to_contain_text("章节已在其他窗口更新")
    expect(section.get_by_text(remote, exact=True)).to_be_visible()
    assert editor.evaluate("(current, original) => current === original", original), "textarea was replaced"
    expect(editor).to_be_focused()
    expect(editor).to_have_value(prefix + middle + suffix)
    assert original.evaluate(selection) == selected

    # Use the focused control directly: a locator fill/press could accidentally restore focus.
    if composing:
        assert events.json_value() == ["compositionstart"]
        cdp.send("Input.insertText", {"text": "研究"})
        assert events.json_value() == ["compositionstart", "compositionend"]
    else:
        page.keyboard.insert_text("研究")
    page.keyboard.insert_text("续写")
    expect(editor).to_have_value(prefix + "研究续写" + suffix)
    caret = len(prefix + "研究续写")
    assert original.evaluate(selection)[:2] == [caret, caret]
    expect(section.get_by_text(remote, exact=True)).to_be_visible()
    expect(action(page, "second", "保留我的编辑")).to_be_visible()
    expect(action(page, "second", "使用最新正文")).to_be_visible()
    assert writes == []
    assert student.get(project_url).raise_for_status().json()["sections"]["second"] == remote
    assert student.get("/api/innovation/quota").raise_for_status().json() == {"limit": 1, "spent": 0, "held": 0}
