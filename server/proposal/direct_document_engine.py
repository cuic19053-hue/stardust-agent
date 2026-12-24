"""Stateless operations mounted behind the direct engine authentication middleware."""
import base64
import binascii
import re
import tempfile
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .documents import MAX_REVIEW_CHARS, MAX_UPLOAD_BYTES, extract_file
from .private_embeddings import CloudPrivateEmbedder, private_embedding_consent, private_embedding_project
from .retrieval import ProjectRetriever

router = APIRouter(prefix="/internal/direct")


class ExtractInput(BaseModel):
    original_name: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(max_length=4 * ((MAX_UPLOAD_BYTES + 2) // 3))
    kind: Literal["source", "template", "official", "photo"]


@router.post("/document-extract")
def extract(payload: ExtractInput):
    try:
        data = base64.b64decode(payload.content_base64, validate=True)
    except (ValueError, binascii.Error):
        raise HTTPException(422, "文件编码无效") from None
    return _extract(payload.original_name, payload.kind, data)


def _extract(name, kind, data):
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "单个文件最大支持 50 MB。")
    if kind == "photo":
        return {"text": "", "status": "ready", "warning": "云端版保留照片原图，暂不对照片执行 OCR。",
                "low_confidence_count": 0}
    try:
        result = extract_file(name, data)
    except ValueError as exc:
        return {"text": "", "status": "error", "warning": str(exc), "low_confidence_count": 0}
    except Exception:
        return {"text": "", "status": "error", "warning": "文字识别失败，请核对文件格式后重试。",
                "low_confidence_count": 0}
    return {"text": result.text, "status": result.status, "warning": result.warning,
            "low_confidence_count": result.low_confidence_count}


class OfficialPreviewInput(BaseModel):
    url: str = Field(min_length=12, max_length=2000)


@router.post("/document-official-preview")
def official_preview(payload: OfficialPreviewInput):
    from .tools import ProposalTools

    result = ProposalTools(None).fetch_official_notice(payload.url)
    if result.get("error"):
        raise HTTPException(422, result["error"])
    return result


class IndexInput(BaseModel):
    project_id: str = Field(pattern="^[a-f0-9]{32}$")
    text: str = Field(min_length=1, max_length=MAX_REVIEW_CHARS)
    allow_private_embeddings: bool = False


@router.post("/document-index")
def index(payload: IndexInput):
    consent = private_embedding_consent.set(payload.allow_private_embeddings)
    project = private_embedding_project.set(payload.project_id)
    try:
        retriever = ProjectRetriever(None, CloudPrivateEmbedder())
        rows, mode = retriever.prepare_document_index(payload.project_id, payload.text)
        chunks = []
        for row in rows:
            chunk = {"content": row["content"], "source_ref": row["source_ref"]}
            if row["embedding_revision"] and len(row["embedding"]) == 1024:
                chunk.update(embedding=row["embedding"], embedding_model=row["embedding_model"],
                             embedding_revision=row["embedding_revision"])
            chunks.append(chunk)
        return {"chunks": chunks, "index_mode": mode}
    finally:
        private_embedding_project.reset(project)
        private_embedding_consent.reset(consent)


class StoredInput(BaseModel):
    original_name: str = Field(min_length=1, max_length=255)
    kind: Literal["source", "template", "official", "photo"]
    project_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    document_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    storage_path: str = Field(max_length=200)


def stored_document_router(get_store):
    stored = APIRouter(prefix="/internal/direct")

    @stored.post("/document-extract-stored")
    def extract_stored(payload: StoredInput):
        from .direct_material_engine import _download
        store = get_store()
        prefix = f"{store._identity()['user_id']}/{payload.project_id}/{payload.document_id}."
        if (not payload.storage_path.startswith(prefix)
                or not re.fullmatch(r"txt|md|pdf|docx|jpg|jpeg|png|webp", payload.storage_path[len(prefix):])):
            raise HTTPException(403, "材料归属无效")
        if payload.kind == "photo":
            return _extract(payload.original_name, payload.kind, b"")
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder) / "source"
            try:
                _download(store, payload.storage_path, dest, MAX_UPLOAD_BYTES)
            except ValueError:
                raise HTTPException(413, "单个文件最大支持 50 MB。") from None
            return _extract(payload.original_name, payload.kind, dest.read_bytes())

    return stored
