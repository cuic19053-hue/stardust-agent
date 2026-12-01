"""Four bounded roles for an amendment; the model cannot execute writes."""
from __future__ import annotations

import re

from . import amendment_agents as domain
from .amendment_model import RoleTool, bind_model, run_role

ROLE_ORDER = ("notice", "interview", "writer", "verifier")
NO_ARGUMENTS = {"type": "object", "properties": {}, "additionalProperties": False}


def read_tool(description, read):
    return RoleTool(description, NO_ARGUMENTS, lambda _: read())


def read_choice(description, key, options, read, *, default=None):
    choices = {key: {"type": "string", "enum": list(options)}} if options else {}
    schema = {"type": "object", "properties": choices, "additionalProperties": False}
    return RoleTool(description, schema, lambda args: read(args.get(key, default)))


def clause_context(doc, clause):
    # Return surrounding original text even if the parser could only extract one cap.
    lines = doc["extracted_text"].splitlines()
    if not clause:
        return {"document": doc["original_name"], "excerpt": "\n".join(lines[:5])[:800]}
    pos = clause["line"] - 1
    return {"document": doc["original_name"], "clause": cited_clause(clause),
            "before": lines[pos-1][-300:] if pos > 0 else "", "after": lines[pos+1][:300] if pos+1 < len(lines) else ""}


def cited_clause(clause):
    if not clause:
        return None
    return {key: clause[key] for key in ("source_name", "source_ref", "quote", "amount")}


def confirmation_evidence(adjustment, prior):
    """Keep what the student actually confirmed separate from arithmetic validation."""
    saved = prior.get("adjustment") if isinstance(prior, dict) else None
    submitted = adjustment if adjustment is not None else saved
    source = "先前保存的学生确认回执" if saved is not None and submitted == saved else "本次预算调整表"
    confirmed = isinstance(submitted, dict) and submitted.get("confirmed") is True
    if submitted is None:
        statement = "未收到学生确认的调整科目、原金额和新金额。"
    else:
        fields = submitted if isinstance(submitted, dict) else {}
        def amount(key):
            value = fields.get(key)
            if value is None or value == "":
                return "未填写"
            raw = str(value).strip()
            return raw if raw.endswith("元") else raw + "元"

        action = "学生已确认" if confirmed else "学生尚未确认"
        statement = (f"{action}这项调整。科目：{fields.get('item') or '未填写'}，"
                     f"原金额：{amount('old_amount')}，新金额：{amount('new_amount')}。")
    return {"source": source, "confirmed": confirmed, "statement": statement, "input": submitted}


