"""Project-scoped, read-only planning followed by an explicit, atomic amendment."""
from typing import Annotated, Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, create_model

from . import amendment_agents as roles
from .agent import ModelUnavailable
from .amendment_runtime import plan_amendment
from .materials import MaterialConflict
from .review_runs import digest
from .sections import MAX_MANUAL_SECTION_LENGTH, visible_section_text


DocumentId = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")]
Amount = Annotated[str, Field(min_length=1, max_length=32)] | Annotated[
    float, Field(strict=True, ge=0, le=10**12, allow_inf_nan=False)
]


class StudentAdjustment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item: str = Field(min_length=1, max_length=80)
    old_amount: Amount
    new_amount: Amount
    confirmed: Literal[True]


class SourceSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    previous_document_id: DocumentId
    current_document_id: DocumentId
    adjustment: StudentAdjustment | None = None


class ApplySelection(SourceSelection):
    revision: int = Field(ge=0)
    snapshot: str = Field(pattern=r"^[a-f0-9]{64}$")
    selected_ids: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(min_length=1, max_length=512)
    offered_ids: list[Annotated[str, Field(min_length=1, max_length=100)]] | None = Field(default=None, max_length=512)


def approval_basis(documents, sections, scope):
    return digest([[(doc["id"], doc["review_revision"]) for doc in documents], sections, scope])


def load_sources(store, project, selection):
    if (project.get("state") or {}).get("skill_id", "innovation-research") != "innovation-research":
        raise HTTPException(422, "通知变更协作目前仅支持大创创新训练项目。")
    if selection.previous_document_id == selection.current_document_id:
        raise HTTPException(422, "请选择不同的旧通知和新通知。")

    documents = []
    for doc_id in (selection.previous_document_id, selection.current_document_id):
        document = store.get_document(doc_id, download=False)
        if not document or document.get("project_id") != project["id"]:
            raise HTTPException(404, "所选通知不属于当前项目或已移除。")
        if (not document.get("confirmed") or document.get("confirmation_origin") != "user"
                or document.get("kind") != "official" or document.get("extraction_status") != "ready"
                or not (document.get("extracted_text") or "").strip()):
            raise HTTPException(422, "请在当前项目的资料区按「学校通知（待核验）」上传，并核对确认两份通知的正文。")
        documents.append({k: document[k] for k in ("id", "original_name", "extracted_text", "review_revision")})

    sections = visible_section_text(project)
    other_funding = {entry["id"] for entry in project.get("outline") or []
                     if roles.funding_heading(entry.get("title", "")) == "external"}
    sections = {key: value for key, value in sections.items() if key not in other_funding}
    if sum(len(doc["extracted_text"]) for doc in documents) + sum(map(len, sections.values())) > 1_000_000:
        raise HTTPException(422, "项目资料太长，请缩小本次通知或草稿的范围。")
    facts = (project.get("state") or {}).get("confirmed_facts") or {}
    scope = {"school": project.get("school", ""), "year": facts.get("application_year", ""),
             "track": "创新训练"}
    revision = project.get("material_revision", 0)
    receipts = (project.get("state") or {}).get("notice_amendments") or []
    last = receipts[-1] if isinstance(receipts, list) and receipts and isinstance(receipts[-1], dict) else {}
    prior = None
    if last.get("after_fingerprint") == approval_basis(documents, sections, scope):
        prior = {k: last.get(k) for k in ("adjustment", "requested_amount", "revised_amount")}
    adjustment = selection.adjustment.model_dump() if selection.adjustment else (prior or {}).get("adjustment")
    token = digest(["amendment-v1", project["id"], revision, documents, sections, scope, adjustment])
    return documents, sections, scope, adjustment, revision, token, prior


