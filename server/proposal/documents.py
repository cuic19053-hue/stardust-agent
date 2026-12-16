from __future__ import annotations

import codecs
import io
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Any

from docx import Document
from docx.text.paragraph import Paragraph
from pypdf import PdfReader

from .pdf_content import read_page
from .pdf_tables import boundary_warning, native_table_text
from .word_content import margin_text, prepare_body, table_rows

ALLOWED_EXTENSIONS = {".docx", ".pdf", ".txt", ".md", ".png", ".jpg", ".jpeg", ".webp"}
MAX_UPLOAD_BYTES = 50_000_000  # Decimal MB, within the Supabase Free file-size ceiling.
MAX_PDF_PAGES = 100
MAX_REVIEW_CHARS = 200_000
CHUNK_CHARS = 900
CHUNK_OVERLAP = 120
_OCR_LOCK = Lock()
LOCATOR = re.compile(r"^\[(第\s*\d+\s*页|(?:段落|页眉|页脚)\s*\d+|表格\s*\d+\s*第\s*\d+\s*行|行\s*\d+|图片 OCR)\][ \t]*", re.MULTILINE)


@dataclass
class Extraction:
    text: str
    warning: str = ""
    low_confidence_count: int = 0
    status: str = "ready"
    source_pages: list[tuple[str, str]] | None = None

    def __post_init__(self):
        # The confirmation limit applies to the final text including location labels.
        if self.status != "error" and len(self.text) > MAX_REVIEW_CHARS:
            self.status = "needs_review"
            self.warning = (
                f"{self.warning} 含来源标记的文字超过 {MAX_REVIEW_CHARS:,} 字符，"
                "请拆分上传或缩短校对文字后再确认。"
            ).strip()


def _clean_text(text: str) -> str:
    text = text.replace("\x00", " ")
    # Start only once per run. A long space-padded line without a newline otherwise
    # makes the regex try every suffix of the same run.
    text = re.sub(r"(?<![ \t])[ \t]+\n", "\n", text)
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

        with Image.open(io.BytesIO(image)) as source:
            image = np.asarray(source.convert("RGB"))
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
        low, warnings = prepare_body(document, _ocr_image)
        parts = list(margin_text(document, "header"))
        paragraph_index = table_index = 0
        for block in document.iter_inner_content():
            if isinstance(block, Paragraph):
                paragraph_index += 1
                text = block.text.strip()
                if text:
                    parts.append((f"段落 {paragraph_index}", text))
                continue
            table_index += 1
            for row_index, row_text in table_rows(block):
                parts.append((f"表格 {table_index} 第 {row_index} 行", row_text))
        parts.extend(margin_text(document, "footer"))
        if not parts:
            warnings.append("Word 未能识别出文字，请核对原件或手动补充。")
        if low:
            warnings.append(f"发现 {low} 行低置信度 OCR 文字，请核对。")
        return Extraction(
            text=_clean_text("\n".join(f"[{ref}] {text}" for ref, text in parts)),
            source_pages=parts,
            status="needs_review" if warnings else "ready",
            warning=" ".join(dict.fromkeys(warnings)),
            low_confidence_count=low,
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
        warnings = []
        for page_no, page in enumerate(reader.pages, 1):
            previous = pages[-1][1] if pages and pages[-1][0] == f"第 {page_no - 1} 页" else ""
            native = native_table_text(page, page.extract_text() or "", previous)
            text, page_low, issues = read_page(
                page, page_no, data, _clean_text(native), _ocr_image,
            )
            low_confidence += page_low
            warnings.extend(issues)
            if previous and (warning := boundary_warning(previous, text, page_no - 1)):
                warnings.append(warning)
            if text:
                pages.append((f"第 {page_no} 页", text))
        full_text = _clean_text("\n\n".join(f"[{ref}]\n{text}" for ref, text in pages))
        status = "needs_review" if not full_text or warnings else "ready"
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
    if not _clean_text(text):
        return Extraction(text="", status="needs_review", source_pages=[],
                          warning="图片未能识别出文字，请核对原图或手动补充。")
    warning = f"发现 {low} 行低置信度 OCR 文字，请核对。" if low else ""
    return Extraction(
        text=_clean_text(f"[图片 OCR]\n{text}"),
        warning=warning,
        low_confidence_count=low,
        source_pages=[("图片 OCR", text)],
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


def _verbatim_chunks(page: str) -> Iterator[str]:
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
    """Retain PDF page locations and separate Word tables, margins and prose."""
    if text.strip() == "[图片 OCR]":
        return []
    pages = re.split(r"(?m)^(\[第[ \t]*\d+[ \t]*页\][ \t]*\r?)$", text.strip())
    chunks = []
    if len(pages) > 1 and not pages[0]:
        for heading, body in zip(pages[1::2], pages[2::2]):
            if body.strip():
                ref = heading.strip()[1:-1]
                chunks.extend((ref, passage) for passage in _verbatim_chunks((heading + body).rstrip()))
        return chunks

    # Pack complete labelled blocks, preserving the label on every continuation
    # of a long row/line. Keep headers and footers out of body citations.
    labels = list(LOCATOR.finditer(text))
    prefix = text[:labels[0].start()] if labels else text
    chunks.extend((f"片段 {i}", part) for i, part in enumerate(split_into_chunks(prefix), 1))
    start = 0
    ref = ""
    current_table = ""
    for index, label in enumerate(labels):
        end = labels[index + 1].start() if index + 1 < len(labels) else len(text)
        margin = label[1].startswith(("页眉", "页脚"))
        table = label[1].partition("第")[0] if label[1].startswith("表格") else ""
        if ref and (margin or table != current_table or end - start > CHUNK_CHARS):
            chunks.append((ref, text[start:label.start()].strip()))
            ref = ""
        if not ref:
            start, ref, current_table = label.start(), label[1], table
        if margin or end - start > CHUNK_CHARS:
            chunks.extend((ref, part) for part in _verbatim_chunks(text[start:end].rstrip()))
            ref = ""
    if ref:
        chunks.append((ref, text[start:].strip()))
    return chunks
