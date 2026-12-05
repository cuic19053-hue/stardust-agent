"""Document analysis on snapshots already scoped to a user by Spring."""
from fastapi import APIRouter
from pydantic import BaseModel, Field

from .material_figures import FigureSpec
from . import chat_drafts

router = APIRouter(prefix="/internal/direct")


class Figures(BaseModel):
    items: list[FigureSpec] = Field(max_length=30)


@router.post("/figure-specs")
def figure_specs(body: Figures):
    return [item.model_dump() for item in body.items]

class DraftSnapshot(BaseModel):
    project: dict
    documents: list[dict]
    messages: list[dict] = Field(max_length=200)
    selection: chat_drafts.DraftConfirmation | None = None


def draft_engine_router(get_store):
    analysis = APIRouter(prefix="/internal/direct")

    @analysis.post("/draft-analysis")
    def analyze(body: DraftSnapshot):
        # Retrieval can consult the same official public corpus as the legacy UI.
        store = get_store()
        if body.selection is None:
            return chat_drafts.review(store, body.project, originals=body.documents, messages=body.messages)
        fields, backups, checks = chat_drafts.confirmed_draft(
            store, body.project, body.documents, body.messages, body.selection)
        return {"fields": fields, "backups": [sid for sid, _ in backups], "checks": checks}

    return analysis