def plan_amendment(previous, current, sections, scope, adjustment, *, model=None, project_id="", prior=None):
    notice = domain.compare_notices(previous, current, scope=scope)
    interview = domain.interview_budget(notice, sections, adjustment, prior=prior)
    candidates = domain.propose_edits(notice, interview, sections)
    original = domain.verify_draft(previous, current, sections, adjustment, scope=scope, original_sections=sections, prior=prior)
    result = {"notice": notice, "interview": interview, "patches": [], "verification": original,
              "proposed_verification": None, "trace": [], "status": interview["status"]}
    if len(candidates) > 512:
        result["status"] = "needs_review"
        result["interview"] = {**interview, "status": "needs_review",
                               "reason": "候选改动超过单次上限，请缩小草稿范围后复核。"}
        return result
    if model is None:
        result["trace"] = [
            {"role": role, "status": "rules", "tools": [], "model_calls": 0}
            for role in ROLE_ORDER
        ]
        if candidates:
            result["proposed_verification"] = domain.verify_draft(
                previous, current, domain.preview_edits(sections, candidates), adjustment, scope=scope,
                original_sections=sections, prior=prior)
            if result["proposed_verification"]["status"] == "needs_review":
                result["status"] = "needs_review"
            else:
                result["patches"] = candidates
        # A rules-only preview never claims an agent ran.
        return result

    model_call = bind_model(model, project_id)
    result["model"] = model.model

    def decide(role, context, tools, handles=None, *, read_options=()):
        # Short handles exist only for the current role invocation. Stable source
        # IDs cross the workflow boundary only after this model's evidence check.
        handles = handles or {}
        context = {**context, "default_tool": next(iter(tools)), "candidate_ids": list(handles),
                   "evidence_plans": [list(option) for option in read_options] or [[next(iter(tools))]],
                   "outcomes": ["continue", "review"]}
        record = run_role(role, context, tools, model_call=model_call)
        record["tools"] = [entry["name"] for entry in record["tool_calls"] if entry["status"] == "completed"]
        choice = record.get("decision") or {}
        if choice:
            choice = {**choice, "selected_ids": [handles[handle] for handle in choice["selected_ids"]]}
            record["decision"] = choice
        read_complete = not read_options or any(set(option) <= set(record["tools"]) for option in read_options)
        permitted = choice.get("outcome") == "continue" and read_complete
        if not permitted:
            if choice.get("outcome") == "continue":
                record["reason"] = "缺少该角色需要核对的证据。"
            record["status"] = "needs_review"
            result["status"] = "needs_review"
        record["outcome"] = choice.get("outcome")
        result["trace"].append(record)
        return choice if permitted else None

    def finish():
        visited = {entry["role"] for entry in result["trace"]}
        for role in ROLE_ORDER:
            if role not in visited:
                result["trace"].append({"role": role, "status": "skipped", "tools": [], "model_calls": 0})
        return result

    versions = (("previous", "旧版通知", previous), ("current", "修订版通知", current))
    source_versions = {key: {"version": label, "source_id": doc["id"]} for key, label, doc in versions}
    amounts = []
    for key, label, _doc in versions:
        clause = notice[key]
        amount = f"{clause['amount']}元" if clause else "未定位到唯一明确的资助上限"
        amounts.append(f"{label}所载上限：{amount}")
    comparison = "；".join(amounts) + "。"

    def notice_scope():
        headings = [{**source_versions[key], "name": doc["original_name"],
                     "excerpt": "\n".join(doc["extracted_text"].splitlines()[:4])[:500]}
                    for key, _, doc in versions]
        return {"scope": scope, "headings": headings}

    def notices_in_context():
        passages = {key: {**source_versions[key], **clause_context(doc, notice[key])} for key, _, doc in versions}
        return {"version_comparison": comparison, **passages}

    def notice_evidence():
        clauses = {key: {**source_versions[key], **(cited_clause(notice[key]) or {})} for key, _, _ in versions}
        return {**notice_scope(), "version_comparison": comparison, **clauses,
                "status": notice["status"], "reason": notice["reason"]}

    notice_tool = read_tool("比对所选旧版及新版通知的适用范围、资助条款、出处和金额。", notice_evidence)
    accepted = decide(
        "notice", {"task": "查阅项目范围及修订前后的两份原文。",
                   "decision_rule": "分别核对每个版本的适用范围和条款。旧版供追溯，修订版是本次待核对的依据。说明依据或疑问。"},
        {"compare_notice_clauses": notice_tool,
         "read_notice_scope": read_tool("查看项目学校、年度、赛道及两版通知原始标题。", notice_scope),
         "read_cap_passages": read_tool("查看原始资助条款原句与前后行，用于分辨限定词或例外。", notices_in_context)},
        read_options=(("compare_notice_clauses",), ("read_notice_scope", "read_cap_passages")))
    if not accepted:
        return finish()
    if notice["status"] == "needs_review":
        result["trace"][-1].update(status="needs_review", reason=notice["reason"])
        result["status"] = "needs_review"
        return finish()

    confirmation = confirmation_evidence(adjustment, prior)
    submitted_item = (confirmation["input"] or {}).get("item") if isinstance(confirmation["input"], dict) else None

    def budget_lines(section=None):
        labels = ["申请", "资助", "总成本", "差旅费", "材料费", "设备费", "劳务费", "印刷费", "预算科目"]
        if isinstance(submitted_item, str) and submitted_item:
            labels.append(submitted_item)
        excerpts = []
        item_excerpt = None
        limited = False
        for section_id, text in sections.items():
            if section is not None and section_id != section:
                continue
            for line in re.split(r"(?<=[。；;！？])|\n", text):
                found = [line.find(label) for label in labels if label in line]
                if not found:
                    continue
                item_at = line.find(submitted_item) if isinstance(submitted_item, str) and submitted_item else -1
                # Keep the confirmed item's original wording even if many generic
                # amounts appear earlier in the scope or in the same long line.
                pos = item_at if item_at >= 0 else min(found)
                start = max(0, pos - 70)
                entry = {"section": section_id, "quote": line[start:start+400].strip()}
                if item_at >= 0 and item_excerpt is None:
                    item_excerpt = entry
                if len(excerpts) < 16:
                    excerpts.append(entry)
                else:
                    limited = True
        if item_excerpt and item_excerpt not in excerpts:
            excerpts[-1] = item_excerpt
        evidence = {"excerpts": excerpts}
        if limited:
            evidence["limited"] = True
        if not excerpts:
            evidence["excerpt_note"] = "在本次查阅的章节中，没有定位到申请金额或经费科目的原句。"
        elif submitted_item and item_excerpt is None:
            evidence["excerpt_note"] = f"在本次查阅的章节中，没有找到含有「{submitted_item}」的原句。"
        return evidence

    def funding_gap():
        return {**{k: interview[k] for k in ("requested_amount", "cap", "shortfall", "revised_amount", "status")},
                "confirmed_adjustment": interview["adjustment"], "student_confirmation": confirmation}

    def budget_evidence():
        return {"budget": interview, "student_confirmation": confirmation, **budget_lines()}

    interview_tool = read_tool("核对申请原句、差额、学生填写的调整及其确认记录。", budget_evidence)
    accepted = decide(
        "interview", {"task": "查阅学生确认记录、预算金额和草稿原句。",
                      "decision_rule": "核对学生是否确认、科目原金额是否与原文相符、调整后申请额是否满足上限。需要补充时具体说明缺少的事实。"},
        {"inspect_budget_gap": interview_tool,
         "calculate_funding_gap": read_tool("读取申请金额与上限之差、调整表和学生的确认记录。", funding_gap),
         "find_budget_lines": read_choice("按章节查看申请额和科目原句；省略章节则查阅各章。",
                                          "section", sections, budget_lines)},
        read_options=(("inspect_budget_gap",), ("calculate_funding_gap", "find_budget_lines")))
    if not accepted:
        record = result["trace"][-1]
        if record["outcome"] == "review" and interview["shortfall"] and record["tools"]:
            result["interview"] = {
                **interview, "status": "needs_confirmation", "allow_followup": True,
                "reason": record["reason"] or "访谈 Agent 需要进一步核对这项调整。",
                "question": interview["question"] or "请核对草稿中的科目和金额，再确认要调整的原金额和新金额。",
            }
            result["status"] = "needs_confirmation"
        return finish()
    if interview["status"] != "ready":
        return finish()

    model_patches = {}
    handles = {}
    for index, patch in enumerate(candidates, start=1):
        handle = f"P{index}"
        handles[handle] = patch["id"]
        model_patches[handle] = {"id": handle, **{k: patch[k] for k in ("section", "quote", "before", "after")}}
    by_id = {patch["id"]: patch for patch in candidates}

    def candidate_rows():
        return {"confirmed_adjustment": interview["adjustment"], "requested_before": interview["requested_amount"],
                "requested_after": interview["revised_amount"], "notice_clause": cited_clause(notice["current"]),
                "candidates": list(model_patches.values())}

    def read_patch_window(handle):
        patch = by_id[handles[handle]]
        text = sections[patch["section"]]
        start = max(0, patch["start"] - 160)
        end = min(len(text), patch["end"] + 160)
        return {"candidate": model_patches[handle], "chapter_excerpt": text[start:end], "excerpt_start": start,
                "confirmed_adjustment": interview["adjustment"], "requested_after": interview["revised_amount"],
                "current_cap": cited_clause(notice["current"])}

    writer = decide(
        "writer", {"task": "选择可交学生确认的改动。先用 read_local_edits。chapter_index 与 candidate_ids 同序。",
                   "decision_rule": "逐项核对原句、资助条款和学生确认。每个依据充分的改动都把其 P 编号放入 selected_ids，选 continue。全部缺少依据则 review。保留句中的项目总成本。",
                   "chapter_index": [p["section"] for p in candidates]},
        {"read_local_edits": read_tool("读取全部候选原句、改前改后金额和确认依据。", candidate_rows),
         "inspect_edit_context": read_choice("按 P 编号读取该处改动的原始上下文及确认依据。",
                                             "patch_id", handles, read_patch_window, default=next(iter(handles), None))},
        handles, read_options=(("read_local_edits",), ("inspect_edit_context",)))
    if not writer:
        return finish()
    selected = set(writer["selected_ids"])
    if not selected:
        result["trace"][-1].update(status="needs_review", reason="写作 Agent 没有选中任何有依据的改动。")
        result["status"] = "needs_review"
        return finish()

    patches = [p for p in candidates if p["id"] in selected]
    proposed = domain.preview_edits(sections, patches)
    verified = domain.verify_draft(previous, current, proposed, adjustment, scope=scope, original_sections=sections, prior=prior)
    result["proposed_verification"] = verified

    finding_ids = {f"F{index}": f["id"] for index, f in enumerate(verified["findings"], start=1)}
    findings = [{**finding, "id": handle} for handle, finding in zip(finding_ids, verified["findings"])]

    def read_proposed_sections():
        # Inspect the amended text itself, including adjacent language that distinguishes
        # total project cost from the amount of funding requested.
        snippets = []
        offsets = {}
        for patch in sorted(patches, key=lambda p: (p["section"], p["start"])):
            sid = patch["section"]
            target = patch["start"] + offsets.get(sid, 0)
            snippets.append({"section": sid, "quote": proposed[sid][max(0, target - 100):target + len(patch["after"]) + 100]})
            offsets[sid] = offsets.get(sid, 0) + len(patch["after"]) - len(patch["before"])
        return {"excerpts": snippets, "confirmed_adjustment": adjustment, "independent_checks": {**verified, "findings": findings}}

    def combined_evidence():
        return {"notice": notice_evidence(), "draft": read_proposed_sections()}

    verifier = decide("verifier", {"task": "先用 read_verification_packet 同时读通知与改后章节。",
                                    "decision_rule": "先核对原文，再决定。依据不清或 needs_review 选 review。有依据且可交学生核对选 continue。把仍成立的问题 F 编号放入 selected_ids，无问题填空数组。"},
                      {"read_verification_packet": read_tool("同时读取通知依据、草稿原句、确认的调整及复算结果。", combined_evidence),
                       "read_notice_evidence": notice_tool, "read_draft_evidence": read_tool("看改稿后的章节片段、学生确认和独立核算结果。", read_proposed_sections)},
                      finding_ids,
                      read_options=(("read_verification_packet",), ("read_notice_evidence", "read_draft_evidence")))
    record = result["trace"][-1]
    verified["model_flagged_ids"] = (record.get("decision") or {}).get("selected_ids", [])
    if verified["status"] == "needs_review":
        result["status"] = record["status"] = "needs_review"
        record["reason"] = verified["reason"]
    elif verifier:
        result["patches"] = patches
        if verified["findings"]:
            result["status"] = "ready_with_findings"
    return finish()
