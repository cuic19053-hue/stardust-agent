"""A partial non-streaming Ollama response travels through the normal local workbench."""
import json
from zipfile import ZipFile

from test_chapter_ui import action, expect, open_drafts, page
from test_java_chapter_worker import model_server
from test_workbench import password, project_with_material, run_once, workbench


def test_interrupted_response_is_recoverable_without_spending_quota(page, workbench, tmp_path, monkeypatch):
    student, worker, _ = workbench
    base = project_with_material(student)
    chapter = base + "/sections/six"
    manuscript = "学生已保存的手稿。"
    partial = "已观察图书馆入口，下一步将按时段记录"
    student.put(chapter, json={"content": manuscript}).raise_for_status()
    open_drafts(page, student, base.split("/")[-1])
    with page.expect_response(lambda r: r.url.endswith(chapter + "/generate") and r.ok) as submitted:
        action(page, "six", "生成草稿").click()
    job = submitted.value.json()["job_id"]
    calls = []

    def incomplete_reply(handler, payload):
        calls.append(payload["stream"])
        response = json.dumps({"done": False, "message": {"role": "assistant", "content": partial}}).encode()
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(response)))
        handler.end_headers()
        handler.wfile.write(response)

    with model_server(monkeypatch, incomplete_reply):
        assert run_once(worker, tmp_path)
        assert not run_once(worker, tmp_path)
    assert calls == [False]
    receipt = student.get(chapter + "/jobs/" + job).raise_for_status().json()
    assert receipt["status"] == "completed" and receipt["result"]["usage"]["incomplete"] is True
    expect(page.locator("#javaChapterQuota")).to_have_text("本地生成剩余 1 次 · 预留 0 次")
    expect(page.locator("#draft-sec-six textarea")).to_have_value(manuscript)
    action(page, "six", "历史版本").click()
    history = page.locator("#draft-sec-six .section-versions").filter(has_text=partial)
    expect(history).to_contain_text("起草中断的残稿")
    assert student.get(base).json()["sections"]["six"] == manuscript
    versions = student.get(chapter + "/versions").json()["versions"]
    assert [(v["id"], v["source"]) for v in versions if v["content"] == partial] == [(job, "ai_generation_interrupted")]
    page.locator('[data-target="finish-panel"]').click()
    with page.expect_download() as exported:
        page.locator("#exportBtn").click()
    with ZipFile(exported.value.path()) as docx:
        document = docx.read("word/document.xml").decode()
    assert manuscript in document and partial not in document
