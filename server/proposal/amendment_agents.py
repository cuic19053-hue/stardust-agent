"""Grounded tools for four proposal amendment roles. All operations are read-only.

Amounts are calculated with Decimal in yuan. The supported document change is a
single explicit per-project funding ceiling. Ambiguous scope, competing ceilings
and unconfirmed reallocations go back to the student.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import re

from .markdown_tables import is_header_separator, pipe_cells
from .project_claims import _numeric_value


_NUMBER = r"(?:\d{1,3}(?:[,，]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万亿点]+?)"
_MONEY = rf"(?P<number>{_NUMBER})\s*(?P<unit>万元|千元|元)"
_CURRENCY = re.compile(_MONEY)
_CAP = re.compile(r"(?:资助|申请经费|申请金额|拨款|资金额度|经费额度|项目经费)(?:金额|经费|资金|额|额度|标准)?\s*"
                  r"(?:的)?(?:最高(?:限额|额度|额)?|上限|不(?:得)?超过|不高于|限额|封顶)|"
                  r"(?:最高|最大|最多)(?:申请|获批|获得|可获|可申请|可)?(?:资助(?:金额|经费|额|标准)?|申请金额|拨款)")
_ASK = r"(?:申请(?:学校|校级|校方)?(?:资助(?:经费|金额|资金|额)?|经费(?:总额|合计|金额)?|资金(?:总额)?|金额|拨款)|申报(?:经费|金额)|拟申请额)"
_LINK = r"[\s|：:=]*(?:(?:人民币|调整后|共计|合计|总计|总额|金额|计为|为|共|计)\s{0,8}[：:=]?\s{0,8}){0,3}"
_EXCLUDED = re.compile(r"去年|上年|历年|上一年|往年|上年度|上个项目|前次|曾经|历史|示例|举例|例如|假设|参考样例|"
                       r"原计划|此前|原先|原来|备选方案|拟调整|尚未确定|不确定|\?|？")
_CAP_UNCERTAIN = re.compile(r"拟定|待定|暂定|待确认|拟调整|草案|征求意见|不少于|不低于|区间|范围|至多约|约为")
_CAP_ITEM = re.compile(r"(?:差旅|材料|设备|会议|劳务|印刷|测试|住宿|交通|餐饮|管理|咨询|出版)费")
_RANGE = re.compile(r"\s*(?:至|到|[-~～—–]|或|左右|起|以上|以下|[／/每]|按人|按月|按年)")
_OTHER_FUNDING = re.compile(r"自筹|自有资金|自付|垫付|企业(?:承担|出资|预算|经费|赞助|资助|配套)|向企业申请|"
                            r"企业.{0,8}(?:承担|支付)|由.{1,12}(?:承担|支付)|配套资金")
_SCHOOL_FUNDING = re.compile(r"(?:学校|校级|校方)(?:资助|拨款|经费|预算)")
_TABLE_AMOUNT = re.compile(r"(?:申请|预算|资助)?(?:金额|经费|资金|额度)|预算")
_TABLE_UNIT = re.compile(r"[（(]\s*(万元|千元|元)\s*[）)]$")
_OTHER_CAP = re.compile(r"每(?:人|位|名|月|年|次|天|份)|人均|单人|每个(?:团队成员|学生|成员)|按(?:人|月|人次)|总资助|合计资助|(?:全校|全院|本批次|所有项目)(?:经费合计|资助总额|的?资助上限)|仅限(?:个人|差旅|会议)")
_PAGE = re.compile(r"\[\s*(第\s*\d+\s*页)\s*\]")
_TRAILING = re.compile(r"\s*(?:人民币)?(?:为|是|不(?:得)?超过|不高于|调整为|调整至|规定为)?\s*[:：]?\s*(?:人民币)?\s*$")
_TRACKS = {"innovation-research": ("创新训练", "大创"), "创新训练": ("创新训练", "大创"),
           "大创": ("创新训练", "大创", "大学生创新创业训练计划")}
_OTHER_TRACK = re.compile(r"创业实践|创业训练|挑战杯|互联网\+|奖学金")


def _id(*parts):
    return hashlib.sha256("\0".join(map(str, parts)).encode()).hexdigest()[:20]


def _out(value: Decimal):
    return int(value) if value == value.to_integral() else float(value)


def _display(value: Decimal):
    return format(value.normalize(), "f")


def _amount(number, unit):
    raw = number.replace(",", "").replace("，", "")
    if len(raw) > 24:
        return None
    try:
        n = _numeric_value(raw)
        if n is None:
            return None
        value = n * {"万元": 10000, "千元": 1000, "元": 1}[unit]
        if value < 0 or value > 1_000_000_000 or value != value.quantize(Decimal(".01")):
            return None
        return value
    except (InvalidOperation, ValueError):
        return None


def _input_amount(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    text = str(value).strip()
    if not text.endswith("元"):
        text += "元"
    match = _CURRENCY.fullmatch(text)
    return _amount(*match.groups()) if match else None


def _text(doc):
    return str(doc.get("extracted_text") or doc.get("text") or "")


_YEAR = re.compile(r"(?<!\d)(20\d{2})(?=\s*(?:年|届|级|学年|年度))")
_SCHOOL = re.compile(r"[\u3400-\u9fff]{2,20}(?:大学|学院)(?!生)")
_NEGATED_CAP = re.compile(r"(?:不设(?:置)?|取消|撤销|废止|不适用|不执行).{0,8}(?:上限|限额|最高资助)|"
                          r"(?:资助上限|原上限|上述上限|此上限|该上限|原条款|该条款|上述条款).{0,28}(?:取消|撤销|废止|不适用|不再执行|失效)")
_NEGATED_TRACK = re.compile(r"(?:不(?:适用|接受|含|包含|包括|面向|支持)|不对|排除|不针对|非).{0,8}(?:创新训练|大创)|"
                            r"(?:创新训练|大创).{0,8}(?:不(?:适用|在范围|在此范围|属于适用范围)|除外)|"
                            r"(?:仅(?:适用|面向|限|支持|接受)|适用对象[：:]?).{0,8}(?:创业实践|创业训练|挑战杯|奖学金)")


def _heading(doc):
    lines = [line.strip() for line in _text(doc).splitlines() if line.strip()][:4]
    return (str(doc.get("original_name") or doc.get("name") or "") + "\n" + "\n".join(lines))[:2000]


def _scope_labels(heading, expected_school):
    # Only the named institution and marked year are comparable; an amount such
    # as “2025元” must never become an application year.
    schools = set()
    for match in _SCHOOL.finditer(heading):
        name = re.sub(r"^(?:关于|转发|来源|适用于|本通知适用于|仅限|仅面向|由)", "", match[0])
        if expected_school and name.endswith(expected_school):
            name = expected_school
        if name not in {"各学院", "本学院", "所属学院", "各大学", "所在学院"}:
            schools.add(name)
    return schools, set(_YEAR.findall(heading))


def _scope_issue(doc, scope):
    heading = _heading(doc)
    school = str(scope.get("school") or "").strip()
    year = str(scope.get("year") or "").strip()
    track = str(scope.get("track") or "").strip()
    schools, years = _scope_labels(heading, school)
    if len(schools) > 1 or (school and (school not in heading or (schools and schools != {school}))):
        return "通知中的学校与项目不符或涉及多所学校，请核对适用范围。"
    if len(years) > 1 or (year and years != {year}):
        return "无法确认通知适用于本次申报年度。"
    if track:
        aliases = _TRACKS.get(track, (track,))
        wording = _text(doc).replace("创新创业训练计划", "大创")
        heading = heading.replace("创新创业训练计划", "大创")
        if _OTHER_TRACK.search(wording) or _OTHER_TRACK.search(heading):
            return "通知涉及其他赛道，请人工核对创新训练适用的条款及上限。"
        if not any(alias in heading for alias in aliases) or _NEGATED_TRACK.search(wording):
            return "无法从通知确认本次申报赛道。"
    return ""


def _citation(doc):
    hits = []
    page = ""
    body = _text(doc)
    if _NEGATED_CAP.search(body):
        return None
    for line_no, line in enumerate(body.splitlines(), 1):
        loc = _PAGE.search(line)
        if loc:
            page = loc[1]
        for sentence in re.split(r"(?<=[。！？；;])", line):
            quote = sentence.strip()
            cap = _CAP.search(quote)
            if not cap:
                continue
            if (len(quote) > 500 or _CAP_UNCERTAIN.search(quote) or _EXCLUDED.search(quote) or _OTHER_CAP.search(quote)
                    or _CAP_ITEM.search(quote) or _OTHER_TRACK.search(quote.replace("创新创业训练计划", "大创"))):
                return None
            tail = quote[cap.end():]
            amounts = list(_CURRENCY.finditer(tail))
            if len(amounts) == 2 and re.fullmatch(r"\s*(?:为|从|由|原为)?\s*", tail[:amounts[0].start()]) and re.fullmatch(
                    r"\s*[,，]?\s*(?:现)?(?:调整|降低|下调|提高|上调|变更|修改|改|降|提)(?:为|至|到)\s*", tail[amounts[0].end():amounts[1].start()]):
                match = amounts[1]
                prior = _amount(*amounts[0].groups())
                if prior is None:
                    return None
            elif len(amounts) == 1 and _TRAILING.fullmatch(tail[:amounts[0].start()]):
                match = amounts[0]
                prior = None
            else:
                return None
            value = _amount(*match.groups())
            if value is None or value <= 0 or _RANGE.match(tail[match.end():]):
                return None
            source_id = str(doc.get("id") or "")
            hits.append({"id": _id(source_id, line_no, quote), "source_id": source_id,
                         "source_name": str(doc.get("original_name") or doc.get("name") or source_id),
                         "source_ref": page or f"行 {line_no}", "line": line_no,
                         "quote": quote, "amount": _out(value),
                         **({"prior_amount": _out(prior)} if prior is not None else {})})
    if (not hits or len({h["amount"] for h in hits}) != 1
            or len({h.get("prior_amount") for h in hits if "prior_amount" in h}) > 1):
        return None
    return next((h for h in hits if "prior_amount" in h), hits[0])


def compare_notices(previous, current, *, scope=None):
    """Read the original documents. Locations are page markers when present, else lines."""
    scope = scope or {}
    result = {"status": "needs_review", "previous": None, "current": None, "reason": ""}
    if not previous.get("id") or not current.get("id") or previous["id"] == current["id"]:
        return {**result, "reason": "请选择两份不同版本的通知。"}
    for key, doc in (("previous", previous), ("current", current)):
        issue = _scope_issue(doc, scope)
        if issue:
            return {**result, "reason": issue}
        result[key] = _citation(doc)
        if not result[key]:
            return {**result, "reason": "通知中没有唯一、明确的项目资助上限，请核对原文。"}
    old_scope = _scope_labels(_heading(previous), str(scope.get("school") or ""))
    new_scope = _scope_labels(_heading(current), str(scope.get("school") or ""))
    if any(a and b and a != b for a, b in zip(old_scope, new_scope)):
        return {**result, "reason": "两份通知注明的学校或年度不同，不能作为同一申报的修订版本。"}
    old, new = result["previous"], result["current"]
    if "prior_amount" in new and new["prior_amount"] != old["amount"]:
        return {**result, "reason": "新通知所引的原上限与选中的旧通知不一致，请核对版本。"}
    unchanged = old["amount"] == new["amount"]
    return {**result, "status": "unchanged" if unchanged else "ready",
            "reason": "两份通知的明确资助上限相同。" if unchanged else "已定位两份通知中的资助上限条款。"}


@dataclass(frozen=True)
class _Mention:
    section: str
    start: int
    end: int
    token: str
    quote: str
    value: Decimal | None
    unit: str


def funding_heading(line):
    """Only an explicit funding heading changes the source of subsequent lines."""
    if len(line) > 100 or re.search(r"[。；;！？|]", line) or _CURRENCY.search(line):
        return None
    school = _SCHOOL_FUNDING.search(line)
    other = _OTHER_FUNDING.search(line)
    if other and not school:
        return "external"
    if school and not other:
        return "school"
    return None


def _table_amount_columns(cells):
    columns = []
    for index, cell in enumerate(cells):
        unit = _TABLE_UNIT.search(cell)
        name = cell[:unit.start()].strip() if unit else cell
        if unit and name and not _TABLE_AMOUNT.fullmatch(name):
            # A unit-price or separately funded column is not a grant amount.
            return []
        if _TABLE_AMOUNT.fullmatch(name) or unit:
            columns.append((index, unit[1] if unit else ""))
    return columns


def _table_mention(line, cells, layout, labels, section, offset):
    """Use the amount column's own unit and preserve its exact character offset."""
    row = line.strip()
    if _EXCLUDED.search(row) or _OTHER_FUNDING.search(row):
        return None
    width, columns = layout if layout else (2, [(1, "")])
    if len(cells) == width and len(labels) == len(columns) == 1:
        column, heading_unit = columns[0]
        if column != labels[0] and column < len(cells):
            token = cells[column]
            money = _CURRENCY.fullmatch(token)
            unit = money["unit"] if money else heading_unit
            number = money["number"] if money else token
            if unit and (not heading_unit or unit == heading_unit) and re.fullmatch(_NUMBER, number):
                value = _amount(number, unit)
                # Count the same unescaped separators as pipe_cells; an escaped
                # pipe in a description must not move a patch into that text.
                starts = [m.end() for m in re.finditer(r"(\\*)\|", line)
                          if len(m[1]) % 2 == 0]
                if not line.lstrip().startswith("|"):
                    starts.insert(0, 0)
                pos = offset + line.index(token, starts[column])
                return _Mention(section, pos, pos + len(token), token, row, value, unit)
    # Keep an unresolved budget row visible to the interview and final verification.
    return _Mention(section, offset, offset + len(line.rstrip()), row, row, None, "")


