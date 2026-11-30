from docx import Document
from docx.enum.table import WD_ROW_HEIGHT_RULE
from docx.oxml import OxmlElement
from docx.shared import Pt
from lxml import etree

from server.proposal.exporter import _fill_labeled_tables, _fill_labeled_paragraphs, _replace_tokens


def project():
    return {"state": {"budget": "0.32万元", "project_name": "校园观察"},
            "sections": {"innovations": "第一段\n第二段", "research_content": "观察路线"},
            "outline": [{"id": "innovations", "title": "创新点"},
                        {"id": "research_content", "title": "研究内容与方法"}]}


def test_physical_cells_and_independent_slots_under_numbered_headings():
    doc = Document()
    pairs = doc.add_table(1, 5)
    pairs.cell(0, 0).merge(pairs.cell(0, 1)).text = "项目名称"
    pairs.cell(0, 3).text = "研究内容"
    vertical = doc.add_table(2, 1)
    vertical.cell(0, 0).text = "4 项目的特色与创新点"
    vertical.rows[1].height = Pt(10)
    vertical.rows[1].height_rule = WD_ROW_HEIGHT_RULE.EXACTLY
    vertical.rows[1]._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
    slot = vertical.cell(1, 0).paragraphs[0]
    slot.add_run().italic = True
    single = doc.add_table(1, 1).cell(0, 0)
    single.text = "1.研究内容："
    single.add_paragraph("")
    single.add_paragraph("2.创新点：")
    single.add_paragraph("")
    single.add_paragraph("")
    assert _fill_labeled_tables(doc, project()) == {"innovations", "research_content"}
    assert pairs.cell(0, 0).text == "项目名称" and pairs.cell(0, 2).text == "校园观察"
    assert pairs.cell(0, 4).text == "观察路线"
    assert vertical.cell(1, 0).text == "第一段\n第二段"
    assert slot.runs[0].italic and vertical.rows[1].height_rule == WD_ROW_HEIGHT_RULE.AT_LEAST
    assert not vertical.rows[1]._tr.xpath("./w:trPr/w:cantSplit")
    assert [p.text for p in single.paragraphs] == ["1.研究内容：", "观察路线", "2.创新点：", "第一段", "第二段"]


def test_leave_review_blocks_existing_answers_and_word_fields_alone():
    doc = Document()
    doc.add_paragraph("指导教师意见")
    signed = doc.add_table(1, 2)
    signed.cell(0, 0).text = "研究内容"
    signed.cell(0, 1).text = "{{section:research_content}}"
    contract = signed._tbl.xml
    doc.add_paragraph("项目资料")
    mixed = doc.add_table(3, 2)
    for row in mixed.rows:
        row.cells[0].text = "研究内容"
    mixed.cell(0, 1).text = "学生已填写并确认的原稿"
    mixed.cell(1, 1).paragraphs[0].add_run()._r.append(OxmlElement("w:fldChar"))
    mixed.cell(2, 1).text = "请导师填写评审意见"
    before = etree.tostring(mixed._tbl)
    found = set()
    assert _replace_tokens(doc, project(), found) == 0 and not found
    assert _fill_labeled_tables(doc, project()) == set()
    assert signed._tbl.xml == contract and etree.tostring(mixed._tbl) == before


def test_budget_total_follows_unit_and_merged_column_not_approved_amount():
    doc = Document()
    for unit in ["元", "万元"]:
        table = doc.add_table(3, 4)
        table.cell(0, 2).text = f"预算金额（{unit}）"
        table.cell(1, 0).merge(table.cell(1, 1)).text = "合计"
        table.cell(2, 0).merge(table.cell(2, 1)).text = "学校批准经费"
    _fill_labeled_tables(doc, project())
    assert doc.tables[0].cell(1, 2).text == "3200.00"
    assert doc.tables[0].cell(2, 2).text == doc.tables[1].cell(1, 2).text == ""


def test_section_heading_does_not_jump_over_table_or_reinterpret_own_output():
    doc = Document()
    doc.add_paragraph("研究内容")
    doc.add_table(1, 1)
    doc.add_paragraph("（请填写研究内容）")
    doc.add_paragraph("创新点")
    doc.add_paragraph("")
    data = project()
    data["sections"]["innovations"] = "研究内容"
    assert _fill_labeled_paragraphs(doc, data) == {"innovations"}
    assert [p.text for p in doc.paragraphs] == ["研究内容", "（请填写研究内容）", "创新点", "研究内容"]


def test_cover_uses_existing_underlined_field_without_adding_a_line():
    doc = Document()
    cover = doc.add_paragraph("项目名称")
    cover.add_run("    ").underline = True
    doc.add_paragraph("申报日期")
    _fill_labeled_paragraphs(doc, project())
    assert [p.text for p in doc.paragraphs] == ["项目名称校园观察", "申报日期"]
    assert cover.runs[1].underline


def test_blank_spacer_before_existing_prose_is_not_an_empty_slot():
    doc = Document()
    cell = doc.add_table(1, 1).cell(0, 0)
    cell.text = "研究内容"
    cell.add_paragraph("")
    cell.add_paragraph("原来保存的学生答复。")
    before = cell._tc.xml
    assert not _fill_labeled_tables(doc, project())
    assert cell._tc.xml == before


def test_numbered_school_equipment_row_receives_amount_only_when_unambiguous():
    doc = Document()
    data = project()
    data["state"]["equipment_budget"] = "4000元"
    for other in ("3. 实验装置试制费", "设备费"):
        table = doc.add_table(3, 3)
        table.cell(0, 1).text = "预算经费（元）"
        table.cell(0, 2).text = "阶段下达经费"
        table.cell(1, 0).text = "2. 仪器设备购置费"
        table.cell(2, 0).text = other
    _fill_labeled_tables(doc, data)
    assert doc.tables[0].cell(1, 1).text == "4000"
    assert not doc.tables[0].cell(1, 2).text and not doc.tables[0].cell(2, 1).text
    assert not any(row.cells[1].text for row in doc.tables[1].rows[1:])
