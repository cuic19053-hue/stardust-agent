from __future__ import annotations

import io
import codecs
import re
import zipfile
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Any

from docx import Document
from docx.text.paragraph import Paragraph
from pypdf import PdfReader

from utils.pdfium_render import open_pdf, save_page_png

ALLOWED_EXTENSIONS = {".docx", ".pdf", ".txt", ".md", ".png", ".jpg", ".jpeg", ".webp"}
MAX_UPLOAD_BYTES = 50_000_000  # Decimal MB, within the Supabase Free file-size ceiling.
MAX_PDF_PAGES = 100
CHUNK_CHARS = 900
CHUNK_OVERLAP = 120
_OCR_LOCK = Lock()


@dataclass
class Extraction:
    text: str
    warning: str = ""
    low_confidence_count: int = 0
    status: str = "ready"
    source_pages: list[tuple[str, str]] | None = None


def _clean_text(text: str) -> str:
    text = text.replace("\x00", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _decode_text(data: bytes) -> tuple[str, str]:
    """Decode common text encodings without silently inserting replacement characters."""
    warning = ""
    try:
        if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
            text = data.decode("utf-32")
        elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            text = data.decode("utf-16")
        else:
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = data.decode("gb18030")
                warning = "已按中文文本编码读取，请检查识别文字。"
    except UnicodeError as exc:
        raise ValueError("无法识别文本编码，请另存为 UTF-8 后重新上传；原文件已保留。") from exc
    if "\x00" in text:
        raise ValueError("文本中包含无法识别的字符，请另存为 UTF-8 后重新上传；原文件已保留。")
    if "\ufffd" in text:
        warning = "文本中包含替换字符，请检查原文件是否存在乱码。"
    return text, warning


@lru_cache(maxsize=1)
def _ocr_engine():
    try:
        from rapidocr import RapidOCR
    except ImportError as exc:
        raise RuntimeError(
            "本机 OCR 组件尚未安装。请在项目环境执行：pip install -r server/requirements.txt"
        ) from exc
    return RapidOCR()


def _ocr_image(image: Any) -> tuple[str, int]:
    if isinstance(image, (bytes, bytearray)):
        from PIL import Image
        import numpy as np

        image = np.asarray(Image.open(io.BytesIO(image)).convert("RGB"))
    with _OCR_LOCK:
        result = _ocr_engine()(image)
    texts = list(getattr(result, "txts", ()) or ())
    scores = list(getattr(result, "scores", ()) or ())
    lines: list[str] = []
    low = 0
    for index, value in enumerate(texts):
        value = str(value).strip()
        if not value:
            continue
        lines.append(value)
        score = float(scores[index]) if index < len(scores) else 0.0
        if score < 0.72:
            low += 1
    return "\n".join(lines), low


def _docx_cell_text(cell) -> str:
    """Read a cell's paragraphs and nested tables in their original order."""
    texts = []
    for block in cell.iter_inner_content():
        if isinstance(block, Paragraph):
            text = block.text.strip()
            if text:
                texts.append(text)
        else:
            for row in block.rows:
                cell_texts = []
                for inner_cell in row.cells:
                    text = _docx_cell_text(inner_cell)
                    if text:
                        cell_texts.append(text)
                if cell_texts:
                    texts.append(" | ".join(cell_texts))
    return "\n".join(texts)


def extract_file(filename: str, data: bytes) -> Extraction:
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(f"暂不支持 {ext or '无扩展名'} 文件。支持 Word、PDF、TXT、Markdown 和常见图片。")
    if not data:
        raise ValueError("上传文件为空。")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("单个文件最大支持 50 MB。")

    if ext == ".docx":
        # Compressed upload size alone does not bound the parser's memory use.
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if (len(entries) > 5000 or sum(item.file_size for item in entries) > 150_000_000
                    or any(item.flag_bits & 1 for item in entries)
                    or any(item.filename.endswith(".xml") and item.file_size > 10_000_000 for item in entries)):
                raise ValueError("Word 解压后内容过大或包含加密条目，请拆分材料后重新识别。")
        document = Document(io.BytesIO(data))
        parts: list[tuple[str, str]] = []
        for index, paragraph in enumerate(document.paragraphs, 1):
            text = paragraph.text.strip()
            if text:
                parts.append((f"段落 {index}", text))
        for table_index, table in enumerate(document.tables, 1):
            for row_index, row in enumerate(table.rows, 1):
                cell_texts = []
                for cell in row.cells:
                    text = _docx_cell_text(cell)
                    if text:
                        cell_texts.append(text)
                row_text = " | ".join(cell_texts)
                if row_text:
                    parts.append((f"表格 {table_index} 第 {row_index} 行", row_text))
        return Extraction(
            text=_clean_text("\n".join(f"[{ref}] {text}" for ref, text in parts)),
            source_pages=parts,
        )

    if ext in {".txt", ".md"}:
        text, warning = _decode_text(data)
        if len(text) > 1_000_000:
            text = text[:1_000_000]
            warning = " ".join(filter(None, [warning, "文件文字超过 100 万字符，仅提取前 100 万字符；原文件完整保留。"]))
        numbered_lines = []
        source_pages = []
        line_no = 0
        for line in text.splitlines():
            # Blank lines still occupy a location in the original file.
            line_no = line_no + 1
            if line.strip():
                numbered_lines.append(f"[行 {line_no}] {line}")
                source_pages.append((f"行 {line_no}", line))
        return Extraction(
            text=_clean_text("\n".join(numbered_lines)),
            source_pages=source_pages,
            warning=warning,
        )

    if ext == ".pdf":
        reader = PdfReader(io.BytesIO(data))
        if len(reader.pages) > MAX_PDF_PAGES:
            raise ValueError(f"PDF 最多支持 {MAX_PDF_PAGES} 页。")
        pages: list[tuple[str, str]] = []
        low_confidence = 0
        ocr_warning = ""
        for page_no, page in enumerate(reader.pages, 1):
            text = _clean_text(page.extract_text() or "")
            if not text:
                try:
                    with io.BytesIO() as buffer:
                        with open_pdf(data) as document, closing(document[page_no - 1]) as scan:
                            save_page_png(scan, buffer, scale=2.5)
                        text, page_low = _ocr_image(buffer.getvalue())
                    low_confidence += page_low
                except ImportError:
                    ocr_warning = f"第 {page_no} 页是扫描图，但 PDF 图像读取组件不可用。"
                except Exception as exc:
                    ocr_warning = f"第 {page_no} 页未能识别扫描文字：{exc}"
            if not text and not ocr_warning:
                ocr_warning = f"第 {page_no} 页未能识别文字，可能为空白页或扫描内容。"
            if text:
                pages.append((f"第 {page_no} 页", text))
        full_text = _clean_text("\n\n".join(f"[{ref}]\n{text}" for ref, text in pages))
        status = "ready" if full_text else "needs_review"
        warnings = [w for w in [ocr_warning] if w]
        if low_confidence:
            warnings.append(f"发现 {low_confidence} 行低置信度 OCR 文字，请核对。")
        return Extraction(
            text=full_text,
            warning=" ".join(warnings),
            low_confidence_count=low_confidence,
            status=status,
            source_pages=pages,
        )

    text, low = _ocr_image(data)
    warning = f"发现 {low} 行低置信度 OCR 文字，请核对。" if low else ""
    return Extraction(
        text=_clean_text(f"[图片 OCR]\n{text}"),
        warning=warning,
        low_confidence_count=low,
        status="ready" if text.strip() else "needs_review",
        source_pages=[("图片 OCR", text)] if text.strip() else [],
    )


def split_into_chunks(text: str, max_chars: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split text into retrieval-sized chunks without losing paragraph boundaries."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n|\n", text) if p.strip()]
    chunks: list[str] = []
    current = ""
    for paragraph in paragraphs:
        if len(paragraph) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            start = 0
            while start < len(paragraph):
                end = min(start + max_chars, len(paragraph))
                chunks.append(paragraph[start:end])
                if end == len(paragraph):
                    break
                start = max(end - overlap, start + 1)
            continue
        if not current:
            current = paragraph
        elif len(current) + len(paragraph) + 1 <= max_chars:
            current += "\n" + paragraph
        else:
            chunks.append(current)
            tail = current[-overlap:] if overlap else ""
            current = (tail + "\n" + paragraph).strip()
    if current:
        chunks.append(current)
    return chunks