def _mentions(sections, label):
    pattern = re.compile(rf"(?:{label}){_LINK}(?P<money>{_MONEY})")
    cell_label = re.compile(label)
    output = []
    for section, body in sections.items():
        offset = 0
        layout = None
        source = None
        lines = body.splitlines(keepends=True)
        for i, line in enumerate(lines):
            line_offset = offset
            offset += len(line)
            if "|" not in line:
                layout = None
                source = funding_heading(line) or source
            if source == "external":
                continue
            if "|" in line:
                cells = pipe_cells(line)
                if i + 1 < len(lines) and is_header_separator(pipe_cells(lines[i + 1]), cells):
                    layout = len(cells), _table_amount_columns(cells)
                    continue
                labels = [j for j, cell in enumerate(cells) if cell_label.fullmatch(cell)]
                if layout is None and not labels:
                    headings = _table_amount_columns(cells)
                    if headings or any(_TABLE_UNIT.search(cell) for cell in cells):
                        layout = len(cells), headings
                        continue
                if labels:
                    mention = _table_mention(line, cells, layout, labels, section, line_offset)
                    if mention:
                        output.append(mention)
                    continue
            for part in re.finditer(r"[^。；;！？\n]+[。；;！？]?", line):
                sentence = part.group()
                if _EXCLUDED.search(sentence):
                    continue
                for m in pattern.finditer(sentence):
                    value = _amount(m["number"], m["unit"])
                    prefix = sentence[:m.start()]
                    # Separate the funding clauses without splitting thousands separators.
                    near = re.split(r"(?<!\d)[，,]|[，,](?!\d)", prefix)[-1] + sentence[m.start():]
                    narrow = re.split(r"(?<!\d)[，,]|[，,](?!\d)", near)[0]
                    if _OTHER_FUNDING.search(narrow):
                        continue
                    if (value is None or _RANGE.match(sentence[m.end():])
                            or re.search(r"(?:不|未|上限|自筹|历史|原)\s*$", prefix)):
                        continue
                    pos = line_offset + part.start()
                    output.append(_Mention(section, pos + m.start("money"), pos + m.end("money"),
                                           m["money"], sentence.strip(), value, m["unit"]))
    return output


