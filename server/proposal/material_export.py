"""DOCX renderer for the material pipeline (no demonstration data)."""
from __future__ import annotations

import re
import shutil
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

from utils.docx_common import harden_table
from utils.layout_audit import subsection_label
from utils.pdfium_render import open_pdf, save_page_png

from .markdown_tables import is_header_separator, pipe_cells
from .material_figures import has_current_text_confirmation
from .materials import material_view
from .notice_citations import official_citation_lines
from .sections import visible_section_text

STYLE = {
    "paper": "A4", "top_cm": 2.5, "bottom_cm": 2.5, "left_cm": 3.0, "right_cm": 2.6,
    "body_pt": 12, "line_spacing": 1.5, "first_line_pt": 24,
    "font": "Noto Serif CJK SC", "heading_font": "Noto Sans CJK SC",
    "figure_width_cm": 15.0,
    "cover_org_pt": 22, "cover_kind_pt": 26, "cover_title_pt": 16,
    "heading1_pt": 15, "heading2_pt": 12.5, "caption_pt": 10.5,
}


def blocks(content: str) -> list[dict[str, Any]]:
    """A lossless-enough typed view; raw section text remains authoritative."""
    lines, result, i = content.splitlines(), [], 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("|"):
            rows = []
            header_rows = 0
            table_start = i
            while i < len(lines) and lines[i].strip().startswith("|"):
                cells = pipe_cells(lines[i])
                if i == table_start + 1 and is_header_separator(cells, rows[0]):
                    header_rows = 1
                else:
                    rows.append(cells)
                i += 1
            if rows:
                result.append({"type": "table", "rows": rows, "header_rows": header_rows})
            continue
        if line:
            match = re.fullmatch(r"\[\[figure:([a-zA-Z0-9_-]+)\]\]", line)
            if match:
                result.append({"type": "figure", "id": match[1]})
            elif line.startswith("#"):
                marker = re.match(r"(#{1,6})\s*", line)
                result.append({"type": "heading", "level": len(marker[1]),
                               "text": line[marker.end():]})
            else:
                result.append({"type": "paragraph", "text": line})
        i += 1
    return result


_CN_ORDINAL = r"[一二三四五六七八九十百]+"
_ORDINAL = re.compile(
    rf"(?:{_CN_ORDINAL}[、．.]|（{_CN_ORDINAL}）|\({_CN_ORDINAL}\)|[1-9]\d{{0,2}}、)\s*"
    r"|[1-9]\d{0,2}\.\s+"
)


def _number_section_headings(section_blocks: list[dict[str, Any]], chapter: int) -> None:
    parents: list[tuple[int, tuple[int, ...]]] = []
    counts: dict[tuple[int, ...], int] = {}
    for heading in section_blocks:
        if heading["type"] != "heading":
            continue
        level = heading["level"]
        text = re.sub(r"\*\*(.*?)\*\*", r"\1", heading["text"])
        while parents and parents[-1][0] >= level:
            parents.pop()
        label = _ORDINAL.match(text) or subsection_label(text)
        if not label or not text[label.end():].strip():
            continue

        parent_path = parents[-1][1] if parents else (chapter,)
        seq = counts.get(parent_path, 0) + 1
        counts[parent_path] = seq
        path = (*parent_path, seq)
        heading["text"] = ".".join(map(str, path)) + " " + text[label.end():].lstrip()
        heading["outline_level"] = len(path) - 1
        parents.append((level, path))


def _font(run, size=12, bold=False, family=None):
    family = family or (STYLE["heading_font"] if bold else STYLE["font"])
    run.font.name = family
    run._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), family)
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = RGBColor(0, 0, 0)


def _text(container, text, *, heading=False, size=None):
    p = container.add_paragraph()
    p.paragraph_format.line_spacing = 1.5
    p.paragraph_format.space_after = Pt(6)
    if heading:
        p.paragraph_format.keep_with_next = True
    else:
        p.paragraph_format.first_line_indent = Pt(24)
    for index, segment in enumerate(re.split(r"\*\*(.*?)\*\*", text)):
        body_family = container.part.document.styles["Normal"].font.name or STYLE["font"]
        _font(p.add_run(segment), size=size or (15 if heading else 12), bold=heading or index % 2 == 1,
              family=STYLE["heading_font"] if heading else body_family)
    return p


