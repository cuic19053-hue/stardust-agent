from __future__ import annotations

import re
import io
import zipfile
import hashlib
import json
from collections import Counter
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from docx.enum.table import WD_ROW_HEIGHT_RULE
from docx.oxml.ns import qn
from docx.table import _Cell
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.text.paragraph import Paragraph
from docx.shared import Cm, Pt

from utils.docx_common import harden_table

from .markdown_tables import is_header_separator, pipe_cells
from .sections import visible_section_text
from .storage import ProjectRemovedError, Store, prepare_project_folder

LABEL_FIELDS = {
    # Personal values are copied only from explicitly confirmed project facts.
    "姓名": ("confirmed", "applicant_name", "name"),
    "申请人姓名": ("confirmed", "applicant_name", "name"),
    "学院": ("confirmed", "college"),
    "专业": ("confirmed", "major", "discipline"),
    "家庭年收入": ("confirmed", "family_income"),
    "绩点": ("confirmed", "gpa"),
    "专业排名": ("confirmed", "rank", "ranking"),
    "项目名称": ("state", "project_name"),
    "课题名称": ("state", "project_name"),
    "申报级别": ("level",),
    "项目级别": ("level",),
    "所属学科": ("discipline",),
    "申报学校": ("school",),
    "项目负责人": ("state", "leader_name"),
    "负责人姓名": ("state", "leader_name"),
    "指导教师": ("state", "advisor_name"),
    "指导教师姓名": ("state", "advisor_name"),
    "项目周期": ("state", "duration"),
    "实施周期": ("state", "duration"),
    "起止时间": ("state", "duration"),
    "研究问题": ("state", "problem"),
    "研究目标": ("state", "goal"),
    "研究方法": ("state", "method"),
    "研究内容": ("section", "research_content"),
    "立项依据": ("section", "background"),
    "项目背景": ("section", "background"),
    "创新点": ("section", "innovations"),
    "技术路线": ("section", "research_route"),
    "进度安排": ("section", "schedule"),
    "预算": ("state", "budget"),
    "经费预算": ("state", "budget"),
    "前期基础": ("section", "foundation"),
    "参考文献": ("section", "references"),
    "项目简介": ("section", "abstract"),
    "摘要": ("section", "abstract"),
    "研究目的": ("section", "research_content"),
    "研究方案": ("section", "research_route"),
    "研究方法": ("state", "method"),
    "预期成果": ("state", "expected_output"),
    "成果形式": ("state", "expected_output"),
    "研究进度": ("section", "schedule"),
    "项目进度": ("section", "schedule"),
    "成员分工": ("state", "team"),
    "项目团队": ("state", "team"),
}

LETTER_SKILLS = frozenset({
    "national-scholarship", "motivation-scholarship", "university-scholarship",
    "enterprise-scholarship", "single-scholarship", "grant-application",
})


def export_input_fingerprint(store: Store, project: dict[str, Any]) -> str:
    project_id = project["id"]
    return export_snapshot_fingerprint(project, store.list_documents(project_id), store.messages(project_id, limit=200))