def _adjustment(raw):
    if not isinstance(raw, dict) or raw.get("confirmed") is not True:
        return None
    item = str(raw.get("item") or "").strip()
    if (not re.fullmatch(r"[\u3400-\u9fff]{1,16}(?:费(?:用)?|支出|耗材|采购)", item)
            or re.search(r"总|合计|资助|申请|自筹|预计|去年", item)):
        return None
    old, new = (_input_amount(raw.get(k)) for k in ("old_amount", "new_amount"))
    if old is None or new is None or not 0 <= new < old:
        return None
    return {"confirmed": True, "item": item, "old_amount": _out(old), "new_amount": _out(new)}


def _continue_interview(info, prior, adjustment, sections, cap, asks):
    # The API supplies a receipt only after matching the exact accepted-draft
    # fingerprint, both notice revisions and the project scope. Reuse its original
    # totals: reducing an already updated total again would double-deduct.
    invalid = {**info, "reason": "已确认方案与草稿或本次输入不一致，请重新核对。"}
    approved = _adjustment(prior.get("adjustment"))
    initial = _input_amount(prior.get("requested_amount"))
    final = _input_amount(prior.get("revised_amount"))
    if not approved or initial is None or final is None or not 0 <= final <= cap < initial:
        return invalid
    if adjustment is not None and _adjustment(adjustment) != approved:
        return invalid
    old, new = (Decimal(str(approved[k])) for k in ("old_amount", "new_amount"))
    item_amounts = {m.value for m in _mentions(sections, re.escape(approved["item"]))}
    if (initial - old + new != final or old > initial or not asks or not item_amounts
            or not asks <= {initial, final} or not item_amounts <= {old, new}):
        return invalid
    remaining = initial in asks or old in item_amounts
    return {**info, "status": "ready" if remaining else "no_change", "shortfall": _out(initial-cap),
            "requested_amount": _out(initial), "revised_amount": _out(final), "adjustment": approved,
            "reason": "沿用已确认的调整，只建议尚未接受的修改。" if remaining else "已确认的改动已全部反映在章节中。"}


