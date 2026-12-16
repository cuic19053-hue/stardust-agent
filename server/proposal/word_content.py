"""Expose Word content omitted by the ordinary paragraph and table iterators.

Only the in-memory parsing copy is normalized. Never follow links, read comments,
or OCR the original pixels of a cropped/floating image.
"""
from __future__ import annotations

import io

from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph

# Bound added OCR work per upload. Report images outside the budget for review.
_MAX_INLINE_OCR = 12


def _cell_text(cell: _Cell) -> str:
    lines = []
    for block in cell.iter_inner_content():
        if isinstance(block, Paragraph):
            if text := block.text.strip():
                lines.append(text)
        else:
            lines.extend(text for _, text in table_rows(block))
    return "\n".join(lines)


def table_rows(table: Table):
    """Read each physical w:tc once, keeping the grid position of each value.

    row.cells aliases one merged cell at multiple coordinates. Horizontal
    spans advance the column cursor. Vertical continuations have their own
    (normally empty) w:tc, so no text is copied from the preceding row.
    """
    for row_number, row in enumerate(table.rows, 1):
        cells = []
        column = row._tr.grid_before
        for tc in row._tr.tc_lst:
            text = _cell_text(_Cell(tc, table))
            if text:
                # Never allocate a gap from an unbounded span in an uploaded file.
                if not 0 <= column < 1024:
                    raise ValueError("Word 表格列数异常，请核对表格或拆分后重新上传。")
                cells.extend([""] * (column - len(cells)))
                cells.append(text)
            column += max(1, tc.grid_span)
        if cells:
            yield row_number, " | ".join(cells)


def _container_text(element, parent):
    """Textboxes and margins may also contain paragraphs interleaved with tables."""
    for block in element:
        if block.tag == qn("w:p"):
            if text := Paragraph(block, parent).text.strip():
                yield text
        elif block.tag == qn("w:tbl"):
            yield from (text for _, text in table_rows(Table(block, parent)))


def _unwrap_controls(body):
    # Controls can wrap blocks, rows, cells or individual runs.
    for control in reversed(body.xpath(".//w:sdt")):
        content = control.find(qn("w:sdtContent"))
        if content is not None and control.find(qn("w:sdtPr") + "/" + qn("w:showingPlcHdr")) is None:
            for child in list(content):
                control.addprevious(child)
        control.getparent().remove(control)


def _inline_text(container, text):
    # Keep the original anchor position, including within an existing run.
    run = container.getparent()
    for i, line in enumerate(text.splitlines()):
        if i:
            container.addprevious(OxmlElement("w:br"))
        node = OxmlElement("w:t")
        node.text = line
        container.addprevious(node)
    run.remove(container)


def _image_blob(document, drawing):
    inline = drawing.find(qn("wp:inline"))
    if inline is None or drawing.find(".//" + qn("a:srcRect")) is not None:
        return None
    if drawing.getparent().xpath("./w:rPr/w:vanish") or inline.xpath('./wp:docPr[@hidden="1" or @hidden="true"]'):
        return None
    blips = list(inline.iter(qn("a:blip")))
    if len(blips) != 1 or blips[0].get(qn("r:link")):
        return None
    rel = document.part.rels.get(blips[0].get(qn("r:embed")))
    if rel is None or rel.is_external or rel.reltype != RT.IMAGE:
        return None
    part = rel.target_part
    if part.content_type not in {"image/png", "image/jpeg", "image/webp"}:
        return None
    # Read dimensions before allocating a full RGB buffer for an embedded image.
    from PIL import Image

    with Image.open(io.BytesIO(part.blob)) as image:
        if image.width * image.height > 32_000_000:
            return None
    return part.blob


def prepare_body(document, ocr):
    body = document.element.body
    warnings = []
    _unwrap_controls(body)
    # A DrawingML textbox can have a second, identical VML fallback. Select
    # just one representation from each enclosing run child.
    for shape in body.xpath(".//w:r/*[.//w:txbxContent]"):
        box = next(shape.iter(qn("w:txbxContent")))
        lines = _container_text(box, document)
        _inline_text(shape, "\n".join(lines))

    low = 0
    missed = 0
    images = body.xpath(".//w:r/w:drawing[.//a:blip]")
    for drawing in images[:_MAX_INLINE_OCR]:
        try:
            blob = _image_blob(document, drawing)
            text, count = ocr(blob) if blob else ("", 0)
            if text.strip():
                _inline_text(drawing, text.strip())
                low += count
            else:
                missed += 1
        except Exception:
            missed += 1
    if len(images) > _MAX_INLINE_OCR:
        warnings.append(f"Word 图片较多，仅提取前 {_MAX_INLINE_OCR} 张图片中的文字，请核对其余图片。")
    if missed:
        warnings.append(f"有 {missed} 张 Word 图片未能识别，请按原件补充文字。")
    if body.xpath(".//w:tc/w:tbl"):
        warnings.append("已按原顺序读取嵌套表格，请对照原件核对内表行数。")
    if body.xpath(".//w:vMerge | .//w:gridSpan[@w:val > 1]"):
        warnings.append("已按原表列位置读取合并单元格，请核对金额和表头的对应关系。")
    return low, warnings


def margin_text(document, kind):
    """Read only section-referenced headers and footers, once per shared part."""
    label, relation = ("页眉", RT.HEADER) if kind == "header" else ("页脚", RT.FOOTER)
    seen = set()
    index = 0
    for properties in document.element.body.xpath("./w:sectPr | ./w:p/w:pPr/w:sectPr"):
        for ref in properties.findall(qn(f"w:{kind}Reference")):
            variant = ref.get(qn("w:type"))
            if variant == "first" and not properties.titlePg_val:
                continue
            if variant == "even" and not document.settings.odd_and_even_pages_header_footer:
                continue
            rel = document.part.rels.get(ref.get(qn("r:id")))
            if not rel or rel.is_external or rel.reltype != relation or rel.target_part in seen:
                continue
            seen.add(rel.target_part)
            for text in _container_text(rel.target_part.element, document):
                index += 1
                yield f"{label} {index}", text
