"""Four bounded roles for an amendment; the model cannot execute writes."""
from __future__ import annotations

import re

from . import amendment_agents as domain
from .amendment_model import RoleTool, bind_model, run_role

ROLE_ORDER = ("notice", "interview", "writer", "verifier")
NO_ARGUMENTS = {"type": "object", "properties": {}, "additionalProperties": False}


def read_tool(description, read):
    return RoleTool(description, NO_ARGUMENTS, lambda _: read())


def read_choice(description, key, options, read):
    # Omitted choices use the first candidate so single-tool clients can inspect one item.
    choices = {key: {"type": "string", "enum": list(options)}} if options else {}
    schema = {"type": "object", "properties": choices, "additionalProperties": False}
    return RoleTool(description, schema, lambda args: read(args.get(key, next(iter(options), None))))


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

    def notice_scope():
        # Include source headings so the notice agent can check applicability independently.
        headings = [{"name": doc["original_name"], "excerpt": "\n".join(doc["extracted_text"].splitlines()[:4])[:500]}
                    for doc in (previous, current)]
        return {"scope": scope, "headings": headings}

    def notices_in_context():
        return {"previous": clause_context(previous, notice["previous"]), "current": clause_context(current, notice["current"])}

    def notice_evidence():
        return {**notice_scope(), "previous": cited_clause(notice["previous"]), "current": cited_clause(notice["current"]),
                "status": notice["status"], "reason": notice["reason"]}

    notice_tool = read_tool("比对所选旧版及新版通知的适用范围、资助条款、出处和金额。", notice_evidence)
    accepted = decide(
        "notice", {"task": "核对两版资助上限。先用 compare_notice_clauses。",
                   "decision_rule": "两份原文都适用且金额明确可 continue。状态 needs_review、范围或金额不明选 review。selected_ids 填空数组。"},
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

    def budget_lines(section=None):
        labels = ["申请", "资助", "总成本", "差旅费", "材料费", "设备费", "劳务费", "印刷费", "预算科目"]
        if adjustment and adjustment.get("item"):
            labels.append(adjustment["item"])
        excerpts = []
        for section_id, text in sections.items():
            if section is not None and section_id != section:
                continue
            for line in re.split(r"(?<=[。；;！？])|\n", text):
                found = [line.find(label) for label in labels if label in line]
                if found:
                    start = max(0, min(found) - 70)
                    excerpts.append({"section": section_id, "quote": line[start:start+400].strip()})
                if len(excerpts) == 16:
                    return {"excerpts": excerpts, "limited": True}
        return {"excerpts": excerpts}

    def budget_evidence():
        return {"budget": interview, **budget_lines()}

    interview_tool = read_tool("核对申请原句、差额、学生确认的科目及预算调整。", budget_evidence)
    accepted = decide(
        "interview", {"task": "核对学生调整。先用 inspect_budget_gap。",
                      "decision_rule": "有超额但缺少学生确认，选 review 并写出要问的问题。确认科目、金额和原稿均一致并且调整足够，选 continue。无需调整可 continue。selected_ids 填空数组。"},
        {"inspect_budget_gap": interview_tool,
         "calculate_funding_gap": read_tool("从申请金额、有效上限和确认调整计算差额，返回数值及确认状态。", lambda: {
             **{k: interview[k] for k in ("requested_amount", "cap", "shortfall", "revised_amount", "status")},
             "confirmed_adjustment": interview["adjustment"]}),
         "find_budget_lines": read_choice("按章节查看原文中的申请额、总成本和指定科目，可省略章节。",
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
                                             "patch_id", handles, read_patch_window)},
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
