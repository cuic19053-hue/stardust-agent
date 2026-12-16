"""Word table extraction reads each merged cell once and keeps identical unmerged cells."""
import io

from docx import Document

from server.proposal.documents import extract_file


def _docx_bytes(builder) -> bytes:
    document = Document()
    builder(document)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def test_docx_horizontal_merge_extracted_once():
    def build(document: Document) -> None:
        table = document.add_table(rows=2, cols=4)
        table.cell(0, 0).merge(table.cell(0, 3)).text = "一、项目基本信息"
        table.cell(1, 0).text = "项目名称"
        table.cell(1, 1).merge(table.cell(1, 3)).text = "校园食堂食物浪费调研"

    extraction = extract_file("notice.docx", _docx_bytes(build))

    assert extraction.source_pages == [
        ("表格 1 第 1 行", "一、项目基本信息"),
        ("表格 1 第 2 行", "项目名称 | 校园食堂食物浪费调研"),
    ]
    assert extraction.text == (
        "[表格 1 第 1 行] 一、项目基本信息\n"
        "[表格 1 第 2 行] 项目名称 | 校园食堂食物浪费调研"
    )
    assert extraction.status == "ready"
    assert extraction.warning == ""


def test_docx_vertical_and_block_merge_skip_continuations():
    def build(document: Document) -> None:
        table = document.add_table(rows=3, cols=3)
        table.cell(0, 0).merge(table.cell(1, 1)).text = "预算说明"
        table.cell(0, 2).text = "第一年"
        table.cell(1, 2).text = "第二年"
        table.cell(2, 0).text = "合计"
        table.cell(2, 1).merge(table.cell(2, 2)).text = "3000元"

    extraction = extract_file("budget.docx", _docx_bytes(build))

    assert extraction.source_pages == [
        ("表格 1 第 1 行", "预算说明 | 第一年"),
        ("表格 1 第 2 行", "第二年"),
        ("表格 1 第 3 行", "合计 | 3000元"),
    ]


def test_docx_distinct_cells_with_same_text_are_preserved():
    def build(document: Document) -> None:
        table = document.add_table(rows=2, cols=3)
        table.cell(0, 0).text = "科目"
        table.cell(0, 1).text = "第一年"
        table.cell(0, 2).text = "第二年"
        table.cell(1, 0).text = "差旅费"
        table.cell(1, 1).text = "0"
        table.cell(1, 2).text = "0"

    extraction = extract_file("table.docx", _docx_bytes(build))

    assert extraction.source_pages == [
        ("表格 1 第 1 行", "科目 | 第一年 | 第二年"),
        ("表格 1 第 2 行", "差旅费 | 0 | 0"),
    ]
