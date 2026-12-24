"""Recover simple native PDF rows and identify likely continuations without moving evidence."""
from __future__ import annotations

import re
from collections import Counter
from typing import Literal

_SEPARATOR = re.compile(r"[ \t]{2,}|\t")
_BUDGET = re.compile(r"(?:开支|支出|费用|经费|预算)?(?:科目|项目|类别|名称)|category|item|description", re.I)
_COST = re.compile(r"(?:金额|预算金额|预算经费|经费|费用|合计|amount|cost|budget)(?:[（(](?:元|万元|cny|rmb|usd)[)）])?", re.I)
_NAME = re.compile(r"(?:学生)?姓名|name", re.I)
_TIME = re.compile(r"(?:签到|签退|打卡|到场)(?:时间)?|(?:check-?in|sign-?in)(?:time)?|time", re.I)
_MONEY = re.compile(r"[¥￥$]?\s*\d+(?:[,，]\d{3})*(?:\.\d{1,2})?\s*(?:万元|元|CNY|RMB)?", re.I)
_CLOCK = re.compile(r"(?:[01]?\d|2[0-3])[:：][0-5]\d(?:[:：][0-5]\d)?")
_TOTAL = re.compile(r"(?:合计|总计|小计|(?:grand|sub)?total)[:：]?")


def _cells(line):
    if "|" in line:
        return tuple(part.strip() for part in line.split("|"))
    return tuple(part.strip() for part in _SEPARATOR.split(line.strip()) if part.strip())


def _rows(text):
    return [cells for line in text.splitlines() if (cells := _cells(line))]


def _key(row):
    return tuple("".join(cell.split()).casefold() for cell in row)


def _value_type(row):
    """Recognize the value column only where the heading describes both sides."""
    if len(row) >= 2:
        first, *_, last = _key(row)
        if _BUDGET.fullmatch(first) and _COST.fullmatch(last):
            return _MONEY
        if _NAME.fullmatch(first) and _TIME.fullmatch(last):
            return _CLOCK
    return None


def _data(row, header):
    value = _value_type(header)
    return (len(row) == len(header) and all(row) and value is not None
            and bool(value.fullmatch(row[-1])) and not row[0].isdigit())


def native_table_text(page, plain: str, previous: str = "") -> str:
    """Use coordinates only for recognizable tables, with a lossless token check."""
    # Column-major PDFs may put the column headers far apart in the stream.
    previous_header, previous_body = _last_table(_rows(previous))
    open_row = _open_row(previous_header, previous_body)
    if not open_row and not (_COST.search(plain) or _TIME.search(plain)):
        return plain
    try:
        layout = page.extract_text(extraction_mode="layout", layout_mode_space_vertically=False)
    except Exception:
        # Unsupported fonts or positioning must not discard the ordinary text.
        return plain
    if not layout or Counter(layout.split()) != Counter(plain.split()):
        return plain
    lines = layout.splitlines()
    rows = [_cells(line) for line in lines]
    formatted = set()
    header = previous_header if open_row and continuation(previous, layout) else ()
    for i, row in enumerate(rows):
        if _value_type(row):
            header = row
        elif header and _data(row, header):
            if i and rows[i - 1] == header:
                formatted.add(i - 1)
            formatted.add(i)
        elif i == 0 and header and _split_value(rows):
            continue
        else:
            header = ()
    if len(rows) >= 2 and _value_type(rows[-2]) and _open_row(rows[-2], rows[-1:]):
        formatted.add(len(rows) - 2)
    if not formatted:
        return plain
    return "\n".join(" | ".join(rows[i]) if i in formatted else line.strip()
                     for i, line in enumerate(lines))


def _last_table(rows):
    for i in range(len(rows) - 2, -1, -1):
        value = _value_type(rows[i])
        if value:
            body = rows[i + 1:]
            # Keep totals in the extracted text, but stop looking for more rows.
            if value is _MONEY and any(_TOTAL.fullmatch(_key(row)[0]) for row in body):
                break
            return rows[i], body
    return (), []


