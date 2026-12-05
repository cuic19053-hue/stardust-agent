"""Project-scoped oral amendments, previewed against the current saved draft."""
from __future__ import annotations

import hashlib
import json
import re
import uuid

from .materials import MaterialConflict
from .sections import visible_section_text
from .student_intake_guard import number

PENDING = "_pending_fact_update"
HISTORY = "_fact_updates"
LABELS = {"budget": "项目总预算", "equipment_budget": "设备费预算", "duration": "项目周期"}
LABEL = r"项目总预算|项目预算|经费预算合计|预算合计|总预算|预算总额|申请经费|项目总经费|经费总额|经费预算|预算|设备费预算|设备预算|设备费|项目周期|实施周期"
NUM = r"(?:[0-9]{1,10}(?:\.[0-9]{1,4})?万?|[零一二两三四五六七八九十百千万]{1,14})"
VALUE = rf"{NUM}(?:个月|月|年|元)?"
EDIT = r"更正为|纠正为|修改为|更新为|调整为|改成|改为"
DECL = re.compile(rf"(?:我们(?:的)?|我的|本次)?(?P<label>{LABEL})\s*(?P<verb>{EDIT}|是|为|[：:]|共)?\s*(?P<value>{VALUE})")
COST_PART = re.compile(rf"其中(?:设备费(?:预算)?(?:占|为|是)?(?P<a>{VALUE})|(?P<b>{VALUE})(?:是|为|用于)设备费)")
REFERENCE = re.compile(rf"(?P<label>{LABEL}|预算经费总额|合计|总计)(?:为|是|共计|共|[：:]|\s*\|)?\s*(?P<value>{VALUE})(?![0-9.零一二两三四五六七八九十百千万])")
PROTECTED = re.compile(r"上年|去年|上期|上学期|原先|原定|原预算|原项目|历史|过去|此前|曾经|其他项目|另一项目|例如|示例|假设|如果|不超过|不得|上限|[约近]|实支|实付|[“”「」]|\[来源[：:]")
UNITS = {"duration": ("个月", "月", "年")}


def field(label):
    if "设备" in label:
        return "equipment_budget"
    return "duration" if "周期" in label else "budget"


