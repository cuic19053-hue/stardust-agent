"""Read-only access to a removed chapter's tab-local manuscript in the outline."""
import json

from test_chapter_ui import action, expect, open_drafts, page, project
from test_workbench import password, workbench


def open_archive(tab):
    tab.locator('[data-target="outline-panel"]').click()
    tab.get_by_text("已移出的章节", exact=True).click()
    return tab.locator("#outlineList > details")


def test_removed_chapter_keeps_this_tabs_manuscript_through_reload(page, workbench):
    student, _, _ = workbench
    pid = project(student, "跨窗口手稿")
    path = f"/api/projects/{pid}"
    saved_content = "已保存的研究方法"
    manuscript = "  <样本> & 观察记录\n第二段尚未定稿。  "
    student.put(path + "/sections/second", json={"content": saved_content}).raise_for_status()
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=str(student.base_url))
    open_drafts(page, student, pid)
    writes = []
    page.on("request", lambda req: writes.append((req.method, req.url))
            if path in req.url and req.method not in ("GET", "HEAD") else None)
    page.locator("#draft-sec-second textarea").fill(manuscript)

    other = page.context.new_page()
    open_drafts(other, student, pid)
    expect(other.locator("#draft-sec-second textarea")).to_have_value(saved_content)
    other.locator('[data-target="outline-panel"]').click()
    other.locator("#outlineList .outline-row").nth(1).get_by_title("移出目录").click()
    other.once("dialog", lambda dialog: dialog.accept())
    with other.expect_response(lambda r: r.url.endswith(path + "/outline") and r.request.method == "PUT") as removal:
        other.locator("#saveOutlineBtn").click()
    assert removal.value.ok
    peer_archive = open_archive(other)
    expect(peer_archive.get_by_role("button", name="恢复「研究方法」")).to_be_visible()
    expect(peer_archive.get_by_text("查看「研究方法」的本页未保存稿")).to_have_count(0)
    before = student.get(path).raise_for_status().json()
    assert [row["id"] for row in before["outline"]] == ["first", "last"]
    assert before["sections"]["second"] == saved_content
    assert student.get(path + "/chapter-jobs/active").raise_for_status().json() == {"jobs": []}

    # The generation preflight discovers the removal before submitting any job.
    action(page, "second", "生成草稿").click()
    for reload_tab in (False, True):
        if reload_tab:
            page.reload(wait_until="domcontentloaded")
        expect(page.locator("#draft-sec-second")).to_have_count(0)
        archive = open_archive(page)
        archive.get_by_text("查看「研究方法」的本页未保存稿", exact=True).click()
        assert archive.locator("pre").text_content() == manuscript
        page.bring_to_front()
        page.evaluate("navigator.clipboard.writeText('')")
        archive.get_by_role("button", name="复制本页手稿").click()
        expect(page.locator("#toast")).to_have_text("已复制本页手稿。")
        assert page.evaluate("navigator.clipboard.readText()") == manuscript
        assert archive.locator("textarea").count() == 0
        expect(page.locator("#outlineList .outline-row")).to_have_count(2)

    after = student.get(path).raise_for_status().json()
    for field in ("outline", "sections", "material_revision"):
        assert after[field] == before[field]
    assert after["state"]["_archived_outline"] == before["state"]["_archived_outline"]
    assert writes == []


def test_archive_ignores_empty_stale_and_foreign_recovery(page, workbench):
    student, _, _ = workbench
    pid = project(student, "归档缓存范围")
    other_pid = project(student, "同名章节的另一项目")
    path = f"/api/projects/{pid}"
    saved = "当前归档正文"
    records = {
        "empty": {"base": saved, "content": ""},
        "whitespace": {"base": saved, "content": "  \n"},
        "same_as_saved": {"base": "旧稿", "content": saved},
        "unchanged": {"base": "过时正文", "content": "过时正文"},
        "malformed": {"base": 7, "content": "无效记录"},
    }
    removed_ids = [*records, "foreign", "missing", "reverted"]
    keep = [{"id": "keep", "title": "保留章"}]
    rows = keep + [{"id": sid, "title": sid} for sid in removed_ids]
    student.put(path + "/outline", json={"outline": rows}).raise_for_status()
    for sid in removed_ids:
        student.put(f"{path}/sections/{sid}", json={"content": saved}).raise_for_status()
    student.put(path + "/outline", json={"outline": keep}).raise_for_status()
    open_drafts(page, student, pid)
    prefix = "stardust-section-recovery-v1:"
    entries = {f"{prefix}{pid}\0{sid}\0local": json.dumps(record) for sid, record in records.items()}
    foreign = json.dumps({"base": saved, "content": "私有手稿"})
    entries[f"{prefix}{pid}\0foreign\0user:other"] = foreign
    entries[f"{prefix}{other_pid}\0foreign\0local"] = foreign
    # The save landed after the user typed the original text back into the editor.
    entries[f"{prefix}{pid}\0reverted\0local"] = json.dumps({
        "base": "改回的原文", "submitted": saved, "content": "改回的原文",
    })
    page.evaluate("entries => Object.entries(entries).forEach(([k, v]) => sessionStorage.setItem(k, v))", entries)
    page.reload(wait_until="domcontentloaded")
    archive = open_archive(page)
    for sid in removed_ids:
        expect(archive.get_by_role("button", name=f"恢复「{sid}」")).to_be_visible()
    expect(archive.locator("details > summary")).to_have_text(["查看「reverted」的本页未保存稿"])
    archive.get_by_text("查看「reverted」的本页未保存稿").click()
    expect(archive.locator("pre")).to_have_text("改回的原文")


def test_archive_query_is_scoped_in_memory_and_after_refresh(page, workbench):
    student, _, _ = workbench
    page.goto(str(student.base_url), wait_until="domcontentloaded")
    # The local gateway has a single login. Exercise cloud owner changes through the
    # same recoveryOwner callback used by the editor, including a signed-out state.
    observed = page.evaluate("""() => {
      let owner = 'user:first';
      const project = {id: 'p1', sections: {same: '原文'}};
      const other = {id: 'p2', sections: project.sections};
      const create = () => SectionEdits.create({recoveryOwner: () => owner});
      const editing = create();
      const key = project.id + String.fromCharCode(0) + 'same';
      editing.open(key, '原文');
      editing.record(key, '第一账户手稿');
      const read = () => [editing, create()].map(edits => edits.archivedLocalDraft(project, 'same'));
      const first = read();
      const otherProject = editing.archivedLocalDraft(other, 'same');
      owner = 'user:second';
      const second = read();
      owner = null;
      const signedOut = read();
      return {first, otherProject, second, signedOut};
    }""")
    assert observed == {"first": ["第一账户手稿"] * 2, "otherProject": None,
                        "second": [None, None], "signedOut": [None, None]}
