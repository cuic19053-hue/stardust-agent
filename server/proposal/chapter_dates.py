"""Keep absolute calendar dates in innovation chapters tied to project inputs."""
from __future__ import annotations

import re
from calendar import monthrange
from collections.abc import Iterable

from .materials import requirements
from .project_claims import _chinese_integer

_YEAR = r"(?:[12]\d{3}|[一二][零〇一二三四五六七八九]{3})"
_PART = r"(?:\d{1,2}|[零〇一二三四五六七八九十]{1,3})"
_YEAR_DIGITS = str.maketrans("〇零一二三四五六七八九", "00123456789")
# Keep the end of an abbreviated range with its starting month/year. A
# stand-alone duration such as “持续 15 日” must never be treated as a date.
_DATE = re.compile(
    rf"(?<![\dA-Za-z_])(?:"
    rf"(?:(?P<year>{_YEAR})\s*年\s*)?(?P<month>{_PART})\s*月\s*(?P<day>{_PART})\s*[日号]"
    rf"|(?P<ym_year>{_YEAR})\s*年\s*(?P<ym_month>{_PART})\s*月"
    rf"|(?P<year_only>{_YEAR})年(?![度龄])"
    rf"|(?P<iso_year>[12]\d{{3}})(?P<sep>[-/.])(?P<iso_month>\d{{1,2}})"
    rf"(?:(?P=sep)(?P<iso_day>\d{{1,2}}))?(?!\d|[./]\d)"
    rf")(?:(?P<join>\s*(?:至|到|[～~—–-])\s*)(?:(?P<end_month>{_PART})月)?(?P<end_day>{_PART})[日号])?"
)
_PENDING = "【待补充：项目日期】"
DateParts = tuple[int | None, int | None, int | None]


def _number(raw: str | None) -> int | None:
    if raw is None:
        return None
    return int(raw) if raw.isdecimal() else _chinese_integer(raw)


def _valid_date(year, month, day) -> DateParts | None:
    if not month or month > 12 or (day is not None and not 1 <= day <= monthrange(year or 2000, month)[1]):
        return None
    return year, month, day


def _parts(match: re.Match) -> tuple[DateParts | None, DateParts | None]:
    raw_year = match["year"] or match["ym_year"] or match["iso_year"] or match["year_only"]
    year = int(raw_year.translate(_YEAR_DIGITS)) if raw_year else None
    if match["year_only"]:
        return (year, None, None), None
    month = _number(match["month"] or match["ym_month"] or match["iso_month"])
    raw_day = match["day"] or match["iso_day"]
    day = _number(raw_day)
    first = None if raw_day and day is None else _valid_date(year, month, day)
    second = None
    if match["end_day"] and _number(match["end_day"]) is not None:
        second = _valid_date(year, _number(match["end_month"]) if match["end_month"] else month,
                             _number(match["end_day"]))
    return first, second


def supported_dates(passages: Iterable[str]) -> set[DateParts]:
    allowed = set()
    for passage in passages:
        for match in _DATE.finditer(passage):
            for parts in _parts(match):
                if parts is not None:
                    year, month, day = parts
                    allowed.add(parts)
                    if year:
                        allowed.add((year, None, None))
                    if year and day:
                        allowed.update({(year, month, None), (None, month, day)})
    return allowed


def chapter_date_sources(project, facts, plans, documents, retrieved):
    """Ignore other chapters, example templates, file names and upload timestamps."""
    yield from (str(v) for v in (*facts.values(), *plans.values()))
    for rule in requirements(project)["effective"].values():
        if rule["source_kind"] in {"official", "user"}:
            yield rule["value"]
    originals = {doc["id"]: doc.get("extracted_text") or "" for doc in documents}
    for hit in retrieved:
        text = hit.get("text")
        if text and text in originals.get(hit.get("document_id"), ""):
            yield text


def ground_chapter_dates(content: str, allowed: set[DateParts]) -> str:
    def replace(match: re.Match) -> str:
        first, second = _parts(match)
        if not match["join"]:
            return match[0] if first in allowed else _PENDING
        if first not in allowed:
            # Without the first date an abbreviated end has no calendar anchor.
            return _PENDING
        if second not in allowed:
            return content[match.start():match.end("join")] + _PENDING
        return match[0]

    return _DATE.sub(replace, content)