def chapter_number(value: int) -> str:
    digits = "零一二三四五六七八九"
    if value < 10:
        return digits[value]
    return (digits[value // 10] if value >= 20 else "") + "十" + (digits[value % 10] if value % 10 else "")


class ParagraphRegion:
    """Insert blocks at a template anchor, rather than appending a duplicate chapter."""
    def __init__(self, parent, paragraph):
        self.parent = parent
        self.cursor = paragraph._p
        self.part = parent.part

    def add_paragraph(self):
        paragraph = self.parent.add_paragraph()
        self.cursor.addnext(paragraph._p)
        self.cursor = paragraph._p
        return paragraph

    def add_table(self, rows, cols):
        table = self.parent.add_table(rows=rows, cols=cols)
        self.cursor.addnext(table._tbl)
        self.cursor = table._tbl
        return table


class BodyRegion:
    """Append generated content immediately before template signature/review blocks."""
    def __init__(self, document, anchor):
        self.parent = document
        self.anchor = anchor
        self.part = document.part

    def _insert(self, element):
        element.getparent().remove(element)
        self.anchor.addprevious(element)

    def add_paragraph(self):
        p = self.parent.add_paragraph()
        self._insert(p._p)
        return p

    def add_table(self, rows, cols):
        table = self.parent.add_table(rows=rows, cols=cols)
        self._insert(table._tbl)
        return table


def export_material(store, project_id: str, folder: Path) -> dict[str, Any]:
    from .exporter import (_fill_labeled_tables, _fill_labeled_paragraphs, _replace_tokens,
                           _student_template_project, _template_unfilled_fields,
                           ensure_grant_income_export_safe, _open_word_template, _style_generated_table)
    folder.mkdir(parents=True, exist_ok=True)
    project = store.project_for_export(project_id) if hasattr(store, "project_for_export") else store.get_project(project_id)
    project = {**project, "sections": visible_section_text(project)}
    docs = store.list_documents(project_id)
    ensure_grant_income_export_safe(store, project, docs)
    project = _student_template_project(store, project, docs)
    project["_documents"] = docs
    view = material_view(project, docs)
    effective = (view.get("requirements") or {}).get("effective", {})
    template = next((d for d in docs if d["id"] == project.get("template_document_id")), None)
    warnings, containers, token_sections, paragraph_anchors = [], {}, set(), {}
    for missing in project.get("_missing_export_documents", []):
        if missing.get("kind") != "template":
            warnings.append(f"{missing.get('name') or '图片'} 暂不可用，未能嵌入；请重新上传或手动补充。")
    template_unfilled_fields = []
    template_document = _open_word_template(template)
    used_template = template_document is not None
    template_path = Path(template["stored_path"]) if template and template.get("stored_path") else None
    template_unavailable = bool(project.get("template_document_id") and
        (not template or not template_path or not template_path.is_file() or
         (template_path.suffix.lower() == ".docx" and not used_template)))
    if template_unavailable:
        warnings.append("学校模板暂不可用或无法打开；已使用通用格式保留正文，请重新上传模板并核对格式。")
    if used_template:
        document = template_document
        # Use destinations actually written by the shared form filler. Rescanning
        # labels here can select a merged heading or a reserved approval cell.
        replaced = _replace_tokens(document, project, token_sections, paragraph_anchors)
        filled = _fill_labeled_tables(document, project, containers) | _fill_labeled_paragraphs(document, project) | token_sections
        for sid, (parent, paragraph) in paragraph_anchors.items():
            # Keep template paragraph properties; replace only generated body.
            residual = paragraph.text.replace(str(project["sections"].get(sid) or "待补充"), "", 1)
            paragraph.clear()
            if residual:
                paragraph.add_run(residual)
            containers[sid] = ParagraphRegion(parent, paragraph)
        template_unfilled_fields = _template_unfilled_fields(document)
        if template_unfilled_fields:
            warnings.append("学校模板仍有未填写内容，请在 Word 中补齐后再提交。")
        if project.get("_template_fact_conflict"):
            warnings.append("提供的信息有不同说法，请确认后再填写学校模板。")
        if not filled:
            warnings.append("学校模板未找到可映射区域，原件保留，正文附在后面；模板适配未完成")
        for sid in filled:
            if sid not in containers:
                warnings.append(f"章节 {sid} 已填入段落区域，附图单独保留，请核对模板位置")
    else:
        from .skills import normalize_skill_id, registry
        skill_id = normalize_skill_id(project.get("state", {}).get("skill_id", "innovation-research"))
        skill = registry.get(skill_id)
        skill_name = (skill or {}).get("display_name") or (skill or {}).get("name") or "申报材料"
        is_innovation = skill_id == "innovation-research"
        document, filled = Document(), set()
        section = document.sections[0]
        section.page_width, section.page_height = Cm(21), Cm(29.7)
        section.top_margin, section.bottom_margin = Cm(2.5), Cm(2.5)
        section.left_margin, section.right_margin = Cm(3), Cm(2.6)
        normal = document.styles["Normal"]
        normal.font.name, normal.font.size = STYLE["font"], Pt(12)
        normal._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), STYLE["font"])
        font_rule = effective.get("font")
        if font_rule:
            requested = next((name for name in ("宋体", "黑体", "楷体", "仿宋", "Noto Serif CJK SC", "Noto Sans CJK SC")
                              if name in font_rule["value"]), None)
            if requested:
                normal.font.name = requested
                normal._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), requested)
                warnings.append(f"要求字体为 {requested}，需核对渲染环境是否发生字体替代")
            else:
                warnings.append("字体要求无法自动解释，已保留原文要求，请人工核对")
        cover_org = _text(document, "大学生创新创业训练计划" if is_innovation else "申报材料", heading=True, size=22)
        cover_org.alignment = WD_ALIGN_PARAGRAPH.CENTER
        cover_org.paragraph_format.space_before = Pt(28)
        cover_org.paragraph_format.space_after = Pt(20)
        cover_kind = _text(document, "创新训练项目申报书（草稿）" if is_innovation else f"{skill_name}（草稿）", heading=True, size=26)
        cover_kind.alignment = WD_ALIGN_PARAGRAPH.CENTER
        cover_kind.paragraph_format.space_after = Pt(24)
        if project.get("title") and project["title"] != "新对话":
            _text(document, project["title"], heading=True, size=16).alignment = WD_ALIGN_PARAGRAPH.CENTER
        info = document.add_table(rows=0, cols=2)
        info.style = "Table Grid"
        fields = (
            ("项目类别", "创新训练项目"), ("申报级别", project.get("level")),
            ("所属学科", project.get("discipline")), ("申报学校", project.get("school")),
            ("项目负责人", project["state"].get("leader_name")),
            ("指导教师", project["state"].get("advisor_name")),
            ("项目周期", project["state"].get("duration")),
            ("申请经费", project["state"].get("budget")),
        ) if is_innovation else (
            ("材料类型", skill_name), ("学校", project.get("school")),
        )
        for label, value in fields:
            cells = info.add_row().cells
            cells[0].text, cells[1].text = label, value or "待补充"
        info.alignment = 1
        for row in info.rows:
            for cell in row.cells:
                for paragraph in cell.paragraphs:
                    paragraph.paragraph_format.space_before = Pt(3)
                    paragraph.paragraph_format.space_after = Pt(3)
        harden_table(info, header_rows=0)
        _text(document, "提交前，请对照正式通知核实事实与引用，并补齐缺失信息。")
        document.add_page_break()
        if template and not template_unavailable:
            warnings.append("非 Word 模板不能保留原版式；使用可编辑通用排版，需人工核对")
    # Keep approval/signature blocks last. Adding unmapped chapters after the
    # signature area falsely presents them as part of the official form.
    body_container = document
    if used_template:
        approval = ("审核意见", "评审意见", "审批意见", "学院意见", "学校意见",
                    "申请人签字", "负责人签字", "指导教师签字", "单位盖章")
        anchor = next((p._p for p in document.paragraphs
                       if any(marker in p.text for marker in approval)), None)
        if anchor is None:
            anchor = next((table._tbl for table in document.tables
                           if any(marker in cell.text for row in table.rows for cell in row.cells
                                  for marker in approval)), None)
        if anchor is not None:
            body_container = BodyRegion(document, anchor)

    if used_template:
        physical_order = {node: index for index, node in enumerate(document._element.body.iter())}
        def template_rank(section):
            region = containers.get(section["id"])
            element = region.cursor if isinstance(region, ParagraphRegion) else getattr(region, "_tc", None)
            return physical_order.get(element, len(physical_order) + 1)
        project["outline"] = sorted(project["outline"], key=template_rank)
    def figure_position(figure):
        sid = figure.get("section_id")
        content_blocks = blocks(project["sections"].get(sid, ""))
        explicit = next((i for i, block in enumerate(content_blocks)
                         if block["type"] == "figure" and block["id"] == figure["id"]), None)
        anchor = figure.get("anchor", -1)
        position = explicit if explicit is not None else (
            anchor + .5 if 0 <= anchor < len(content_blocks) else len(content_blocks) + 1)
        return (next((i for i, s in enumerate(project["outline"]) if s["id"] == sid), 1000),
                position, figure["id"])
    figures = sorted(project.get("diagrams", []), key=figure_position)
    numbers = {d["id"]: n for n, d in enumerate(figures, 1)}
    inserted = set()
    table_number = 0

    def references(text):
        def replace(match):
            key = match[1]
            if key not in numbers:
                warnings.append(f"图表引用不存在：{key}")
                return f"【缺失图表：{key}】"
            return f"图 {numbers[key]}"
        return re.sub(r"\[\[ref:([a-zA-Z0-9_-]+)\]\]", replace, text)

    def insert_figure(container, figure):
        key = figure["id"]
        if key in inserted:
            return
        inserted.add(key)
        number = numbers[key]
        path = Path(figure.get("preview") or "")
        _text(container, f"相关图示见图 {number}。")
        if path.is_file():
            try:
                from PIL import Image
                with Image.open(path) as picture:
                    width_cm = 13 if container is not document else 15
                    too_tall = width_cm * picture.height / picture.width > 19
                if too_tall:
                    warnings.append(f"图 {number} 过高，请拆分后插入；未通过缩小到不可读字号解决")
                    _text(container, f"【待补充：图 {number} 请拆分，原图保留在项目中】")
                else:
                    p = container.add_paragraph()
                    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    p.paragraph_format.keep_with_next = True
                    p.add_run().add_picture(str(path), width=Cm(width_cm))
            except Exception:
                # A broken optional image must not prevent exporting the
                # student's entire text. Keep a visible placeholder instead.
                warnings.append(f"图 {number} 无法读取或嵌入，请重新上传或手动插入")
                _text(container, f"【待补充：图 {number} 暂无法嵌入，请重新上传或手动插入】")
        else:
            warnings.append(f"图 {number} 图片缺失")
            _text(container, f"【待补充：图 {number} 图片缺失】")
        caption = _text(container, f"图 {number}　{figure.get('title', '项目图示')}", size=10.5)
        caption.alignment = WD_ALIGN_PARAGRAPH.CENTER
        caption.paragraph_format.first_line_indent = Pt(0)
        source = figure.get("source") or ("AI 生成概念示意，不代表实物或实测结果" if figure.get("renderer") == "gpt" else "项目资料，待核对")
        _text(container, f"来源：{source}")
        if figure.get("scene_text") and not has_current_text_confirmation(figure, path):
            warnings.append(f"图 {number} 场景文字尚未人工核对。如图片已更换，请核对当前版本。")

    for index, section in enumerate(project["outline"], 1):
        sid = section["id"]
        associated = [d for d in figures if d.get("section_id") == sid]
        if sid in filled:
            container = containers.get(sid)
            if container is None:
                for figure in associated:
                    insert_figure(body_container, figure)
                continue
            if not isinstance(container, ParagraphRegion):
                container.text = ""  # Only cells actually filled from a blank/placeholder.
        else:
            container = body_container
            heading = _text(container, f"{chapter_number(index)}、{section['title']}", heading=True)
            if "Heading 1" in document.styles:
                heading.style = document.styles["Heading 1"]
        content = project["sections"].get(sid) or "【待补充：本章内容】"
        section_blocks = blocks(content)
        if sid not in filled:
            # Only a chapter emitted above has a known Word chapter number.
            _number_section_headings(section_blocks, index)
        explicit_ids = {b["id"] for b in section_blocks if b["type"] == "figure"}
        for block_index, block in enumerate(section_blocks):
            if block["type"] == "figure":
                figure = next((d for d in associated if d["id"] == block["id"]), None)
                if figure:
                    insert_figure(container, figure)
                else:
                    warnings.append(f"本章图表占位不存在或不属于本章：{block['id']}")
            elif block["type"] == "table":
                table_number += 1
                _text(container, f"本章数据见表 {table_number}。")
                cap = _text(container, f"表 {table_number}　本章资料表", size=10.5)
                cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
                cap.paragraph_format.first_line_indent = Pt(0)
                cap.paragraph_format.keep_with_next = True
                rows = block["rows"]
                table = container.add_table(rows=0, cols=max(map(len, rows)))
                _style_generated_table(document, table)
                for row in rows:
                    cells = table.add_row().cells
                    for k, value in enumerate(row):
                        cells[k].text = references(value)
                harden_table(table, keep_together=False, header_rows=block["header_rows"])
            else:
                paragraph = _text(container, references(block["text"]), heading=block["type"] == "heading",
                                  size=12.5 if block["type"] == "heading" else None)
                if "outline_level" in block:
                    outline_level = OxmlElement("w:outlineLvl")
                    outline_level.set(qn("w:val"), str(block["outline_level"]))
                    paragraph._p.get_or_add_pPr().append(outline_level)
            for figure in associated:
                if figure["id"] not in explicit_ids and figure.get("anchor", -1) == block_index:
                    insert_figure(container, figure)
        for figure in associated:
            insert_figure(container, figure)
    for figure in figures:
        if figure["id"] not in inserted:
            warnings.append(f"图表 {figure['id']} 尚未关联有效章节，保留在附录")
            insert_figure(document, figure)
    citations = list(official_citation_lines(project["state"].get("official_sources", [])))
    if citations:
        heading = _text(body_container, "政策与学校通知来源", heading=True)
        if "Heading 1" in document.styles:
            heading.style = document.styles["Heading 1"]
        for line in citations:
            body_container.add_paragraph().add_run(line)
    if any(re.search(r"待补充|待验证|\{\{", str(v)) for v in project["sections"].values()):
        warnings.append("正文仍包含待补充或待验证内容")
    if view["stale"]:
        warnings.append("存在可能过期的章节或图表")
    if any(x["status"] == "needs_confirmation" for x in view["requirements"]["conflicts"]):
        warnings.append("存在未解决的同级要求冲突")
    for conflict in view["requirements"]["conflicts"]:
        if conflict["status"] == "priority_applied":
            warnings.append(f"要求“{conflict['key']}”存在不同优先级内容；草稿按已记录优先级处理，请核对")
    if used_template and effective.get("font"):
        warnings.append(f"学校模板优先；正式字体要求为“{effective['font']['value']}”，未静默覆盖模板字体")
    target = folder / "proposal.docx"
    for key in ("word_count", "page_limit", "format", "sections", "content"):
        if key in effective and not (used_template and key == "font"):
            warnings.append(f"请核对适用要求 {key}：{effective[key]['value']}")
    document.core_properties.title = project["title"]
    document.core_properties.author = ""
    document.save(target)
    # Hardening is optional and may fail during save. Write to a separate
    # file so a failed layout step cannot corrupt the already generated Word.
    # Preserve formal templates: the generic hardener can alter pagination.
    if not used_template:
        hardened = folder / ".proposal-hardened.docx"
        try:
            from utils.docx_layout_fix import fix
            fix(target, out=hardened)
            hardened.replace(target)
        except Exception:
            warnings.append("排版优化未完成，已保留原始 Word 草稿；请检查格式。")
        finally:
            hardened.unlink(missing_ok=True)
    from .tools import ProposalTools
    validation = ProposalTools(store).validate_project(project_id)
    warnings.extend(validation.get("claim_audit", {}).get("warnings", []))
    template_status = ("needs_review" if template_unavailable or template and (not used_template or template_unfilled_fields or not filled
                                                        or project.get("_template_fact_conflict"))
                       else "mapped" if used_template else "generic")
    if template_status == "needs_review":
        validation = dict(validation)
        validation["passed"] = False
        validation["consistency_warnings"] = [*validation.get("consistency_warnings", []),
            "学校模板尚有未填写内容或无法自动映射，请在 Word 中检查并补齐。"]
    return {"file": "proposal.docx", "warnings": sorted(set(warnings)), "validation": validation,
            "effective_requirements": effective,
            "template_status": template_status, "template_unfilled_fields": template_unfilled_fields,
            "input_snapshot": view["snapshot"], "layout_profile": STYLE}


