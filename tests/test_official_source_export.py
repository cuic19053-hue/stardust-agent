"""Official notice citations as seen by a student in the project API and downloaded Word."""
import re
from io import BytesIO
from uuid import uuid4

import pytest
from docx import Document
from docx.text.run import Run
from fastapi.testclient import TestClient


OLD_URL = "https://example.edu.cn/notices/detail?year=2026&id=17"
NEW_URL = "https://example.edu.cn/notices/detail?year=2026&id=23"
BODY = "本项目通过现场观察记录校园用水情况。"
FORM_TITLE = "临时学校申报表"
WORD_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


@pytest.fixture
def project(tmp_path, monkeypatch):
    # app constructs its default Store on first import, too.
    monkeypatch.setenv("PROPOSAL_AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    from server import app
    from proposal.retrieval import ProjectRetriever
    from proposal.storage import Store
    from proposal.tools import ProposalTools

    store = Store(tmp_path)
    retriever = ProjectRetriever(store)
    monkeypatch.setattr(retriever.embedder, "revision", lambda: "")  # Local keyword index.
    monkeypatch.setattr(app, "CLOUD_MODE", False)
    monkeypatch.setattr(app, "store", store)
    monkeypatch.setattr(app, "retriever", retriever)
    monkeypatch.setattr(app, "tools", ProposalTools(store, retriever))
    with TestClient(app.app) as client:
        created = client.post("/api/projects", json={"title": "校园用水观察", "skill_id": "innovation-research"})
        created.raise_for_status()
        base = "/api/projects/" + created.json()["id"]
        client.put(base + "/outline", json={"outline": [{"id": "abstract", "title": "项目摘要"}]}).raise_for_status()
        client.put(base + "/sections/abstract", json={"content": BODY}).raise_for_status()
        yield client, base


def details(client, base):
    response = client.get(base)
    response.raise_for_status()
    return response.json()


def upload(client, base, kind, filename, content, mime):
    response = client.post(base + "/documents", params={"kind": kind}, files={"files": (filename, content, mime)})
    response.raise_for_status()
    document = response.json()["documents"][0]["document"]
    assert document["kind"] == kind and document["extraction_status"] == "ready"
    return document


def notice(client, base, title, url):
    content = f"[官方通知：{title}]\n[来源链接] {url}\n请按通知要求填写申报材料。"
    document = upload(client, base, "official", title + ".txt", content.encode(), "text/plain")
    assert document["confirmed"] is False
    return document


def review(client, document, confirmed=True, corrected_text=None):
    payload = {"confirmed": confirmed, "expected_revision": document["review_revision"]}
    if corrected_text is not None:
        payload["corrected_text"] = corrected_text
    response = client.patch(f"/api/documents/{document['id']}/confirm", json=payload)
    response.raise_for_status()
    saved = response.json()["document"]
    assert saved["id"] == document["id"] and saved["confirmed"] is confirmed
    if corrected_text is not None:
        assert saved["extracted_text"] == corrected_text
    return saved


def download_word(client, url):
    response = client.get(url)
    response.raise_for_status()
    assert response.headers["content-type"] == WORD_TYPE
    return Document(BytesIO(response.content))


def export_classic(client, base):
    response = client.post(base + "/export", json={"request_id": uuid4().hex})
    response.raise_for_status()
    receipt = response.json()
    assert receipt["status"] == "completed"
    return receipt, download_word(client, receipt["download_url"])


def export_worker(client, base):
    from server import app, material_worker

    jobs = base + "/material/jobs"
    revision = details(client, base)["material_revision"]
    response = client.post(jobs, json={"kind": "export", "revision": revision, "idempotency_key": uuid4().hex})
    assert response.status_code == 202, response.text
    job_url = jobs + "/" + response.json()["id"]
    assert material_worker.run_one(local_store=app.store)
    status = client.get(job_url)
    status.raise_for_status()
    job = status.json()
    assert job["status"] == "completed", job.get("error")
    return job["result"]["report"], download_word(client, job_url + "/files/proposal.docx?current=true")


def assert_citations(client, base, expected_urls, document=None):
    sources = details(client, base)["state"].get("official_sources", [])
    if document is None:
        _, document = export_classic(client, base)
    # Read displayed text in body paragraphs, including table cells and hyperlink labels.
    paragraphs = []
    for paragraph in document.element.body.xpath(".//w:p"):
        runs = (Run(node, document) for node in paragraph.xpath(".//w:r"))
        paragraphs.append("".join(run.text for run in runs if not run.font.hidden))
    text = "\n".join(paragraphs)
    assert BODY in text
    actual = {
        "project API": sorted(source["url"] for source in sources),
        "downloaded DOCX": sorted(re.findall(r"https?://[^\s（）<>]+", text)),
    }
    expected = sorted(expected_urls)
    assert actual == {"project API": expected, "downloaded DOCX": expected}
    return sources, text


def test_corrected_notice_replaces_previous_url(project):
    client, base = project
    first = notice(client, base, "项目征集通知", OLD_URL)
    assert_citations(client, base, [])
    saved = review(client, first)
    assert_citations(client, base, [OLD_URL])
    review(client, saved, corrected_text=saved["extracted_text"].replace(OLD_URL, NEW_URL))
    assert_citations(client, base, [NEW_URL])


def test_withdrawing_confirmation_removes_only_that_notice(project):
    client, base = project
    first = review(client, notice(client, base, "原申报通知", OLD_URL))
    review(client, notice(client, base, "补充申报通知", NEW_URL))
    assert_citations(client, base, [OLD_URL, NEW_URL])
    review(client, first, confirmed=False)
    _, text = assert_citations(client, base, [NEW_URL])
    assert "原申报通知" not in text and "补充申报通知" in text


def test_deleting_one_of_two_confirmed_notices_keeps_the_surviving_citation(project):
    client, base = project
    first = review(client, notice(client, base, "首份申报通知", OLD_URL))
    second = review(client, notice(client, base, "留存申报通知", OLD_URL))
    assert first["id"] != second["id"]
    assert_citations(client, base, [OLD_URL])
    client.delete(f"/api/documents/{first['id']}").raise_for_status()
    survivor, = details(client, base)["documents"]
    assert survivor["id"] == second["id"] and survivor["confirmed"] is True
    sources, text = assert_citations(client, base, [OLD_URL])
    assert sources[0]["title"] == "留存申报通知"
    assert "留存申报通知" in text and "首份申报通知" not in text
    client.delete(f"/api/documents/{second['id']}").raise_for_status()
    assert_citations(client, base, [])


@pytest.mark.parametrize("renderer", ["classic", "worker"])
@pytest.mark.parametrize("school_form", [False, True], ids=["generic", "uploaded-docx"])
def test_export_entry_renders_confirmed_source_once(project, monkeypatch, renderer, school_form):
    client, base = project
    if school_form:
        form = Document()
        form.add_heading(FORM_TITLE, 0)
        table = form.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "项目摘要"
        file = BytesIO()
        form.save(file)
        template = upload(client, base, "template", "学校表格.docx", file.getvalue(), WORD_TYPE)
        assert details(client, base)["template_document_id"] == template["id"]
    for _ in range(2):
        review(client, notice(client, base, "项目征集通知", OLD_URL))
    if renderer == "worker":
        monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "true")
        monkeypatch.setenv("MATERIAL_WORKER_READY", "true")
        report, doc = export_worker(client, base)
    else:
        report, doc = export_classic(client, base)
    if school_form:
        assert report["template_status"] == "mapped"
        assert FORM_TITLE in [p.text for p in doc.paragraphs]
        assert BODY in doc.tables[0].cell(0, 1).text
    else:
        assert report["template_status"] == "generic"
        assert any("大学生创新创业训练计划" in p.text for p in doc.paragraphs)
        assert (round(doc.sections[0].page_width.mm), round(doc.sections[0].page_height.mm)) == (210, 297)
    _, text = assert_citations(client, base, [OLD_URL], doc)
    assert text.count("项目征集通知") == 1