def interview_budget(notice, sections, adjustment=None, *, prior=None):
    info = {"status": "needs_review", "reason": "", "question": "", "requested_amount": None,
            "shortfall": None, "cap": None, "adjustment": None, "revised_amount": None}
    if notice["status"] not in {"ready", "unchanged"}:
        return {**info, "reason": notice["reason"]}
    cap = Decimal(str(notice["current"]["amount"]))
    values = {m.value for m in _mentions(sections, _ASK)}
    info["cap"] = _out(cap)
    if prior is not None:
        if not isinstance(prior, dict):
            return {**info, "reason": "已确认方案记录格式无效，请重新核对。"}
        return _continue_interview(info, prior, adjustment, sections, cap, values)
    if None in values:
        return {**info, "reason": "无法确定预算表的申请金额列或单位，请核对原表。"}
    if len(values) != 1:
        return {**info, "reason": "草稿中需有唯一且明确的本次申请资助金额。",
                "question": "请先核对并在原稿中明确本次申请资助的金额，自筹资金和总成本请分别列出。"}
    requested = values.pop()
    shortfall = max(Decimal(0), requested - cap)
    info.update(requested_amount=_out(requested), shortfall=_out(shortfall))
    if not shortfall:
        return {**info, "status": "no_change", "reason": "申请金额在新上限以内。"}
    question = f"本次申请超出上限{_display(shortfall)}元。你确认要调整哪一项？请填写科目、原金额和新金额。"
    resolved = _adjustment(adjustment)
    if not resolved:
        return {**info, "status": "needs_confirmation", "question": question, "reason": "等待学生确认具体调整。"}
    old = Decimal(str(resolved["old_amount"]))
    new = Decimal(str(resolved["new_amount"]))
    amounts = {x.value for x in _mentions(sections, re.escape(resolved["item"]))}
    if amounts != {old}:
        return {**info, "reason": "确认的原科目金额与草稿不一致或缺少明确依据。", "question": question}
    revised = requested - old + new
    if revised > cap or revised < 0 or old > requested:
        return {**info, "status": "needs_confirmation", "reason": "确认的调整无法使申请金额合理且满足上限。", "question": question}
    return {**info, "status": "ready", "adjustment": resolved, "revised_amount": _out(revised),
            "reason": "已将确认金额与草稿科目和新上限核对。"}