def _open_row(header, body):
    if len(header) != 2 or not body or len(body[-1]) != 1:
        return False
    label = body[-1][0]
    return (len(label) <= 60 and bool(re.search(r"[A-Za-z\u4e00-\u9fff]", label))
            and not re.search(r"[。？！；：:]$|^(?:第.+[章节页]|注|备注|说明|合计|总计)", label)
            and all(_data(row, header) for row in body[:-1]))


def _split_value(rows):
    if len(rows) < 2 or len(rows[0]) != 1:
        return False
    value = rows[0][0]
    # Small unadorned integers are often running page numbers.
    if value.isdecimal() and (len(value) < 3 or len(value) == 3 and int(value) <= 100):
        return False
    return bool(_CLOCK.fullmatch(value) or _MONEY.fullmatch(value))


def possible_boundary(text: str) -> bool:
    rows = _rows(text)
    return bool(rows and (_split_value(rows) or _value_type(rows[0]) or _last_table(rows)[0]))


def _continuation_kind(left: str, right: str) -> Literal["header", "split"] | None:
    header, body = _last_table(_rows(left))
    after = _rows(right)
    if not header or len(after) < 2 or not _data(after[1], header):
        return None
    if _key(header) == _key(after[0]):
        return "header" if all(_data(row, header) for row in body) else None
    if _open_row(header, body) and _split_value(after) and _value_type(header).fullmatch(after[0][0]):
        return "split"
    return None


def continuation(left: str, right: str) -> bool:
    """Only suggest neighboring evidence. Never synthesize a row or an amount."""
    return _continuation_kind(left, right) is not None


def boundary_warning(left: str, right: str, page_number: int) -> str:
    if continuation(left, right):
        return f"第 {page_number} 页和第 {page_number + 1} 页疑似跨页表格，请对照原页核对行列归属。"
    if _open_row(*_last_table(_rows(left))):
        return f"第 {page_number} 页表格末行可能不完整，未自动关联下一页，请核对。"
    return ""


def table_page(chunk):
    """Match only the original page headers emitted for PDFs."""
    if not (chunk.get("document_id") and chunk.get("id")
            and chunk.get("source_name", "").lower().endswith(".pdf")):
        return None
    ref = chunk.get("source_ref", "")
    match = re.fullmatch(r"第 ([1-9]\d{0,2}) 页", ref)
    if not match or not chunk["content"].startswith(f"[{ref}]\n"):
        return None
    return int(match[1])


def adjacent_chunk(anchor, number, candidates, query=""):
    """Only pair complete, uniquely located pages within this confirmed document."""
    by_ref = {}
    for item in candidates:
        if item.get("document_id") != anchor["document_id"]:
            continue
        ref = item["source_ref"]
        # An incomplete page can look like a broken row in the middle of a table.
        by_ref[ref] = item if ref not in by_ref else None
    active = by_ref.get(anchor["source_ref"])
    if not active or active.get("id") != anchor["id"] or active["content"] != anchor["content"]:
        return None
    text = anchor["content"].partition("\n")[2].strip()
    query = query.strip().casefold()
    best, best_rank = None, 0
    for n in (number - 1, number + 1):
        other = by_ref.get(f"第 {n} 页")
        if not other or table_page(other) != n or other["id"] == anchor["id"]:
            continue
        neighbor = other["content"].partition("\n")[2]
        left, right = (neighbor, text) if n < number else (text, neighbor)
        kind = _continuation_kind(left, right)
        if not kind:
            continue
        # A split row beats a repeated header. If both ends are split, favor
        # the amount at the top or the label at the bottom named by the query.
        rank = 1
        if kind == "split":
            edge = text.splitlines()[0 if n < number else -1].strip().casefold()
            rank = 3 if query and (query in edge or edge in query) else 2
        if rank > best_rank:
            best, best_rank = other, rank
    return best