def prepare_amendment(store, project, payload):
    if payload.revision != project.get("material_revision", 0):
        raise MaterialConflict("项目已修改，请重新预览通知变更。")
    try:
        docs, sections, scope, adjustment, revision, token, prior = load_sources(store, project, payload)
    except HTTPException as exc:
        if exc.status_code in (404, 422):
            raise MaterialConflict("所选通知或项目范围已变化，请重新预览。") from None
        raise

    notice = roles.compare_notices(*docs, scope=scope)
    interview = roles.interview_budget(notice, sections, adjustment, prior=prior)
    patches = roles.propose_edits(notice, interview, sections)
    candidate_ids = {patch["id"] for patch in patches}
    offered = sorted(payload.offered_ids if payload.offered_ids is not None else candidate_ids)
    if digest([token, offered]) != payload.snapshot:
        raise MaterialConflict("通知、项目或预览建议已变化，请重新预览。")
    selected = set(payload.selected_ids)
    if (len(selected) != len(payload.selected_ids) or not selected.issubset(offered)
            or not set(offered).issubset(candidate_ids)):
        raise HTTPException(422, "只能接受本次预览中存在的修改，每项只能选择一次。")
    updated = roles.preview_edits(sections, patches, selected)
    if any(len(value) > MAX_MANUAL_SECTION_LENGTH for key, value in updated.items() if value != sections.get(key)):
        raise HTTPException(422, "选中的改稿超出章节长度限制。")
    verification = roles.verify_draft(*docs, updated, adjustment, scope=scope, original_sections=sections, prior=prior)
    if verification["status"] == "needs_review":
        raise HTTPException(422, verification["reason"])
    receipt = {
        "base_revision": revision, "snapshot": payload.snapshot, "adjustment": interview["adjustment"],
        "sources": [
            {"document_id": doc["id"], "revision": doc["review_revision"], "name": doc["original_name"],
             "source_ref": clause["source_ref"], "quote": clause["quote"]}
            for doc, clause in zip(docs, (notice["previous"], notice["current"]))
        ],
        "after_fingerprint": approval_basis(docs, updated, scope),
        "requested_amount": interview["requested_amount"], "revised_amount": interview["revised_amount"],
        "changes": [{k: patch[k] for k in ("id", "section", "kind", "before", "after")}
                    for patch in patches if patch["id"] in selected],
    }
    return {d["id"]: d["review_revision"] for d in docs}, {**project.get("sections", {}), **updated}, receipt, verification


def register_amendment_api(app, get_store, get_project, llm_config_type, invoke_model):
    # Reuse the workbench's exact model config schema, including its validation/error redaction.
    preview_type = create_model(
        "AmendmentPreview", __base__=SourceSelection,
        mode=(Literal["rules", "agents"], "rules"), llm_config=(llm_config_type | None, None),
    )

    @app.post("/api/projects/{project_id}/amendments/preview")
    def preview_amendment(project_id: str, payload: preview_type, request: Request):
        project = get_project(project_id)
        docs, sections, scope, adjustment, revision, token, prior = load_sources(get_store(), project, payload)
        params = (docs[0], docs[1], sections, scope, adjustment)
        if payload.mode == "agents":
            if payload.llm_config is None:
                raise HTTPException(422, "请明确选择本次协作使用的模型后再运行。")
            try:
                report = invoke_model(payload.llm_config, request, "amendment", project_id,
                                      lambda model: plan_amendment(*params, model=model, project_id=project_id, prior=prior))
            except ModelUnavailable:
                raise HTTPException(503, "协作模型暂不可用，本次未保存改稿。请检查模型配置及用量后再试。") from None
        else:
            report = plan_amendment(*params, prior=prior)
        offered = sorted(p["id"] for p in report["patches"])
        return {**report, "mode": payload.mode, "revision": revision, "snapshot": digest([token, offered]),
                "continuation": prior is not None}

    @app.post("/api/projects/{project_id}/amendments/apply")
    def apply_amendment(project_id: str, payload: ApplySelection):
        store = get_store()
        project = get_project(project_id)
        document_versions, updated, receipt, verification = prepare_amendment(store, project, payload)
        # One database transaction fences the project and both confirmed source revisions.
        saved = store.apply_amendment(
            project_id, expected_revision=payload.revision, document_versions=document_versions,
            sections=updated, receipt=receipt,
        )
        if saved is None:
            raise HTTPException(404, "项目不存在。")
        return {"material_revision": saved["material_revision"], "applied": payload.selected_ids,
                "verification": verification}