def _replacement(mention, target):
    divisor = {"万元": 10000, "千元": 1000, "元": 1}[mention.unit]
    value = _display(Decimal(str(target)) / divisor)
    if not mention.token.endswith("元"):
        return value  # table with the unit in its column heading
    original = _CURRENCY.fullmatch(mention.token)
    return value + mention.token[original.end("number"):]


def propose_edits(notice, interview, sections):
    if interview["status"] != "ready" or notice["status"] not in {"ready", "unchanged"}:
        return []
    adj = interview["adjustment"]
    targets = [("requested", _ASK, interview["requested_amount"], interview["revised_amount"], "同步本次申请资助额"),
               ("item", re.escape(adj["item"]), adj["old_amount"], adj["new_amount"], "同步学生确认的科目金额")]
    patches = []
    for kind, label, old, target, reason in targets:
        for m in _mentions(sections, label):
            if m.value != Decimal(str(old)):
                continue
            after = _replacement(m, target)
            patches.append({"id": _id(m.section, m.start, m.token, after, notice["current"]["id"]),
                            "section": m.section, "start": m.start, "end": m.end, "before": m.token,
                            "after": after, "quote": m.quote, "reason": reason, "kind": kind,
                            "source_id": notice["current"]["id"]})
    return patches


def preview_edits(sections, patches, selected_ids=None):
    """Apply an exact, non-overlapping subset to an in-memory copy of the original."""
    known = {p["id"] for p in patches}
    ids = known if selected_ids is None else set(selected_ids)
    if not ids <= known or len(known) != len(patches):
        raise ValueError("所选改动与本次草稿不一致。")
    result = dict(sections)
    limits = {k: len(v) for k, v in sections.items()}
    for p in sorted((p for p in patches if p["id"] in ids), key=lambda p: (p["section"], -p["start"])):
        sid, start, end = p["section"], p["start"], p["end"]
        if (sid not in sections or not 0 <= start < end <= limits[sid]
                or sections[sid][start:end] != p["before"]):
            raise ValueError("章节内容或替换位置已变化，请重新分析。")
        result[sid] = result[sid][:start] + p["after"] + result[sid][end:]
        limits[sid] = start
    return result


