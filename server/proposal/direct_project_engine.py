"""Pure proposal calculations on the owner-scoped snapshot supplied by Spring."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import fact_updates
from . import student_intake_workbench as intake
from .amendment_api import ApplySelection, prepare_amendment
from .materials import MaterialConflict
from .outline_fallback import recommended_outline

router = APIRouter(prefix="/internal/direct")


class ProjectSnapshot(BaseModel):
    project: dict


class IntakeSnapshot(ProjectSnapshot):
    messages: list[dict] = Field(max_length=intake.MAX_MESSAGES + 1)
    selection: intake.IntakeConfirmation


class AmendmentSnapshot(ProjectSnapshot):
    documents: list[dict] = Field(max_length=2)
    selection: ApplySelection


class Confirmation(ProjectSnapshot):
    token: str = Field(pattern="^[0-9a-f]{64}$")


class Figure(BaseModel):
    nodes: list[str] = Field(min_length=2, max_length=12)


@router.post("/project-render-diagram")
def render_figure(body: Figure):
    import base64
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from utils.figgen import render_flowchart

    if any(not node.strip() or len(node) > 80 for node in body.nodes):
        raise HTTPException(422, "流程节点无效。")
    with TemporaryDirectory() as folder:
        path = Path(folder) / "flow.png"
        rendered = render_flowchart(body.nodes, out_path=str(path))
        return {"png": base64.b64encode(path.read_bytes()).decode("ascii") if rendered else ""}


class SnapshotRows:
    def __init__(self, project_id, *, messages=(), documents=()):
        self.project_id = project_id
        self._messages = messages
        self._documents = {doc["id"]: doc for doc in documents}

    def messages(self, project_id, limit):
        return self._messages[-limit:] if self.project_id == project_id else []

    def get_document(self, document_id, download=False):
        return self._documents.get(document_id)


@router.post("/project-recommend-outline")
def outline(body: ProjectSnapshot):
    items, notice = recommended_outline(body.project)
    return {"outline": items, "warning": notice, "confirmed": False}


@router.post("/project-check-intake")
def check_intake(body: IntakeSnapshot):
    project_id = body.project["id"]
    rows = SnapshotRows(project_id, messages=body.messages)
    try:
        record, changed = intake.confirmed_record(body.project, body.selection, *intake.read_sources(rows, project_id))
    except MaterialConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return {"record": record, "changed": changed}


@router.post("/project-preview-fact-update")
def preview_fact_update(body: ProjectSnapshot):
    plan, _ = fact_updates.build_plan(body.project)
    return {"plan": plan}


@router.post("/project-check-fact-update")
def check_fact_update(body: Confirmation):
    try:
        receipt, fields = fact_updates.confirmed_plan(body.project, body.token)
    except MaterialConflict as exc:
        raise HTTPException(409, str(exc)) from None
    return {"receipt": receipt, "fields": fields}


@router.post("/project-check-amendment")
def check_amendment(body: AmendmentSnapshot):
    rows = SnapshotRows(body.project["id"], documents=body.documents)
    try:
        versions, sections, receipt, verification = prepare_amendment(rows, body.project, body.selection)
    except MaterialConflict as exc:
        raise HTTPException(409, str(exc)) from None
    return {"document_versions": versions, "sections": sections, "receipt": receipt, "verification": verification}
