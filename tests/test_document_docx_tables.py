"""Word merged cells are read once while keeping #199's column positions."""
import io

from docx import Document

from server.proposal.documents import extract_file

MERGED_WARNING = "已按原表列位置读取合并单元格，请核对金额和表头的对应关系。"


def _docx_bytes(builder) -> bytes:
    document = Document()
    builder(document)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _count(extraction, text: str) -> int:
    return sum(row.count(text) for _, row in extraction.source_pages)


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
    assert _count(extraction, "一、项目基本信息") == 1
    assert _count(extraction, "校园食堂食物浪费调研") == 1
    # Merged tables are flagged so users reconcile headers and amounts.
    assert extraction.status == "needs_review"
    assert extraction.warning == MERGED_WARNING


def test_docx_block_merge_reads_origin_once_and_keeps_columns():
    def build(document: Document) -> None:
        table = document.add_table(rows=3, cols=3)
        table.cell(0, 0).merge(table.cell(1, 1)).text = "预算说明"
        table.cell(0, 2).text = "第一年"
        table.cell(1, 2).text = "第二年"
        table.cell(2, 0).text = "合计"
        table.cell(2, 1).merge(table.cell(2, 2)).text = "3000元"

    extraction = extract_file("budget.docx", _docx_bytes(build))

    # The 2x2 block keeps its width as empty slots so 第一年/第二年 stay in column 3.
    assert extraction.source_pages == [
        ("表格 1 第 1 行", "预算说明 |  | 第一年"),
        ("表格 1 第 2 行", " |  | 第二年"),
        ("表格 1 第 3 行", "合计 | 3000元"),
    ]
    assert _count(extraction, "预算说明") == 1
    assert _count(extraction, "3000元") == 1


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
    assert extraction.status == "ready"