def verify_draft(previous, current, sections, adjustment=None, *, scope=None, original_sections=None, prior=None):
    """Independently inspect original notice and the supplied draft, never writer output labels."""
    notice = compare_notices(previous, current, scope=scope)
    if notice["status"] == "needs_review":
        return {"status": "needs_review", "findings": [], "reason": notice["reason"]}
    source = notice["current"]
    cap = Decimal(str(source["amount"]))
    findings = []

    def flag(m, kind, reason, evidence):
        findings.append({"id": _id(m.section, m.start, kind), "kind": kind, "section": m.section,
                         "start": m.start, "end": m.end, "quote": m.quote, "reason": reason, "source": evidence})

    requested = _mentions(sections, _ASK)
    if any(m.value is None for m in requested):
        return {"status": "needs_review", "findings": [], "reason": "无法确定预算表的申请金额列或单位，请核对原表。"}
    if not requested:
        return {"status": "needs_review", "findings": [], "reason": "未定位明确的本次申请金额，请人工复核。"}
    expected = None
    if prior is not None or (original_sections is not None and adjustment):
        decision = interview_budget(notice, original_sections if original_sections is not None else sections,
                                    adjustment, prior=prior)
        if decision["status"] in {"ready", "no_change"} and decision["adjustment"]:
            adjustment = decision["adjustment"]
            expected = Decimal(str(decision["revised_amount"]))
        elif decision["status"] != "no_change":
            return {"status": "needs_review", "findings": [], "reason": decision["reason"]}
    # When there is only one distinct compliant amount, report the violating text,
    # not compliant chapters that happen to coexist with it in a partial preview.
    inconsistent = len({m.value for m in requested if m.value <= cap}) > 1
    for m in requested:
        if m.value > cap:
            flag(m, "over_cap", f"本次申请额超过通知上限{_display(cap)}元。", source)
        elif expected is not None and m.value != expected:
            flag(m, "adjustment_mismatch", f"申请金额与学生确认调整后的{_display(expected)}元不一致。",
                 {"source_name": "学生确认", **_adjustment(adjustment)})
        elif expected is None and inconsistent:
            flag(m, "inconsistent_request", "各章节陈述的本次申请金额不一致。", source)
    if adjustment:
        adj = _adjustment(adjustment)
        if not adj:
            return {"status": "needs_review", "findings": findings, "reason": "科目调整尚待有效确认。"}
        items = _mentions(sections, re.escape(adj["item"]))
        if not items:
            return {"status": "needs_review", "findings": findings, "reason": "未在草稿中定位已确认的科目。"}
        for m in items:
            if m.value != Decimal(str(adj["new_amount"])):
                flag(m, "item_mismatch", f"该科目与学生确认的{adj['new_amount']}元不一致。",
                     {"source_name": "学生确认", **adj})
    return {"status": "issues" if findings else "passed", "findings": findings,
            "reason": "请复核标记的金额。" if findings else "已核对明确列出的申请金额、上限和已确认的调整科目。"}