def _render_pdf_previews(pdf: Path, folder: Path, checks: list) -> list[str]:
    pages = []
    with open_pdf(pdf) as document:
        if len(document) > 160:
            raise ValueError("文档超过 160 页，请拆分后检查")
        for index in range(len(document)):
            with closing(document[index]) as page:
                with closing(page.get_textpage()) as textpage:
                    text = textpage.get_text_range()
                if "\ufffd" in text or "\u25a1" in text:
                    checks.append({"rule": "glyph", "status": "needs_review", "detail": f"第 {index+1} 页可能缺字"})
                if not text.strip() and not any(page.get_objects()):
                    checks.append({"rule": "blank_page", "status": "needs_review", "detail": f"第 {index+1} 页可能为空白"})
                name = f"page-{index+1:03d}.png"
                save_page_png(page, folder / name, scale=1.25)
                pages.append(name)
    return pages


def check_pages(folder: Path, report: dict[str, Any]) -> dict[str, Any]:
    """Actual conversion gate; failed/skipped checks are never reported passed."""
    from utils.layout_audit import audit
    from .material_figures import font_path
    static = audit(folder / "proposal.docx", render=False)
    checks = [{"rule": x.rule, "status": "failed" if x.level == "FAIL" else "needs_review",
               "detail": x.detail} for x in static.issues]
    checks.append({"rule": "font", "status": "needs_review",
                   "detail": "须核对实际字体替代与特殊字形；不能仅凭字体配置断言完整"})
    engine = shutil.which("soffice") or shutil.which("libreoffice")
    if not engine:
        checks.append({"rule": "page_render", "status": "not_checked", "detail": "未安装 LibreOffice"})
        return {**report, "checks": checks, "quality_status": "not_checked", "pages": []}
    font_path()  # Explicit failure on missing CJK font.
    profile = folder / "lo-profile"
    process = subprocess.run(
        [engine, f"-env:UserInstallation={profile.resolve().as_uri()}", "--headless", "--norestore",
         "--convert-to", "pdf", "--outdir", str(folder.resolve()), str((folder / "proposal.docx").resolve())],
        capture_output=True, timeout=180,
    )
    pdf = folder / "proposal.pdf"
    if process.returncode or not pdf.is_file():
        checks.append({"rule": "page_render", "status": "failed", "detail": "Word 转 PDF 失败"})
        return {**report, "checks": checks, "quality_status": "failed", "pages": []}
    pages = _render_pdf_previews(pdf, folder, checks)
    checks.append({"rule": "page_render", "status": "passed", "detail": f"已渲染 {len(pages)} 页"})
    try:
        from utils.layout_audit import check_rendered
        before_count = len(static.issues)
        check_rendered(static, pdf)
        for issue in static.issues[before_count:]:
            checks.append({"rule": issue.rule, "status": "needs_review", "detail": issue.detail})
        if any("pymupdf" in s for s in static.skipped):
            checks.append({"rule": "page_geometry", "status": "not_checked", "detail": "未安装 PyMuPDF"})
    except Exception:
        checks.append({"rule": "page_geometry", "status": "not_checked", "detail": "页面几何检查未完成"})
    # Machine checks cannot certify arbitrary overlaps, scene text or formal fonts.
    checks.append({"rule": "visual_review", "status": "needs_review",
                   "detail": "请在页面预览核对裁切、图题、字体、清晰度及学校模板"})
    status = "failed" if any(c["status"] == "failed" for c in checks) else "needs_review"
    return {**report, "checks": checks, "quality_status": status, "pages": pages}
