"""Additional visible Word content, distinct from cell traversal in PR #198."""
import io

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls
from PIL import Image

from server.proposal import documents


def extract(document):
    stream = io.BytesIO()
    document.save(stream)
    return documents.extract_file("材料.docx", stream.getvalue())


def test_interleaved_tables_keep_original_order_and_paragraph_numbers():
    doc = Document()
    doc.add_paragraph("第一组")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "红队"
    doc.add_paragraph("")
    doc.add_paragraph("第二组")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "蓝队"
    assert extract(doc).source_pages == [
        ("段落 1", "第一组"), ("表格 1 第 1 行", "红队"),
        ("段落 3", "第二组"), ("表格 2 第 1 行", "蓝队"),
    ]


def test_headers_footers_textbox_and_control_do_not_include_comments_or_placeholders():
    doc = Document()
    doc.sections[0].header.paragraphs[0].text = "截止日期为五月九日"
    doc.sections[0].footer.paragraphs[0].text = "限本科生"
    p = doc.add_paragraph("组别为")
    doc.add_comment(p.runs[0], text="批注草案", author="QA")
    for props, text in [("", "本科组"), ("<w:showingPlcHdr/>", "单击填写")]:
        p._p.append(parse_xml(
            f'<w:sdt {nsdecls("w")}><w:sdtPr>{props}</w:sdtPr><w:sdtContent>'
            f'<w:r><w:t>{text}</w:t></w:r></w:sdtContent></w:sdt>'))
    doc.add_paragraph().add_run()._r.append(parse_xml(
        f'<w:pict {nsdecls("w")} xmlns:v="urn:schemas-microsoft-com:vml"><v:rect><v:textbox>'
        '<w:txbxContent><w:p><w:r><w:t>交两份</w:t></w:r></w:p></w:txbxContent>'
        '</v:textbox></v:rect></w:pict>'))
    result = extract(doc)
    assert result.source_pages == [
        ("页眉 1", "截止日期为五月九日"), ("段落 1", "组别为本科组"),
        ("段落 2", "交两份"), ("页脚 1", "限本科生"),
    ]
    assert "批注草案" not in result.text and "单击填写" not in result.text


def _image_doc():
    doc = Document()
    image = io.BytesIO()
    Image.new("RGB", (200, 100), "white").save(image, "PNG")
    doc.add_picture(image)
    return doc


def test_inline_image_ocr_preserves_location_and_confidence(monkeypatch):
    monkeypatch.setattr(documents, "_ocr_image", lambda data: ("金额 7654", 1))
    result = extract(_image_doc())
    assert result.source_pages == [("段落 1", "金额 7654")]
    assert result.low_confidence_count == 1 and "低置信度" in result.warning


@pytest.mark.parametrize("cropped", [True, False])
def test_unreadable_or_cropped_image_is_flagged_without_indexing_hidden_pixels(monkeypatch, cropped):
    def ocr(data):
        if cropped:
            pytest.fail("do not read raw pixels outside a crop")
        raise RuntimeError("sensitive path")

    monkeypatch.setattr(documents, "_ocr_image", ocr)
    doc = _image_doc()
    if cropped:
        fill = doc.element.body.xpath(".//pic:blipFill")[0]
        fill.append(parse_xml(f'<a:srcRect {nsdecls("a")} l="50000"/>'))
    result = extract(doc)
    assert result.text == "" and result.status == "needs_review"
    assert "未能识别" in result.warning and "sensitive" not in result.warning


def test_complex_tables_are_flagged_for_reconciliation():
    doc = Document()
    table = doc.add_table(rows=1, cols=2)
    merged = table.cell(0, 0).merge(table.cell(0, 1))
    merged.text = "名单"
    merged.add_table(rows=1, cols=1).cell(0, 0).text = "李四"
    result = extract(doc)
    assert "嵌套" in result.warning and "合并" in result.warning
    assert "名单" in result.text and result.status == "needs_review"


def test_distinct_margin_locations_do_not_override_body_citations():
    doc = Document()
    section = doc.sections[0]
    section.different_first_page_header_footer = True
    section.first_page_header.paragraphs[0].text = "首页说明"
    section.header.paragraphs[0].text = "通用说明"
    section.footer.paragraphs[0].text = "校方要求"
    doc.add_paragraph("实际正文")
    result = extract(doc)
    assert [ref for ref, _ in result.source_pages] == ["页眉 1", "页眉 2", "段落 1", "页脚 1"]
    assert documents.located_chunks(result.text) == [
        (ref, f"[{ref}] {text}") for ref, text in result.source_pages
    ]