def export_snapshot_fingerprint(
    project: dict[str, Any], documents: list[dict[str, Any]], messages: list[dict[str, str]],
) -> str:
    """Bind a download to its source content, excluding export bookkeeping.

    Chat can change template facts and privacy preferences without changing a
    section. Document confirmation can do the same, so neither the section
    revision nor a hash of the body alone is sufficient.
    """
    state = {key: value for key, value in project.get("state", {}).items()
             if not key.startswith("exported_docx_")
             and key not in {"last_model_config", "_material_tracking", "_material_fact_meta"}}
    source = {key: project.get(key) for key in (
        "title", "level", "discipline", "school", "outline", "sections", "diagrams", "template_document_id",
    )}
    source["state"] = state
    source["documents"] = [
        {key: document.get(key) for key in (
            "id", "original_name", "kind", "storage_path", "extracted_text", "confirmed",
            "confirmation_origin", "extraction_status", "low_confidence_count",
        )}
        for document in sorted(documents, key=lambda item: item["id"])
    ]
    source["instructions"] = [message.get("content", "")
                              for message in messages
                              if message.get("role") == "user"]
    encoded = json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _income_amounts(store: Store, project: dict[str, Any]) -> set[Decimal]:
    """Find only amounts explicitly associated with family income."""
    from .chat_context import current_turn_student_facts
    values = [str((project.get("state", {}).get("confirmed_facts") or {}).get("family_income") or "")]
    for message in store.messages(project["id"], limit=200):
        if message.get("role") == "user":
            values.append(current_turn_student_facts(str(message.get("content") or ""),
                                                     include_family_income=True).get("家庭年收入", ""))
    amounts = set()
    for value in values:
        for match in re.finditer(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(万元|万|元)(?![\w])", value):
            try:
                amounts.add(Decimal(match.group(1)) * (10000 if match.group(2).startswith("万") else 1))
            except InvalidOperation:
                continue
        if re.fullmatch(r"\s*\d+(?:\.\d+)?\s*", value):
            amounts.add(Decimal(value.strip()))
    return amounts


def _contains_omitted_income(text: str, amounts: set[Decimal]) -> bool:
    if re.search(r"收入|年薪|月薪", text):
        return True
    for match in re.finditer(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(万元|万|元)?(?![\d.])", text):
        try:
            amount = Decimal(match.group(1)) * (10000 if (match.group(2) or "").startswith("万") else 1)
        except InvalidOperation:
            continue
        if amount in amounts:
            return True
    return False


def _grant_income_omitted(store: Store, project: dict[str, Any], documents: list[dict[str, Any]]) -> bool:
    if project.get("state", {}).get("skill_id") not in {"grant-application", "motivation-scholarship"}:
        return False
    from .chat_context import scholarship_student_facts
    facts, _ = scholarship_student_facts(store.messages(project["id"], limit=200), "", documents,
                                         include_family_income=True, project_id=project["id"])
    return bool(facts.get("不写家庭收入"))


def _check_docx_for_omitted_income(source: Path | bytes, amounts: set[Decimal], *, label: str) -> None:
    """Check visible Word XML, failing closed on opaque embedded media."""
    try:
        with zipfile.ZipFile(io.BytesIO(source) if isinstance(source, bytes) else source) as archive:
            entries = archive.infolist()
            if ("word/document.xml" not in archive.namelist()
                    or len(entries) > 5000 or sum(item.file_size for item in entries) > 150_000_000
                    or any(item.flag_bits & 1 for item in entries)
                    or any(item.filename.startswith(("word/media/", "word/embeddings/", "word/activeX/"))
                           and not item.is_dir() for item in entries)):
                raise ValueError(f"{label}含无法自动检查的内容，请先处理后再导出。")
            for item in entries:
                if not item.filename.startswith("word/") or not item.filename.endswith(".xml"):
                    continue
                if item.file_size > 10_000_000:
                    raise ValueError(f"{label}含无法自动检查的内容，请先处理后再导出。")
                root = ElementTree.fromstring(archive.read(item))
                text = "".join((node.text or "") for node in root.iter()
                               if node.tag.rsplit("}", 1)[-1] in {"t", "instrText", "delText"})
                if _contains_omitted_income(text, amounts):
                    raise ValueError(f"{label}仍含收入字段或金额，请先处理后再导出。")
    except ValueError:
        raise
    except (OSError, zipfile.BadZipFile, ElementTree.ParseError, KeyError) as exc:
        raise ValueError(f"无法检查{label}，请先处理后再导出。") from exc


def ensure_grant_income_artifact_safe(store: Store, project: dict[str, Any], source: Path | bytes) -> None:
    """Recheck an already-generated Word file against the current preference."""
    if not _grant_income_omitted(store, project, store.list_documents(project["id"])):
        return
    _check_docx_for_omitted_income(source, _income_amounts(store, project), label="已生成文件")


def ensure_grant_income_export_safe(store: Store, project: dict[str, Any], documents: list[dict[str, Any]]) -> None:
    """Do not export saved content or a template that contradicts an opt-out."""
    if not _grant_income_omitted(store, project, documents):
        return
    amounts = _income_amounts(store, project)
    if any(_contains_omitted_income(str(value or ""), amounts) for value in visible_section_text(project).values()):
        raise ValueError("已保存正文仍含收入信息，请先选择更新后的草稿或编辑正文，再导出。")
    template_id = project.get("template_document_id")
    if not template_id:
        return
    doc = next((item for item in documents if item.get("id") == template_id), None)
    if not doc:
        raise ValueError("无法检查学校模板，请先处理模板后再导出。")
    try:
        # Cloud list results are metadata only; fetch the owned file if needed.
        path = Path(str(doc.get("stored_path") or ""))
        if not path.is_file():
            doc = store.get_document(template_id)
            path = Path(str((doc or {}).get("stored_path") or ""))
        if path.suffix.lower() != ".docx" or not path.is_file():
            raise ValueError("无法检查学校模板，请先处理模板后再导出。")
        _check_docx_for_omitted_income(path, amounts, label="学校模板")
    except ValueError:
        raise
    except (OSError, zipfile.BadZipFile, ElementTree.ParseError, KeyError) as exc:
        raise ValueError("无法检查学校模板，请先处理模板后再导出。") from exc


def _can_fill_confirmed_field(project: dict[str, Any], field: tuple[str, ...]) -> bool:
    skill = project.get("state", {}).get("skill_id")
    if skill not in LETTER_SKILLS:
        return False
    # Income belongs only to the need-based applications. In particular, do
    # not add family circumstances to a national merit scholarship.
    return field[1] != "family_income" or skill in {"grant-application", "motivation-scholarship"}


def _student_template_project(store: Store, project: dict[str, Any], documents: list[dict[str, Any]]) -> dict[str, Any]:
    """Apply student profile and privacy choices only to an export copy.

    Never persist these values and never promote model-authored text to facts.
    If sources disagree, leave the affected field blank rather than guessing.
    """
    skill_id = project.get("state", {}).get("skill_id")
    if skill_id not in {"national-scholarship", "grant-application", "motivation-scholarship"}:
        return project
    from .chat_context import scholarship_student_facts
    history = store.messages(project["id"], limit=200)
    if skill_id in {"grant-application", "motivation-scholarship"}:
        profile, _ = scholarship_student_facts(history, "", documents, include_family_income=True, project_id=project["id"])
        if not profile.get("不写家庭收入"):
            return project
        project = deepcopy(project)
        state = project["state"]
        confirmed = dict(state.get("confirmed_facts") or {})
        confirmed.pop("family_income", None)
        state["confirmed_facts"] = confirmed
        return project
    project = deepcopy(project)
    state = project["state"]
    confirmed = dict(state.get("confirmed_facts") or {})
    profile, conflicted = scholarship_student_facts(history, "", documents, project_id=project["id"])
    fields = {
        "姓名": ("applicant_name", "name"),
        "学院": ("college",),
        "专业": ("major", "discipline"),
        "绩点": ("gpa",),
        "排名": ("rank", "ranking"),
    }
    template_conflict = bool(conflicted)
    all_keys = {key for aliases in fields.values() for key in aliases}
    denied = any(
        item.get("role") == "user" and re.search(
            r"(?:不要|别|禁止|不可|不能)(?:使用|填写|写入|引用|展示|透露|读取).{0,8}"
            r"(?:我的|本人|个人)?(?:资料|信息|姓名|成绩|附件|材料|文档)",
            str(item.get("content") or "")) for item in history
    )
    if conflicted or denied:
        for key in all_keys:
            confirmed.pop(key, None)
    else:
        # A different confirmed name means the profile may belong to another
        # person; do not combine any fields across identities.
        known_names = {str(confirmed[key]).strip() for key in fields["姓名"] if confirmed.get(key)}
        if profile.get("姓名") and known_names and known_names != {profile["姓名"]}:
            template_conflict = True
            for key in all_keys:
                confirmed.pop(key, None)
        else:
            for label, aliases in fields.items():
                derived = profile.get(label)
                known = {str(confirmed[key]).strip() for key in aliases if confirmed.get(key)}
                if len(known) > 1 or (derived and known and known != {derived}):
                    template_conflict = True
                    for key in aliases:
                        confirmed.pop(key, None)
                elif derived and not known:
                    confirmed[aliases[0]] = derived
    state["confirmed_facts"] = confirmed
    project["_template_fact_conflict"] = template_conflict and not denied
    return project


def _clean_label(value: str) -> str:
    return re.sub(r"[\s：:（）()【】\[\]一二三四五六七八九十、.]", "", value).strip()


def _match_section_id(label: str, project: dict[str, Any]) -> str | None:
    normalized = _clean_label(label)
    for item in project["outline"]:
        title = _clean_label(item.get("title", ""))
        if not title:
            continue
        if normalized == title or (len(normalized) >= 4 and normalized in title) or (len(title) >= 4 and title in normalized):
            return item.get("id")
    aliases = {
        "项目简介": "abstract",
        "项目摘要": "abstract",
        "摘要": "abstract",
        "立项依据": "background",
        "项目背景": "background",
        "研究内容": "research_content",
        "研究方案": "research_route",
        "研究方法": "research_route",
        "创新点": "innovations",
        "预期成果": "expected_output",
        "进度安排": "schedule",
        "项目进度": "schedule",
        "项目实施计划": "schedule",
        "预算": "budget",
        "经费预算": "budget",
        "前期基础": "foundation",
        "团队基础": "foundation",
        "参考文献": "references",
        "项目基本信息": "project_info",
    }
    return aliases.get(normalized)


def _pdf_template_headings(text: str) -> list[str]:
    headings: list[str] = []
    patterns = (
        re.compile(r"^(?:[一二三四五六七八九十]+[、.．]|（[一二三四五六七八九十]+）|\d+[.、])\s*[\u4e00-\u9fff].{1,48}$"),
        re.compile(r"^(?:项目名称|项目基本信息|项目摘要|项目简介|立项依据|项目背景|研究内容|研究方案|研究方法|创新点|预期成果|进度安排|项目实施计划|经费预算|前期基础|参考文献|团队成员|项目负责人|指导教师)\s*[:：]?$"),
    )
    for raw in text.splitlines():
        line = re.sub(r"^\[第 \d+ 页\]\s*", "", raw).strip()
        line = re.sub(r"\s+", " ", line)
        if 2 <= len(line) <= 55 and any(pattern.match(line) for pattern in patterns):
            headings.append(line)
    return list(dict.fromkeys(headings))


def _apply_pdf_outline(project: dict[str, Any], template_text: str) -> bool:
    source_headings = _pdf_template_headings(template_text)
    if len(source_headings) < 2:
        return False
    current = list(project["outline"])
    matched: list[str] = []
    for title in source_headings:
        section_id = _match_section_id(title, project)
        if section_id and any(item.get("id") == section_id for item in current):
            if section_id not in matched:
                matched.append(section_id)
    if len(matched) < 2:
        return False
    by_id = {item.get("id"): item for item in current}
    project["outline"] = [by_id[section_id] for section_id in matched]
    project["outline"].extend(item for item in current if item.get("id") not in matched)
    return True


def _field_value(project: dict[str, Any], field: tuple[str, ...]) -> str:
    if field[0] == "confirmed":
        facts = project.get("state", {}).get("confirmed_facts") or {}
        return next((str(facts[key]).strip() for key in field[1:]
                     if facts.get(key) and str(facts[key]).strip()), "待补充")
    if field[0] == "state":
        fallback = (
            project.get("title", "")
            if field[1] == "project_name" and project.get("title") not in {"我的大创项目", "新对话"}
            else ""
        )
        return str(project["state"].get(field[1], "") or fallback or "待补充")
    if field[0] == "section":
        return str(project["sections"].get(field[1], "") or "待补充")
    return str(project.get(field[0], "") or "待补充")


# Only whole Word labels are actionable. An instruction mentioning a section,
# or an existing answer containing its title, is not a destination.
_FORM_ALIASES = {
    "创新点与项目特色": "innovations", "项目的特色与创新点": "innovations",
    "项目特色与创新点": "innovations", "项目研究进度安排": "schedule",
    "项目实施进度安排": "schedule", "国内外研究现状": "background",
    "项目摘要": "abstract", "已有基础": "foundation", "项目实施计划": "schedule",
}
_RESERVED = re.compile(r"签[名字章署]|盖章|公章|(?:导师|教师|学院|学校|专家组|领导小组|评审|审核|审批).{0,12}意见|学校批准经费")
_SPECIAL_XML = ".//w:drawing|.//w:pict|.//w:object|.//w:sdt|.//w:fldChar|.//w:fldSimple|.//w:sectPr|.//w:br[@w:type]|.//w:hyperlink|.//w:tbl"


def _form_label(text):
    text = re.sub(r"^\s*(?:[（(][一二三四五六七八九十0-9]+[）)]|[一二三四五六七八九十]+[、．.]|\d+[、．.]?)\s*", "", text)
    text = re.sub(r"[（(]\s*\d+\s*字(?:以内|左右)?\s*[）)]\s*$", "", text.strip())
    return re.sub(r"\s+", "", text).strip("：:")


def _form_field(text, project):
    label = _form_label(text)
    if not label or _RESERVED.search(label):
        return None
    matches = [item["id"] for item in project["outline"] if label == _form_label(item.get("title", ""))]
    if len(matches) == 1:
        return ("section", matches[0])
    if len(matches) > 1:
        return None
    if label in LABEL_FIELDS and len(label) >= 4 and LABEL_FIELDS[label][0] == "section":
        titled = [item["id"] for item in project["outline"] if label in _form_label(item.get("title", ""))]
        if len(titled) == 1:
            return ("section", titled[0])
    if label in _FORM_ALIASES:
        return ("section", _FORM_ALIASES[label])
    if label == "研究目的":
        return ("state", "goal")
    if label == "研究方法" and project["sections"].get("research_route"):
        return ("section", "research_route")
    if label == "研究方案":
        return ("section", "research_route")
    if label in {"预算", "经费预算", "预期成果"}:
        sid = {"预算": "budget", "经费预算": "budget", "预期成果": "expected_output"}[label]
        if project["sections"].get(sid):
            return ("section", sid)
    return LABEL_FIELDS.get(label)


def _physical_rows(table):
    return [[_Cell(tc, table) for tc in row._tr.tc_lst] for row in table.rows]


def _reserved_table(table):
    previous = table._tbl.getprevious()
    while previous is not None and previous.tag == qn("w:p"):
        title = Paragraph(previous, table._parent).text.strip()
        if title:
            if _RESERVED.search(title) and len(title) < 40:
                return True
            break
        previous = previous.getprevious()
    first = table._tbl.tr_lst[:1]
    if first and len(first[0].tc_lst) == 1:
        title = _Cell(first[0].tc_lst[0], table).text.strip()
        return bool(len(title) < 40 and _RESERVED.search(title))
    return False


def _available(paragraph, label="", field=()):
    if paragraph._p.xpath(_SPECIAL_XML):
        return False
    text = paragraph.text.strip()
    if not text or re.fullmatch(r"[_—－\-：:（）() ]+", text):
        return True
    if re.fullmatch(r"[（(]?(?:待补充|请填写|填写)(?:本栏|此处|" + re.escape(label) + r")?[）)]?", text):
        return True
    tokens = {label, *field[1:]}
    if field[:2] == ("confirmed", "family_income"):
        tokens.add("年收入")
    return any(text in ("【" + key + "】", "{{" + key + "}}") for key in tokens if key)


def _write_slot(paragraphs, value, row=None):
    # Preserve the original paragraph, first run formatting and every label.
    # Additional blank form lines can take successive paragraphs of the draft.
    lines = value.splitlines() or [value]
    for index, paragraph in enumerate(paragraphs[:len(lines)]):
        runs = paragraph.runs
        for run in runs:
            run.clear()
        run = runs[0] if runs else paragraph.add_run()
        run.text = "\n".join(lines[index:]) if index == len(paragraphs) - 1 else lines[index]
    if row is not None:
        if row.height_rule == WD_ROW_HEIGHT_RULE.EXACTLY:
            row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
        for flag in row._tr.xpath("./w:trPr/w:cantSplit"):
            flag.getparent().remove(flag)


def _fill_budget_amounts(table, rows, project):
    # A total is writable only in a column explicitly denominated in yuan.
    # Other columns can contain subtotals, commentary or the approved amount.
    if not rows:
        return
    previous = table._tbl.getprevious()
    heading = Paragraph(previous, table._parent).text if previous is not None and previous.tag == qn("w:p") else ""
    table_yuan = bool(re.search(r"预算.*单位\s*[：:]\s*元", heading))
    columns = []
    for cell in rows[0]:
        label = _form_label(cell.text).replace("（", "(").replace("）", ")")
        if label in {"金额(元)", "预算金额(元)", "预算经费(元)"} or (table_yuan and label == "金额"):
            if cell._tc.grid_span == 1:
                columns.append(cell._tc.grid_offset)
    if len(columns) != 1:
        return
    for key, labels in (("budget", {"预算经费总额", "合计", "总计"}),
                        ("equipment_budget", {"设备费", "设备费预算", "仪器设备购置费"})):
        raw = str(project["state"].get(key, "")).strip()
        amount = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(万)?元", raw)
        targets = [cells for cells in rows[1:] if cells and _form_label(cells[0].text) in labels]
        if not amount or len(targets) != 1:
            continue
        for target in targets[0][1:]:
            if (target._tc.grid_offset == columns[0] and target._tc.grid_span == 1 and not target._tc.vMerge
                    and not target._tc.xpath(_SPECIAL_XML) and all(_available(p) for p in target.paragraphs)):
                yuan = Decimal(amount[1]) * (10000 if amount[2] else 1)
                _write_slot(target.paragraphs, format(yuan, "f"))


def _replace_tokens(document: Document, project: dict[str, Any], filled_sections=None, anchors=None) -> int:
    replacements = {
        "project_name": str(project["state"].get("project_name", "待补充")),
        "project_level": str(project.get("level", "待补充")),
        "leader_name": str(project["state"].get("leader_name", "待补充")),
        "advisor_name": str(project["state"].get("advisor_name", "待补充")),
        "discipline": str(project.get("discipline", "待补充")),
    }
    texts = [p.text for p in document.paragraphs]
    texts.extend(cell.text for table in document.tables for row in table.rows for cell in row.cells)
    all_text = "\n".join(texts)
    for label, field in LABEL_FIELDS.items():
        if (field[0] == "confirmed" and _can_fill_confirmed_field(project, field)
                and all_text.count(f"【{label}】") + all_text.count(f"{{{{{label}}}}}") == 1):
            value = _field_value(project, field)
            if value != "待补充":
                replacements[label] = value
    count = 0

    def replace_in_paragraph(paragraph, parent) -> None:
        nonlocal count
        # Join/split runs so styled Word templates still retain the paragraph style.
        original = paragraph.text
        if _RESERVED.search(original):
            return
        changed = original
        for key, value in replacements.items():
            for token in (f"{{{{{key}}}}}", f"【{key}】"):
                if token in changed:
                    changed = changed.replace(token, value)
        for key, value in project["sections"].items():
            token = f"{{{{section:{key}}}}}"
            if token in changed:
                if anchors is not None and original.strip() == token:
                    anchors[key] = (parent, paragraph)
                changed = changed.replace(token, str(value or "待补充"))
                if filled_sections is not None and str(value or "").strip():
                    filled_sections.add(key)
        if changed != original:
            paragraph.clear()
            paragraph.add_run(changed)
            count += 1

    for paragraph in document.paragraphs:
        replace_in_paragraph(paragraph, document)
    for table in document.tables:
        if _reserved_table(table):
            continue
        for cells in _physical_rows(table):
            if any(_RESERVED.search(cell.text) for cell in cells):
                continue
            for cell in cells:
                for paragraph in cell.paragraphs:
                    replace_in_paragraph(paragraph, cell)
    return count


def _template_unfilled_fields(document: Document) -> list[str]:
    """Report visible placeholders and blank recognized labels, never claim completeness."""
    found: list[str] = []
    def remember(text: str) -> None:
        text = re.sub(r"\s+", " ", text).strip()
        if text and text not in found:
            found.append(text[:80])

    def scan(text: str) -> None:
        for match in re.finditer(r"\{\{[^{}\n]{1,80}\}\}|【[^【】\n]{1,40}】|_{4,}|待补充|请填写", text):
            remember(match.group())

    for paragraph in document.paragraphs:
        scan(paragraph.text)
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                scan(cell.text)
            # Forms often have several label/value pairs in one row, and an
            # unknown field such as 学号 is still a blank worth reporting.
            for index in range(0, len(row.cells) - 1, 2):
                label, value = row.cells[index], row.cells[index + 1]
                label_text = label.text.strip()
                if (label._tc is not value._tc and 1 <= len(label_text) <= 40
                        and re.search(r"[\u4e00-\u9fffA-Za-z]", label_text)
                        and not value.text.strip()):
                    remember(label_text + "（空白）")
    return found[:50]


def _fill_labeled_tables(document: Document, project: dict[str, Any], destinations=None) -> set[str]:
    filled_sections: set[str] = set()
    tables = [(table, _physical_rows(table)) for table in document.tables if not _reserved_table(table)]
    originals = {cell._tc: cell.text for _, rows in tables for cells in rows for cell in cells}
    labels = Counter(_form_label(text) for text in originals.values())
    for table, rows in tables:
        _fill_budget_amounts(table, rows, project)
        for index, cells in enumerate(rows):
            if any(_RESERVED.search(c.text) for c in cells):
                continue
            row = table.rows[index]
            # Physical cells exclude the duplicated grid positions of a horizontal merge.
            # A vMerge continuation is not a new writable destination.
            for col, cell in enumerate(cells):
                raw_label = originals[cell._tc]
                field = _form_field(raw_label, project)
                if not field or cell._tc.vMerge == "continue":
                    continue
                label = _form_label(raw_label)
                if field[0] == "confirmed" and (col != 0 or labels[label] != 1 or not _can_fill_confirmed_field(project, field)):
                    continue
                if col + 1 < len(cells):
                    target = cells[col + 1]
                    target_row = row
                elif len(cells) == 1 and index + 1 < len(rows) and len(rows[index + 1]) == 1 and field[0] == "section":
                    target = rows[index + 1][0]
                    target_row = table.rows[index + 1]
                else:
                    continue
                if target._tc.vMerge or target._tc.xpath(_SPECIAL_XML):
                    continue
                if not all(_available(p, label, field) for p in target.paragraphs):
                    continue
                value = _field_value(project, field)
                if value == "待补充":
                    continue
                _write_slot(target.paragraphs, value, target_row)
                if field[0] == "section":
                    filled_sections.add(field[1])
                    if destinations is not None:
                        destinations.setdefault(field[1], target)

            # Some forms put several numbered titles and blank writing lines
            # inside one large cell. Resolve the slots before inserting any text.
            if len(cells) != 1 or cells[0]._tc.vMerge or not originals[cells[0]._tc].strip():
                continue
            paragraphs = cells[0].paragraphs
            slots = []
            for i, paragraph in enumerate(paragraphs[:-1]):
                field = _form_field(paragraph.text, project)
                if not field or field[0] not in {"section", "state"}:
                    continue
                end = i + 1
                while end < len(paragraphs) and _available(paragraphs[end]):
                    end += 1
                if end == i + 1:
                    continue
                if end < len(paragraphs):
                    following = paragraphs[end]
                    # A spacer before prefilled prose is not an empty answer.
                    next_label = (_form_field(following.text, project) or following._p.xpath("./w:pPr/w:numPr")
                                  or re.match(r"^\s*\d+[.、．].{1,40}[：:]\s*$", following.text))
                    if not next_label:
                        continue
                slots.append((field, paragraphs[i + 1:end]))
            for field, paragraphs in slots:
                value = _field_value(project, field)
                if value != "待补充":
                    _write_slot(paragraphs, value, row)
                    if field[0] == "section":
                        filled_sections.add(field[1])
    leader_photo_id = project.get("state", {}).get("leader_photo")
    leader_photo_doc = next(
        (d for d in project.get("_documents", []) if d.get("id") == leader_photo_id),
        None,
    )
    leader_photo_path = (
        leader_photo_doc["stored_path"]
        if leader_photo_doc and Path(leader_photo_doc.get("stored_path", "")).is_file()
        else None
    )
    if leader_photo_path:
        photo_keywords = ("贴照片", "免冠照片", "一寸照片", "二寸照片", "证件照", "近期照片", "本人照片", "负责人照片")
        for table, rows in tables:
            for cells in rows:
                if any(_RESERVED.search(cell.text) for cell in cells):
                    continue
                for cell in cells:
                    cleaned = _clean_label(cell.text)
                    if cleaned in {"照片", "贴照片处", "免冠照片", "一寸照片", "二寸照片", "本人照片", "证件照", "负责人照片"} or any(k in cleaned for k in photo_keywords):
                        cell.text = ""
                        p = cell.paragraphs[0] if cell.paragraphs else cell.add_paragraph()
                        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                        try:
                            run = p.add_run()
                            run.add_picture(leader_photo_path, width=Cm(2.6))
                        except Exception:
                            cell.text = "已填入负责人照片"
    return filled_sections


def _fill_labeled_paragraphs(document: Document, project: dict[str, Any]) -> set[str]:
    """Fill an empty paragraph immediately following a recognizable template label."""
    filled_sections: set[str] = set()
    paragraphs = list(document.paragraphs)
    originals = [paragraph.text.strip() for paragraph in paragraphs]
    labels = [_clean_label(text) for text in originals]
    for paragraph, raw_label in zip(paragraphs, originals):
        if not raw_label or len(raw_label) > 140:
            continue
        normalized = _clean_label(raw_label)
        field = _form_field(raw_label, project)
        if not field:
            continue
        if field[0] == "confirmed":
            if not _can_fill_confirmed_field(project, field) or labels.count(normalized) != 1:
                continue
        value = _field_value(project, field)
        if value == "待补充":
            continue
        # Cover pages often reserve an underlined run on the label line.
        # Reusing it keeps the cover in its original section and page layout.
        runs = paragraph.runs
        if (field[0] != "section" and runs and runs[-1].underline and not runs[-1].text.strip()
                and not paragraph._p.xpath(_SPECIAL_XML)):
            runs[-1].text = value
            continue
        sibling = paragraph._p.getnext()
        if sibling is not None and sibling.tag == qn("w:tbl"):
            continue  # The actual destinations belong to the form below this heading.
        next_paragraph = Paragraph(sibling, paragraph._parent) if sibling is not None and sibling.tag == qn("w:p") else None
        if next_paragraph is not None and _available(next_paragraph, _form_label(raw_label), field):
            target = next_paragraph
        elif field[0] == "confirmed":
            continue
        else:
            xml_paragraph = OxmlElement("w:p")
            paragraph._p.addnext(xml_paragraph)
            target = Paragraph(xml_paragraph, paragraph._parent)
        _write_slot([target], value)
        if field[0] == "section":
            filled_sections.add(field[1])
    return filled_sections


def _add_heading(document, text, level):
    if f"Heading {level}" in document.styles:
        return document.add_heading(text, level)
    paragraph = document.add_paragraph()
    paragraph.paragraph_format.keep_with_next = True
    outline = OxmlElement("w:outlineLvl")
    outline.set(qn("w:val"), str(level - 1))
    paragraph._p.get_or_add_pPr().append(outline)
    run = paragraph.add_run(text)
    run.bold = True
    run.font.size = Pt(16 if level == 1 else 14)
    return paragraph


def _style_generated_table(document, table):
    if "Table Grid" in document.styles:
        table.style = "Table Grid"
        return
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        line = OxmlElement("w:" + edge)
        line.set(qn("w:val"), "single")
        line.set(qn("w:sz"), "4")
        borders.append(line)
    table._tbl.tblPr.append(borders)


def _append_draft(
    document: Document,
    project: dict[str, Any],
    include_all: bool,
    already_filled: set[str] | None = None,
) -> None:
    already_filled = already_filled or set()
    skill_id = str(project.get("state", {}).get("skill_id", "innovation-research"))
    skill_name = str(project.get("state", {}).get("skill_name", "申报材料"))
    research_project = skill_id in {
        "innovation-research", "entrepreneurship-training", "entrepreneurship-practice",
        "university-research", "college-research", "challenge-cup", "internet-plus",
        "internet-plus-red-tour",
    }
    personal_letter = skill_id in LETTER_SKILLS
    if not project.get("_used_template") and personal_letter:
        titles = [str(item.get("title", "")) for item in project.get("outline", [])]
        if not (len(titles) == 1 and skill_name in titles[0]):
            heading = _add_heading(document, f"{skill_name}申请书", level=1)
            heading.alignment = WD_ALIGN_PARAGRAPH.CENTER
    elif not project.get("_used_template"):
        title = _add_heading(document, f"{skill_name}（草稿）", level=1)
        title.alignment = WD_ALIGN_PARAGRAPH.CENTER
        notice = document.add_paragraph(
            "草稿：提交前请核对学校最新通知、全部事实与文献来源。文中“待补充”内容不得直接提交。"
        )
        notice.alignment = WD_ALIGN_PARAGRAPH.CENTER
    elif not already_filled and any(project["sections"].values()):
        document.add_page_break()
        notice = document.add_paragraph(
            "草稿续页：已保留原学校模板并附加 Agent 草稿内容。请核对模板中需要手工填写的栏目。"
        )
        notice.alignment = WD_ALIGN_PARAGRAPH.CENTER
    for section in project["outline"]:
        section_id = section.get("id", "")
        if section_id in already_filled or (not include_all and not project["sections"].get(section_id, "").strip()):
            continue
        section_title = section.get("title", section_id or "未命名章节")
        content = str(project["sections"].get(section_id, "") or "待补充：请提供与本章节相关的真实信息。")
        _add_heading(document, section_title, level=2 if project.get("_used_template") else 1)
        lines = content.splitlines()
        index = 0
        while index < len(lines):
            line = lines[index].strip()
            if line.startswith("|") and "|" in line[1:]:
                table_lines = []
                while index < len(lines) and lines[index].strip().startswith("|"):
                    table_lines.append(lines[index].strip())
                    index += 1
                rows = []
                header_rows = 0
                for table_index, table_line in enumerate(table_lines):
                    cells = pipe_cells(table_line)
                    if table_index == 1 and is_header_separator(cells, rows[0]):
                        header_rows = 1
                        continue
                    rows.append(cells)
                if rows:
                    col_count = max(len(row) for row in rows)
                    table = document.add_table(rows=0, cols=col_count)
                    _style_generated_table(document, table)
                    for row in rows:
                        cells = table.add_row().cells
                        for cell_index in range(col_count):
                            cells[cell_index].text = row[cell_index] if cell_index < len(row) else ""
                    harden_table(table, keep_together=False, header_rows=header_rows)
                continue
            if line:
                _add_markdown_paragraph(document, line)
            index += 1

    diagrams = project["diagrams"]
    if diagrams:
        _add_heading(document, "技术路线与项目图示" if research_project else "材料图示", level=1)
        for diagram in diagrams:
            _add_heading(document, diagram.get("title", "项目流程图"), level=2)
            preview = Path(diagram.get("preview", ""))
            if preview.is_file():
                try:
                    document.add_picture(str(preview), width=Cm(15))
                except Exception:
                    pass
            nodes = diagram.get("nodes", [])
            if nodes:
                document.add_paragraph(" → ".join(str(node) for node in nodes))
    elif include_all and research_project:
        _add_heading(document, "研究方案图表", level=1)
        table = document.add_table(rows=2, cols=2)
        _style_generated_table(document, table)
        table.cell(0, 0).text = "技术路线图"
        table.cell(0, 1).text = "待补充：确认研究步骤后生成可编辑图表。"
        table.cell(1, 0).text = "项目进度图"
        table.cell(1, 1).text = "待补充：确认项目周期和阶段安排后生成。"
        harden_table(table, header_rows=0)

    leader_photo_id = project.get("state", {}).get("leader_photo")
    image_docs = [
        d for d in project["_documents"]
        if d["kind"] == "photo" and d.get("id") != leader_photo_id and Path(d["stored_path"]).is_file()
    ]
    if image_docs:
        _add_heading(document, "项目实践照片", level=1)
        for item in image_docs:
            document.add_paragraph(f"图片：{item['original_name']}")
            try:
                document.add_picture(item["stored_path"], width=Cm(13.5))
            except Exception:
                document.add_paragraph(f"待补充：无法嵌入图片 {item['original_name']}，请检查文件。")
    elif include_all and research_project:
        _add_heading(document, "项目实践照片", level=1)
        placeholder = document.add_table(rows=1, cols=1)
        placeholder.cell(0, 0).text = (
            "待补充实验/调研照片\n请上传真实项目照片，并说明时间、地点、参与人员和照片内容。"
        )
        harden_table(placeholder, header_rows=0)

    references = project["state"].get("references", [])
    if references:
        _add_heading(document, "参考文献（待核对）", level=1)
        for index, ref in enumerate(references, 1):
            if isinstance(ref, dict):
                authors = ", ".join(ref.get("authors", [])) or "作者待核"
                title = ref.get("title", "题名待核")
                year = ref.get("year") or "年份待核"
                venue = ref.get("venue", "")
                doi = ref.get("doi", "")
                link = ref.get("url") or (f"https://doi.org/{doi}" if doi else "")
                citation = f"[{index}] {authors}. {title}. {venue}, {year}."
                if link:
                    citation += f" {link}"
                document.add_paragraph(citation)
            else:
                document.add_paragraph(f"[{index}] {ref}")
    official_sources = project["state"].get("official_sources", [])
    if official_sources:
        _add_heading(document, "政策与学校通知来源", level=1)
        for index, source in enumerate(official_sources, 1):
            if isinstance(source, dict):
                published = source.get("published_at") or source.get("year") or "发布日期待核"
                document.add_paragraph(
                    f"[{index}] {source.get('title', '官方通知')} — "
                    f"{published} — {source.get('url', '')} （请核对通知年份和适用范围）"
                )
    elif include_all and research_project:
        _add_heading(document, "参考文献", level=1)
        document.add_paragraph("待补充：请确认并补充真实、相关且已阅读的参考文献。")


def _add_markdown_paragraph(document: Document, text: str) -> None:
    if text.startswith("### "):
        _add_heading(document, text[4:].strip(), level=3)
        return
    if text.startswith("## "):
        _add_heading(document, text[3:].strip(), level=2)
        return
    if text.startswith("# "):
        _add_heading(document, text[2:].strip(), level=2)
        return
    style = None
    body = text
    if text.startswith(("- ", "* ")):
        style, body = "List Bullet", text[2:].strip()
    else:
        numbered = re.match(r"^\d+[.)、]\s*(.+)$", text)
        if numbered:
            style, body = "List Number", numbered.group(1)
    if style and style not in document.styles:
        style, body = None, text
    paragraph = document.add_paragraph(style=style)
    for part in re.split(r"(\*\*.+?\*\*)", body):
        if not part:
            continue
        if part.startswith("**") and part.endswith("**") and len(part) >= 4:
            paragraph.add_run(part[2:-2]).bold = True
        else:
            paragraph.add_run(part)


def _apply_styles(document: Document) -> None:
    section = document.sections[0]
    section.page_width = Cm(21)
    section.page_height = Cm(29.7)
    section.top_margin = Cm(2.54)
    section.bottom_margin = Cm(2.54)
    section.left_margin = Cm(2.5)
    section.right_margin = Cm(2.5)
    for style_name in ("Normal", "Body Text"):
        if style_name in document.styles:
            style = document.styles[style_name]
            style.font.name = "宋体"
            style.font.size = Pt(12)
            style._element.rPr.rFonts.set("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}eastAsia", "宋体")


def _add_generic_cover(document: Document, project: dict[str, Any]) -> None:
    skill_id = str(project.get("state", {}).get("skill_id", "innovation-research"))
    skill_name = str(project.get("state", {}).get("skill_name", "申报材料"))
    heading = document.add_paragraph()
    heading.alignment = WD_ALIGN_PARAGRAPH.CENTER
    heading.paragraph_format.space_before = Pt(68)
    heading.paragraph_format.space_after = Pt(32)
    if skill_id == "innovation-research":
        cover_title = "大学生创新创业训练计划\n项目申报书"
    else:
        cover_title = f"{skill_name}\n申报材料"
    run = heading.add_run(cover_title)
    run.bold = True
    run.font.name = "黑体"
    run.font.size = Pt(24)
    run._element.rPr.rFonts.set("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}eastAsia", "黑体")

    title = document.add_paragraph()
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title.paragraph_format.space_before = Pt(10)
    title.paragraph_format.space_after = Pt(44)
    project_title = project.get("state", {}).get("project_name") or project.get("title")
    if not project_title or project_title in {"我的大创项目", "新对话"} or (
        str(project_title).startswith("我的") and str(project_title).endswith("项目")
    ):
        project_title = "项目名称：待补充"
    title_run = title.add_run(project_title)
    title_run.bold = True
    title_run.font.size = Pt(18)
    title_run.font.name = "黑体"
    title_run._element.rPr.rFonts.set("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}eastAsia", "黑体")

    state = project["state"]
    if skill_id == "innovation-research":
        rows = [
            ("申报级别", project.get("level") or "待补充"),
            ("专业 / 学科", project.get("discipline") or "待补充"),
            ("学校", project.get("school") or "待补充"),
            ("项目负责人", state.get("leader_name") or "待补充"),
            ("指导教师", state.get("advisor_name") or "待补充"),
            ("团队成员", state.get("team") or "待补充"),
            ("项目周期", state.get("duration") or "待补充"),
            ("项目经费", state.get("budget") or "待补充"),
        ]
    else:
        rows = [
            ("申请人 / 负责人", state.get("applicant_name") or state.get("leader_name") or "待补充"),
            ("学校 / 单位", project.get("school") or "待补充"),
            ("学院 / 专业", project.get("discipline") or "待补充"),
            ("申请类别", skill_name),
            ("申报级别 / 年级", project.get("level") or state.get("grade") or "待补充"),
        ]
    leader_photo_id = state.get("leader_photo")
    leader_photo_doc = next(
        (d for d in project.get("_documents", []) if d.get("id") == leader_photo_id),
        None,
    )
    has_photo = bool(
        leader_photo_doc
        and leader_photo_doc.get("stored_path")
        and Path(leader_photo_doc["stored_path"]).is_file()
    )
    if has_photo:
        rows.append(("负责人照片", "PHOTO_ATTACHMENT"))

    table = document.add_table(rows=len(rows), cols=2)
    _style_generated_table(document, table)
    table.alignment = 1
    for index, (label, value) in enumerate(rows):
        table.cell(index, 0).text = label
        if value == "PHOTO_ATTACHMENT" and has_photo:
            p = table.cell(index, 1).paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            try:
                run = p.add_run()
                run.add_picture(leader_photo_doc["stored_path"], width=Cm(2.8))
            except Exception:
                table.cell(index, 1).text = "已上传负责人照片"
        else:
            table.cell(index, 1).text = str(value)
    harden_table(table, header_rows=0)
    note = document.add_paragraph("草稿 · 学校模板缺省，提交前请按校方通知核对")
    note.alignment = WD_ALIGN_PARAGRAPH.CENTER
    note.paragraph_format.space_before = Pt(26)
    document.add_page_break()


def _open_word_template(document: dict[str, Any] | None):
    """Open an uploaded Word template, or leave it unused if unavailable.

    A bad template must not discard the student's saved sections. Callers
    clearly mark the generic fallback as requiring template review.
    """
    if not document or not document.get("stored_path"):
        return None
    path = Path(document["stored_path"])
    if path.suffix.lower() != ".docx" or not path.is_file():
        return None
    try:
        return Document(str(path))
    except (OSError, ValueError, KeyError, SyntaxError, zipfile.BadZipFile, PackageNotFoundError):
        return None


def export_project(store: Store, project_id: str, output_path: str | Path) -> dict[str, Any]:
    project = (
        store.project_for_export(project_id)
        if hasattr(store, "project_for_export")
        else store.get_project(project_id)
    )
    if not project:
        return {"success": False, "error": "找不到这个项目。"}
    # Report the snapshot actually used by the renderer. The HTTP caller may
    # have read a different version before attachment materialization began.
    source_fingerprint = export_input_fingerprint(store, project.pop("_export_source_project", project))
    project = {**project, "sections": visible_section_text(project)}
    if not project["outline"]:
        skill_id = str(project.get("state", {}).get("skill_id", "innovation-research"))
        if skill_id == "innovation-research":
            project["outline"] = [
            {"id": "project_info", "title": "项目基本信息"},
            {"id": "abstract", "title": "项目摘要"},
            {"id": "background", "title": "项目背景与研究问题"},
            {"id": "research_content", "title": "研究内容与方法"},
            {"id": "research_route", "title": "技术路线或项目方案"},
            {"id": "schedule", "title": "进度安排与预算"},
            {"id": "foundation", "title": "团队基础与实施条件"},
            {"id": "references", "title": "参考文献与资料来源"},
            ]
        else:
            project["outline"] = [
                {"id": "application_info", "title": "申请基本信息"},
                {"id": "application_content", "title": "申请内容"},
                {"id": "personal_statement", "title": "个人情况与申请理由"},
                {"id": "plan_and_commitment", "title": "计划与承诺"},
            ]
    documents = store.list_documents(project_id)
    ensure_grant_income_export_safe(store, project, documents)
    project = _student_template_project(store, project, documents)
    project["_documents"] = documents
    template_id = project.get("template_document_id")
    # project_for_export already materialized the selected template. Reopening
    # metadata here must not turn a known 404 fallback into another download.
    template_doc = next((doc for doc in documents if doc.get("id") == template_id), None) if template_id else None
    template_path = Path(template_doc["stored_path"]) if template_doc and template_doc.get("stored_path") else None
    template_document = _open_word_template(template_doc)
    used_template = template_document is not None
    template_unavailable = bool(template_id and (not template_doc or not template_path or not template_path.is_file()
        or (template_path.suffix.lower() == ".docx" and not used_template)))
    warnings: list[str] = []
    for missing in project.get("_missing_export_documents", []):
        if missing.get("kind") != "template":
            warnings.append(f"{missing.get('name') or '图片'} 暂不可用，未能嵌入；请重新上传或手动补充。")
    if template_unavailable:
        warnings.append("学校模板暂不可用或无法打开；已使用通用格式保留正文，请重新上传模板并核对格式。")
    elif not template_doc and project["state"].get("template_preference") == "has_template":
        warnings.append("你选择了有学校模板，但尚未上传；当前先按通用格式生成草稿，请上传模板后重新导出。")
    elif not template_doc:
        warnings.append("未上传学校模板，使用通用目录和排版。请提交前按学校要求核对。")
    pdf_template = bool(template_path and template_path.suffix.lower() == ".pdf" and template_path.is_file())
    pdf_outline_applied = False
    if pdf_template and template_doc:
        pdf_outline_applied = _apply_pdf_outline(project, template_doc.get("extracted_text", ""))
        warnings.append(
            "上传的是 PDF 模板，无法原位编辑；"
            + ("已按可识别栏目顺序重建可编辑 Word 草稿。" if pdf_outline_applied else "未能识别足够栏目，使用通用目录重建可编辑 Word 草稿。")
            + "请核对排版和栏目。"
        )
    document = template_document if used_template else Document()
    project["_used_template"] = used_template
    if not used_template:
        _apply_styles(document)
    skill_id = str(project.get("state", {}).get("skill_id", "innovation-research"))
    if not used_template and skill_id not in LETTER_SKILLS:
        _add_generic_cover(document, project)
    # A section token replaced in the template is already placed; don't append
    # a duplicate section at the end of the exported document.
    token_sections: set[str] = set()
    token_count = _replace_tokens(document, project, token_sections) if used_template else 0
    table_sections = _fill_labeled_tables(document, project) if used_template else set()
    paragraph_sections = _fill_labeled_paragraphs(document, project) if used_template else set()
    filled_sections = table_sections | paragraph_sections | token_sections
    table_count = len(table_sections)
    unfilled_fields = _template_unfilled_fields(document) if used_template else []
    if unfilled_fields:
        warnings.append("学校模板仍有未填写内容，请在 Word 中补齐后再提交。")
    if used_template and project.get("_template_fact_conflict"):
        warnings.append("提供的信息有不同说法，请确认后再填写学校模板。")
    if used_template and not filled_sections:
        warnings.append(
            "未发现可自动填写的占位符或标准字段表格；保留了原模板，并在后面附加草稿章节，请人工核对是否需要填入原表格。"
        )
    unmapped = [item.get("title") or item.get("id", "") for item in project["outline"]
                if used_template and item.get("id") not in filled_sections
                and str(project["sections"].get(item.get("id")) or "").strip()]
    if unmapped and filled_sections:
        warnings.append("以下已保存章节附在模板后，请核对原表栏位：" + "、".join(unmapped))
    _append_draft(document, project, include_all=not used_template, already_filled=filled_sections)
    out = Path(output_path).expanduser().resolve()
    local_project_output = isinstance(store, Store) and out.parent == store.files_dir / project_id
    try:
        if local_project_output:
            prepare_project_folder(store, project_id)
        else:
            out.parent.mkdir(parents=True, exist_ok=True)
        document.save(str(out))
    except (ProjectRemovedError, FileNotFoundError):
        if not local_project_output or store.get_project(project_id) is not None:
            raise
        return {"success": False, "error": "找不到这个项目。"}
    # On POSIX an open file can finish writing after deletion unlinked it.
    if local_project_output and store.get_project(project_id) is None:
        out.unlink(missing_ok=True)
        return {"success": False, "error": "找不到这个项目。"}
    return {
        "success": True,
        "source_fingerprint": source_fingerprint,
        "path": str(out),
        "used_original_template": used_template,
        "template_sections_filled": table_count,
        "template_paragraphs_filled": len(paragraph_sections),
        "template_placeholders_replaced": token_count,
        "template_status": ("needs_review" if template_unavailable or unfilled_fields or unmapped or (used_template and (not filled_sections or project.get("_template_fact_conflict")))
                            else "mapped" if used_template else "generic"),
        "template_unfilled_fields": unfilled_fields,
        "pdf_template_outline_applied": pdf_outline_applied,
        "warnings": warnings,
        "draft": True,
    }