def normalize(raw, key):
    units = UNITS.get(key, ("元",))
    unit = next((s for s in units if raw.endswith(s)), "")
    value = raw.removesuffix(unit) if unit else raw
    if not re.fullmatch(NUM, value) or (key == "duration" and not unit):
        return None
    # Common oral shorthand 一万二 means 12000, whereas 一万零二 means 10002.
    short = re.fullmatch(r"([一二两三四五六七八九])([万千百])([一二两三四五六七八九])", value)
    if short:
        scale = {"万": 10000, "千": 1000, "百": 100}[short[2]]
        qty = number(short[1]) * scale + number(short[3]) * (scale // 10)
    else:
        qty = number(value)
    if key == "duration" and unit == "年":
        qty *= 12
    if qty <= 0 or qty > 10**10:
        return None
    return format(qty.normalize(), "f") + ("个月" if key == "duration" else "元")


def stated_value(project, key):
    state = project["state"]
    return str((state.get("confirmed_facts") or {}).get(key, state.get(key, ""))).strip()


def amendment(project, text):
    if project["state"].get("skill_id", "innovation-research") != "innovation-research" or len(text) > 180:
        return None
    phrase = re.sub(r"^(?:更正一下|更正|纠正一下|纠正|刚才说错了)[，,:：\s]*", "", text.strip().rstrip("。！"))
    parts = re.split("[，,；;]", phrase)
    first = parts[0].strip()
    withdrawal = re.fullmatch(rf"(?:请)?(?:撤回|撤销|取消)(?:之前的|原先的)?({LABEL})", first)
    previous = project["state"].get(PENDING) or {}
    explicit_old = {}
    transition = re.fullmatch(rf"({LABEL})从({VALUE})(?:{EDIT})({VALUE})", first)
    if transition:
        key = field(transition[1])
        old, new = normalize(transition[2], key), normalize(transition[3], key)
        if not old or not new:
            return None
        explicit_old[key] = old
        changes = {key: new}
    elif withdrawal:
        changes = {field(withdrawal[1]): ""}
    else:
        match = DECL.fullmatch(first)
        if match:
            key, raw = field(match["label"]), match["value"]
        else:
            omitted = re.fullmatch(rf"(?:{EDIT})({VALUE})", first)
            previous_keys = list(previous.get("changes", {}))
            if not previous_keys and project["state"].get(HISTORY):
                previous_keys = list(project["state"][HISTORY][-1]["changes"])
            if not omitted or len(previous_keys) != 1:
                return None
            key, raw = previous_keys[0], omitted[1]
        value = normalize(raw, key)
        if not value:
            return None
        changes = {key: value}
    if len(parts) > 1:
        part = COST_PART.fullmatch(parts[1].strip()) if len(parts) == 2 else None
        if not part or not changes.get("budget"):
            return None
        equipment = normalize(part["a"] or part["b"], "equipment_budget")
        if not equipment or number(equipment[:-1]) > number(changes["budget"][:-1]):
            return None
        changes["equipment_budget"] = equipment
    prior = {key: stated_value(project, key) or explicit_old.get(key) or previous.get("prior", {}).get(key)
             or previous.get("changes", {}).get(key, "") for key in changes}
    return {"id": uuid.uuid4().hex, "quote": text.strip(), "changes": changes, "prior": prior}


def comparison_value(raw, key):
    return normalize(raw.strip(), key) if raw else None


def build_plan(project):
    pending = project["state"].get(PENDING)
    if not pending:
        return None, {}
    changes = pending["changes"]
    impacts, manual, sections = [], [], dict(project.get("sections") or {})
    titles = {s["id"]: s.get("title", s["id"]) for s in project.get("outline", [])}
    previous = {key: stated_value(project, key) or pending["prior"].get(key, "") for key in changes}
    for sid, body in visible_section_text(project).items():
        if not isinstance(body, str):
            continue
        revised = []
        budget_chapter = sid == "budget" or "预算" in titles.get(sid, "")
        mentions_equipment = False
        for clause in re.split(r"([。；;！？\n])", body):
            if budget_chapter and ("设备费" in clause or "设备预算" in clause):
                mentions_equipment = True
            def replace(match):
                label = match["label"]
                left = clause[:match.start()].strip()
                if label in {"总计", "合计"} and (not budget_chapter or left.strip("| ")):
                    return match[0]
                key = field(label)
                if key not in changes:
                    return match[0]
                old = comparison_value(match["value"], key)
                if old == changes[key]:
                    return match[0]
                # A suffix in e.g. 差旅预算 belongs to a different budget.
                if label in {"预算", "经费预算"} and left.strip("| ") not in {"", "本项目", "本次", "该项目", "本项目的", "本次项目的"}:
                    return match[0]
                if PROTECTED.search(clause) or (not match["value"].endswith(("元", "年", "月"))
                        and re.match(r"[\u4e00-\u9fff]", clause[match.end():])):
                    return match[0]
                    return match[0]
                if not old or old != comparison_value(previous[key], key):
                    manual.append({"section": sid, "title": titles.get(sid, sid), "text": match[0]})
                    return match[0]
                after = match[0][:match.start("value") - match.start()] + (changes[key] or "待确认")
                impacts.append({"section": sid, "title": titles.get(sid, sid), "before": match[0], "after": after})
                return after
            revised.append(REFERENCE.sub(replace, clause))
        if budget_chapter and changes.get("equipment_budget") and not mentions_equipment:
            line = "设备费预算为" + changes["equipment_budget"] + "。"
            revised.append(("\n" if body else "") + line)
            impacts.append({"section": sid, "title": titles.get(sid, sid), "before": "", "after": line})
        sections[sid] = "".join(revised)
    signature = [project["id"], pending, previous, project.get("sections"), titles]
    token = hashlib.sha256(json.dumps(signature, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {"token": token, "quote": pending["quote"], "changes": changes, "previous": previous,
            "impacts": impacts, "manual": manual}, sections


def confirmed_plan(project, token):
    state = dict(project["state"])
    history = list(state.get(HISTORY, []))
    if history and history[-1]["token"] == token:
        return history[-1], {}
    plan, sections = build_plan(project)
    if not plan or plan["token"] != token:
        raise MaterialConflict("口述、事实或章节已经变化，请重新预览。")
    facts, sources = dict(state.get("confirmed_facts", {})), dict(state.get("fact_sources", {}))
    for key, value in plan["changes"].items():
        if value:
            facts[key] = state[key] = value
            sources[key] = "学生确认口述：" + plan["quote"]
        else:
            for dest in (facts, state, sources):
                dest.pop(key, None)
    if plan["manual"]:
        # Keep the user's original sentences available for individual review.
        plan["manual"] = list({(r["section"], r["text"]): r for r in plan["manual"]}.values())
    state.update(confirmed_facts=facts, fact_sources=sources)
    state.pop(PENDING, None)
    record = {k: plan[k] for k in ("token", "quote", "changes", "previous", "manual")}
    record["sections"] = list(dict.fromkeys(r["title"] for r in plan["impacts"]))
    state[HISTORY] = [*history[-29:], record]
    return record, {"state": state, "sections": sections}


def apply_plan(store, project, token):
    record, fields = confirmed_plan(project, token)
    if fields and not store.update_project(project["id"], **fields, expected_revision=project["material_revision"]):
        raise MaterialConflict("项目已经变化，请重新预览。")
    return record
