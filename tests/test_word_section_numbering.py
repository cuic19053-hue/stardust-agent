"""Check the rendered material DOCX and the L02 gate independently."""
import hashlib
import re
from pathlib import Path

import pytest
from docx import Document
from docx.oxml.ns import qn

from server.proposal.material_export import export_material
from server.proposal.outline_fallback import recommended_outline
from server.proposal.storage import Store
from utils.layout_audit import audit


@pytest.fixture(autouse=True)
def enable_material_pipeline(monkeypatch):
    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "true")


def render(tmp_path, method, *, following="", template=None):
    store = Store(tmp_path / "store")
    project = store.create_project(title="纸桥挠度合成研究")
    pid = project["id"]
    state = {"skill_id": "innovation-research", "outline_confirmed": True}
    outline, _ = recommended_outline({"state": state})
    store.update_project(pid, state=state, outline=outline,
                         sections={"method": method, "innovation": following})
    if template:
        doc = store.add_document(pid, "school.docx", str(template), "template",
                                 "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        store.set_template_document(pid, doc["id"])
    export_material(store, pid, tmp_path / "export")
    assert store.get_project(pid)["sections"]["method"] == method
    return tmp_path / "export" / "proposal.docx"


def test_real_fifth_chapter_round_trip(tmp_path):
    raw = (Path(__file__).parent / "fixtures/word_method_c.md").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == "28a0a39eefdd1ff4ab7fa2a10e150a41d9254133c345e37f942d327aa41bec3d"
    method = raw.decode()
    path = render(tmp_path, method)
    paragraphs = Document(path).paragraphs
    texts = [p.text for p in paragraphs]
    chapter = paragraphs[texts.index("五、研究方法与技术路线") + 1:texts.index("六、项目特色与创新")]
    expected = []
    for line in method.splitlines():
        if not line:
            continue
        if line.startswith("### "):
            ordinal, title = line[4:].split(". ", 1)
            expected.append(f"5.{ordinal} {title}")
        elif line.startswith("#### "):
            expected.append("5." + line[5:])
        else:
            expected.append(line.removeprefix("## ").replace("**", ""))
    assert [p.text for p in chapter] == expected
    for p in chapter:
        number = re.match(r"(5(?:\.\d+)+) ", p.text)
        if number:
            level = p._p.pPr.find(qn("w:outlineLvl"))
            assert int(level.get(qn("w:val"))) == number[1].count(".")
    assert "L02 节号连续" in audit(path).passed


def test_standalone_labels_quantities_and_next_chapter(tmp_path):
    body = [
        "### **2.1 测量步骤**", "1. 记录原始读数。", "2.5 mm 为复测读数。",
        "#### 8.1 读数核对", "##### 8.1.1 第三次复测", "#### 1. 第二次核对",
        "### 2.2 周期安排", "### 2.5 mm 标尺", "### 3.14毫米读数",
        "### 0.75% 相对误差", "### 2023.10.01 观测记录", "### 温度 2.5 ℃",
        "|数据|单位|", "|---|---|", "|2.75|mm|",
    ]
    path = render(tmp_path, "\n".join(body), following="### 9.3 结果")
    doc = Document(path)
    texts = [p.text for p in doc.paragraphs]
    start = texts.index("五、研究方法与技术路线") + 1
    assert texts[start:start + 12] == [
        "5.1 测量步骤", "1. 记录原始读数。", "2.5 mm 为复测读数。",
        "5.1.1 读数核对", "5.1.1.1 第三次复测", "5.1.2 第二次核对",
        "5.2 周期安排", "2.5 mm 标尺", "3.14毫米读数", "0.75% 相对误差",
        "2023.10.01 观测记录", "温度 2.5 ℃",
    ]
    assert texts[texts.index("六、项目特色与创新") + 1] == "6.1 结果"
    assert [c.text for c in doc.tables[-1].rows[1].cells] == ["2.75", "mm"]
    assert "L02 节号连续" in audit(path).passed


def test_chinese_markdown_subheads_in_deepseek_draft_stay_inside_chapter_five(tmp_path):
    method = "\n".join([
        "## 研究方法与技术路线", "### 一、研究对象与总体思路", "### 二、具体测量方法",
        "#### （一）对照测量", "#### （二）差异核对", "1. 记录原始读数。",
        "### 三、技术路线", "#### 1、测点设置",
    ])
    path = render(tmp_path, method)
    paragraphs = [p.text for p in Document(path).paragraphs]
    start = paragraphs.index("五、研究方法与技术路线") + 1
    end = paragraphs.index("六、项目特色与创新")
    assert paragraphs[start:end] == [
        "研究方法与技术路线", "5.1 研究对象与总体思路", "5.2 具体测量方法",
        "5.2.1 对照测量", "5.2.2 差异核对", "1. 记录原始读数。",
        "5.3 技术路线", "5.3.1 测点设置",
    ]
    assert {"L01 章号连续", "L02 节号连续"}.issubset(audit(path).passed)


def test_mapped_school_chapter_keeps_school_numbering(tmp_path):
    template = Document()
    template.add_heading("七、学校固定栏目", level=1)
    original = template.add_heading("7.1 学校规定的方法", level=2)._p.xml
    template.add_paragraph("{{section:method}}")
    source = tmp_path / "school.docx"
    template.save(source)
    original_bytes = source.read_bytes()
    path = render(tmp_path, "### 7.1.1 测量步骤\n1. 记录。", template=source)
    doc = Document(path)
    assert next(p._p.xml for p in doc.paragraphs if p.text == "7.1 学校规定的方法") == original
    assert [p.text for p in doc.paragraphs].count("7.1.1 测量步骤") == 1
    assert source.read_bytes() == original_bytes


@pytest.mark.parametrize("bad_label", ["2.1", "5.4", "5.2", "4.2.1", "5.1.1", "5.2.2", "5.2.1.1"])
def test_l02_rejects_wrong_chapter_parent_sequence_or_depth(tmp_path, bad_label):
    doc = Document()
    for heading in ["五、研究方法", "5.1 研究对象", "5.2 研究方法", f"{bad_label} 测量步骤"]:
        doc.add_paragraph(heading)
    path = tmp_path / "invalid.docx"
    doc.save(path)
    assert any(i.rule == "L02" for i in audit(path).fails)


@pytest.mark.parametrize("duplicate", ["5.1.1 核对", "5.1.1 A 组复测"])
def test_l02_rejects_duplicate_nested_sibling(tmp_path, duplicate):
    doc = Document()
    for heading in ["五、方法", "5.1 复测", "5.1.1 记录", duplicate]:
        doc.add_paragraph(heading)
    path = tmp_path / "duplicate.docx"
    doc.save(path)
    assert any(i.rule == "L02" and "5.1.2" in i.detail for i in audit(path).fails)
