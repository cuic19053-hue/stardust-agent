"""Keep escaped pipes and empty cells in their original table columns."""
import io

from docx import Document

from server.proposal.markdown_tables import pipe_cells


def test_escaped_pipe_stays_in_one_cell():
    assert pipe_cells(r"| A\|B | 100 |") == ["A|B", "100"]


def test_plain_backslash_is_preserved():
    assert pipe_cells(r"| C:\data | 100 |") == [r"C:\data", "100"]


def test_trailing_backslash_is_preserved():
    assert pipe_cells("| A\\") == ["A\\"]


def test_empty_middle_cell_is_preserved():
    assert pipe_cells("| A | | 100 |") == ["A", "", "100"]


def test_empty_last_cell_is_preserved():
    assert pipe_cells("| A | |") == ["A", ""]


def test_empty_first_cell_is_preserved():
    assert pipe_cells("| | 100 |") == ["", "100"]


def test_escaped_pipe_at_end_is_preserved():
    assert pipe_cells(r"| A\|") == ["A|"]


def test_exported_word_keeps_escaped_pipe_in_one_cell():
    from server.proposal.exporter import _append_draft

    content = "| Item | Amount |\n| --- | --- |\n| A\\|B | 100 |"
    project = {
        "state": {"skill_id": "social-survey"},
        "outline": [{"id": "budget", "title": "Budget"}],
        "sections": {"budget": content},
        "diagrams": [], "_documents": [],
    }
    document = Document()
    _append_draft(document, project, False)
    stream = io.BytesIO()
    document.save(stream)
    stream.seek(0)
    table = Document(stream).tables[0]
    assert [[c.text for c in row.cells] for row in table.rows] == [
        ["Item", "Amount"], ["A|B", "100"],
    ]


def test_material_blocks_keep_escaped_pipe_in_one_cell():
    from server.proposal.material_export import blocks

    content = "| Item | Amount |\n| --- | --- |\n| A\\|B | 100 |"
    assert blocks(content) == [{
        "type": "table", "rows": [["Item", "Amount"], ["A|B", "100"]], "header_rows": 1,
    }]


def test_budget_amount_offset_skips_escaped_pipe_in_description():
    from server.proposal.amendment_agents import _mentions

    body = (
        "| 科目 | 说明 | 金额（元） |\n| --- | --- | --- |\n"
        "| 申请资助 | note\\|100 | 100 |"
    )
    mentions = _mentions({"budget": body}, "申请资助")
    assert len(mentions) == 1
    mention = mentions[0]
    assert mention.start == body.rindex("100")
    assert body[mention.start:mention.end] == "100"
