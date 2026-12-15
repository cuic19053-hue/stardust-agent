"""Word extraction retains budget entries inside nested tables."""
import io

from docx import Document

from server.proposal.documents import extract_file


def test_nested_table_budget_is_preserved():
    document = Document()
    outer_table = document.add_table(rows=1, cols=1)
    outer_cell = outer_table.cell(0, 0)
    outer_cell.text = "预算明细"

    inner_table = outer_cell.add_table(rows=2, cols=2)
    inner_table.cell(0, 0).text = "设备费"
    inner_table.cell(0, 1).text = "3000元"
    inner_table.cell(1, 0).text = "耗材费"
    inner_table.cell(1, 1).text = "2000元"

    buffer = io.BytesIO()
    document.save(buffer)
    extraction = extract_file("budget.docx", buffer.getvalue())

    assert "预算明细" in extraction.text
    assert "设备费 | 3000元" in extraction.text
    assert "耗材费 | 2000元" in extraction.text
    assert extraction.source_pages == [
        ("表格 1 第 1 行", "预算明细\n设备费 | 3000元\n耗材费 | 2000元"),
    ]


def test_plain_table_text_and_locations_are_preserved():
    document = Document()
    document.add_paragraph("项目预算")
    table = document.add_table(rows=1, cols=3)
    table.cell(0, 0).text = "设备费"
    table.cell(0, 1).text = "3000元"
    # The third cell is empty and should not introduce another separator.
    buffer = io.BytesIO()
    document.save(buffer)

    extraction = extract_file("plain.docx", buffer.getvalue())

    assert extraction.text == "[段落 1] 项目预算\n[表格 1 第 1 行] 设备费 | 3000元"
    assert extraction.source_pages == [
        ("段落 1", "项目预算"),
        ("表格 1 第 1 行", "设备费 | 3000元"),
    ]


def test_deep_nested_tables_keep_surrounding_paragraphs_in_order():
    document = Document()
    cell = document.add_table(rows=1, cols=1).cell(0, 0)
    cell.text = "预算开始"
    inner_cell = cell.add_table(rows=1, cols=1).cell(0, 0)
    inner_cell.text = "设备清单"
    deepest = inner_cell.add_table(rows=1, cols=2)
    deepest.cell(0, 0).text = "设备费"
    deepest.cell(0, 1).text = "3000元"
    inner_cell.add_paragraph("清单结束")
    cell.add_paragraph("预算结束")
    buffer = io.BytesIO()
    document.save(buffer)

    extraction = extract_file("deep.docx", buffer.getvalue())

    expected = "预算开始\n设备清单\n设备费 | 3000元\n清单结束\n预算结束"
    assert extraction.text == f"[表格 1 第 1 行] {expected}"
    assert extraction.source_pages == [("表格 1 第 1 行", expected)]
