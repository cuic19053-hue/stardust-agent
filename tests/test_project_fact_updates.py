import io
import uuid

from docx import Document
import pytest
from fastapi.testclient import TestClient

import server.app as app
from proposal import fact_updates as updates
from test_claim_audit import workspace

@pytest.fixture
def project_api(workspace):
    store, _, p = workspace
    outline = [{"id": "abstract", "title": "摘要"}, {"id": "budget", "title": "预算"}]
    p = store.update_project(p["id"], outline=outline, sections={
        "abstract": "项目总预算为0.8万元。样本8000份。去年项目总预算为8000元。",
        "budget": "总预算8000元。差旅预算8000元。"})
    with TestClient(app.app) as client:
        yield client, store, p, "/api/projects/" + p["id"]


def chat(client, base, message, **kwargs):
    result = client.post(base + "/chat", json={"message": message, **kwargs})
    result.raise_for_status()
    return result


def test_chat_correction_all_the_way_to_word(project_api, tmp_path, monkeypatch):
    client, store, p, base = project_api
    template = Document()
    # Converted official forms can omit even Word's built-in heading styles.
    for name in ("Heading 1", "Heading 2", "List Bullet", "List Number", "Table Grid"):
        template.styles[name].delete()
    slot = template.add_table(1, 2)
    slot.cell(0, 0).text = "项目摘要"
    amounts = template.add_table(3, 2)
    for row, label in zip(amounts.rows, ["费用项目", "设备费", "合计"]):
        row.cells[0].text = label
    amounts.cell(0, 1).text = "预算金额（元）"
    approval = template.add_table(1, 2)
    approval.cell(0, 0).text = "导师意见"
    buffer = io.BytesIO()
    template.save(buffer)
    client.post(base + "/documents?kind=template", files={"files": ("原表.docx", buffer.getvalue())}).raise_for_status()
    chat(client, base, "预算八千")
    assert "确认" in chat(client, base, "改成一万二，其中四千是设备费", idempotency_key=uuid.uuid4().hex).json()["message"]
    before = store.get_project(p["id"])
    assert not before["state"].get("budget")
    plan = client.get(base + "/fact-update").json()["plan"]
    assert plan["previous"]["budget"] == "8000元"
    assert plan["changes"] == {"budget": "12000元", "equipment_budget": "4000元"}
    assert [x["title"] for x in plan["impacts"]] == ["摘要", "预算", "预算"]
    body = {"token": plan["token"]}
    for _ in range(2):
        client.post(base + "/fact-update", json=body).raise_for_status()
    saved = store.get_project(p["id"])
    assert len(saved["state"][updates.HISTORY]) == 1
    assert saved["state"]["confirmed_facts"]["equipment_budget"] == "4000元"
    assert saved["sections"]["abstract"] == "项目总预算为12000元。样本8000份。去年项目总预算为8000元。"
    assert saved["sections"]["budget"] == "总预算12000元。差旅预算8000元。\n设备费预算为4000元。"
    exported = client.post(base + "/export")
    exported.raise_for_status()
    download = client.get(exported.json()["download_url"])
    download.raise_for_status()
    doc = Document(io.BytesIO(download.content))
    assert doc.tables[0].cell(0, 1).text == saved["sections"]["abstract"]
    assert [row.cells[1].text for row in doc.tables[1].rows] == ["预算金额（元）", "4000", "12000"]
    assert doc.tables[2].cell(0, 1).text == ""

    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "true")
    from proposal.material_export import export_material
    export_material(store, p["id"], tmp_path / "worker-out")
    worker = Document(tmp_path / "worker-out" / "proposal.docx")
    assert saved["sections"]["abstract"] in worker.tables[0].cell(0, 1).text
    assert worker.tables[1].cell(1, 1).text == "4000" and worker.tables[1].cell(2, 1).text == "12000"
    assert worker.tables[2].cell(0, 1).text == ""


def test_stale_plan_withdrawal_and_conflicting_text(project_api):
    client, store, p, base = project_api
    client.put(base + "/facts", json={"budget": "8000元"}).raise_for_status()
    chat(client, base, "请撤回总预算")
    plan = client.get(base + "/fact-update").json()["plan"]
    newer = "总预算8500元。"
    client.put(base + "/sections/budget", json={"content": newer}).raise_for_status()
    assert client.post(base + "/fact-update", json={"token": plan["token"]}).status_code == 409
    plan = client.get(base + "/fact-update").json()["plan"]
    assert plan["manual"][0]["text"] == "总预算8500元"
    client.post(base + "/fact-update", json={"token": plan["token"]}).raise_for_status()
    saved = store.get_project(p["id"])
    assert "budget" not in saved["state"]["confirmed_facts"] and "budget" not in saved["state"]
    assert saved["sections"]["abstract"].startswith("项目总预算为待确认。")
    assert saved["sections"]["budget"] == newer


@pytest.mark.parametrize("text", ["项目预算是八千吗？", "例如预算一万", "计划把其他项目预算改成一万",
                                 "预算一万元，其中两万是设备费", "撤回预算和所有章节", "改为12个月"])
def test_unrelated_text_does_not_stage_a_change(text):
    assert updates.amendment({"state": {}}, text) is None


def test_duration_is_normalized_independently_from_money():
    p = {"id": "p", "state": {"duration": "1年"}, "sections": {"s": "项目周期12个月，材料保存12个月。"}}
    p["state"][updates.PENDING] = updates.amendment(p, "实施周期更正为18个月")
    plan, sections = updates.build_plan(p)
    assert plan["changes"] == {"duration": "18个月"} and sections["s"] == "项目周期18个月，材料保存12个月。"


def test_one_turn_correction_handles_tables_without_touching_other_totals_or_archived_sections():
    p = {"id": "p", "state": {"_archived_outline": [{"id": "retired"}]}, "outline": [{"id": "budget", "title": "预算"}],
         "sections": {"budget": "| 合计 | 8000元 |\n| 样本总计 | 8000份 |", "retired": "项目预算8000元。"}}
    p["state"][updates.PENDING] = updates.amendment(p, "项目预算从八千元改成12000元")
    plan, revised = updates.build_plan(p)
    assert plan["previous"]["budget"] == "8000元"
    assert revised == {"budget": "| 合计 | 12000元 |\n| 样本总计 | 8000份 |", "retired": "项目预算8000元。"}