def _pdf_page_chunks(page: str) -> Iterator[str]:
    """Keep verbatim spans for citation checks and the original searchable page label."""
    start = 0
    while start < len(page):
        end = min(start + CHUNK_CHARS, len(page))
        if end < len(page):
            newline = page.rfind("\n", start + CHUNK_CHARS // 2, end)
            if newline >= 0:
                end = newline + 1
        passage = page[start:end].strip()
        if passage:
            yield passage
        if end == len(page):
            break
        start = end - CHUNK_OVERLAP


def located_chunks(text: str) -> list[tuple[str, str]]:
    """Keep a PDF passage and its page together, even when one page needs several chunks."""
    pages = re.split(r"(?m)^(\[第[ \t]*\d+[ \t]*页\][ \t]*\r?)$", text.strip())
    chunks = []
    if len(pages) > 1 and not pages[0]:
        for heading, body in zip(pages[1::2], pages[2::2]):
            if body.strip():
                ref = heading.strip()[1:-1]
                chunks.extend((ref, passage) for passage in _pdf_page_chunks((heading + body).rstrip()))
        return chunks

    for index, passage in enumerate(split_into_chunks(text), 1):
        match = re.search(r"\[(第\s*\d+\s*页|段落\s*\d+|表格\s*\d+\s*第\s*\d+\s*行|行\s*\d+|图片 OCR)\]", passage)
        chunks.append((match[1] if match else f"片段 {index}", passage))
    return chunks
