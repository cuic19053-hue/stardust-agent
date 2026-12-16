"""Combine PDF page text, visible form fields and scans, preserving page attribution."""
from __future__ import annotations

import io
import re
from collections import Counter, defaultdict
from contextlib import closing

from utils.pdfium_render import open_pdf, save_page_png

# PDF annotation and text-field flags. Ignore non-viewable widgets and passwords.
_NOT_VISIBLE = 1 | 2 | 32
_PASSWORD = 1 << 13


def _text_fields(page):
    """Read page widgets only. A form's global field dictionary also contains off-page data."""
    if "/Annots" not in page:
        return
    for ref in page["/Annots"]:
        widget = ref.get_object()
        if widget.get("/Subtype") != "/Widget" or int(widget.get("/F", 0)) & _NOT_VISIBLE:
            continue
        rect = widget["/Rect"] if "/Rect" in widget else None
        if not rect or len(rect) != 4:
            continue
        left, bottom, right, top = rect
        box = page.cropbox
        if min(right, box.right) <= max(left, box.left) or min(top, box.top) <= max(bottom, box.bottom):
            continue
        # A widget can inherit type, value, and flags from different ancestors.
        attrs = {}
        node = widget
        for _ in range(16):
            for key in ("/FT", "/Ff", "/V", "/T"):
                if key in node:
                    attrs.setdefault(key, node[key])
            if "/Parent" not in node:
                break
            node = node["/Parent"]
        else:
            raise ValueError("Unresolved form field hierarchy")
        if attrs.get("/FT") != "/Tx" or int(attrs.get("/Ff", 0)) & _PASSWORD:
            continue
        value = attrs.get("/V")
        if isinstance(value, str) and value.strip():
            yield f"表单 {attrs.get('/T') or '文本框'}：{value.strip()}"


def _scan(data, page_index, native):
    """Rasterize the visible page, not the original (possibly cropped) image bytes."""
    with io.BytesIO() as buffer:
        with open_pdf(data) as document, closing(document[page_index]) as page:
            width, height = page.get_size()
            if native:
                from pypdfium2.raw import FPDF_PAGEOBJ_IMAGE

                # Avoid running OCR across entire text documents for a repeated logo.
                area = 0.0
                for obj in page.get_objects(filter=[FPDF_PAGEOBJ_IMAGE]):
                    left, bottom, right, top = obj.get_bounds()
                    area += abs((right - left) * (top - bottom))
                if area < width * height * 0.05:
                    return None
            scale = min(2.5, 4096 / max(width, height))
            save_page_png(page, buffer, scale=scale)
        return buffer.getvalue()


def _supplement(native, scanned):
    """Match complete native rows once, even when OCR emits one line per cell."""
    def key(line):
        return "".join(line.split()).casefold()

    def words(line):
        return " ".join(line.casefold().split())

    seen = Counter()
    widths = defaultdict(set)
    inline = {}
    for line in native.splitlines():
        row = tuple(key(cell) for cell in line.split("|"))
        seen[row] += 1
        if len(row) > 1 and all(row):
            widths[row[0]].add(len(row))
            inline[words(line.replace("|", " "))] = row

    lines = [line for line in scanned.splitlines() if line.strip()]
    keys = [key(line) for line in lines]
    extra = []
    i = 0
    while i < len(lines):
        # Never subtract individual cells: a different expense can cost the same.
        for width in sorted(widths.get(keys[i], ()), reverse=True):
            row = tuple(keys[i:i + width])
            if len(row) == width and seen[row]:
                break
        else:
            width = 1
            row = tuple(keys[i].split("|"))
            if not seen[row]:
                row = inline.get(words(lines[i]))
        if seen[row]:
            seen[row] -= 1
        else:
            extra.append(lines[i])
        i += width
    return "\n".join(extra)


def read_page(page, number, data, native, ocr):
    label = f"第 {number} 页"
    warnings = []
    try:
        fields = list(_text_fields(page))
    except Exception:
        fields = []
        warnings.append(f"{label}未能识别表单字段，请核对原件。")
    if fields:
        warnings.append(f"{label}含表单字段，请核对填写值。")

    extra = ""
    low = 0
    incomplete = False
    scanned_page = False
    try:
        # Only render when a page has no text or embeds raster content.
        if not (native or fields) or len(page.images):
            scanned_page = True
            image = _scan(data, number - 1, native)
            if image is not None:
                scanned, low = ocr(image)
                extra = _supplement(native, scanned)
                if not scanned.strip() and not fields:
                    incomplete = True
    except Exception:
        # The existing text is still useful if OCR or the renderer is unavailable.
        incomplete = True

    page_number = rf"(?:第\s*|Page\s*)?{number}(?:\s*页)?(?:\s*/\s*\d+)?"
    if scanned_page and not fields and re.fullmatch(page_number, (native + extra).strip(), re.I):
        native = extra = ""
        incomplete = True
    if incomplete:
        warnings.append(f"{label}未能识别扫描内容，可能为空白页，请核对原件。")
    return "\n".join(filter(None, [native, *fields, extra])), low, warnings
