"""Read-only material context and Word checks for the authenticated internal engine."""
from __future__ import annotations

import hashlib
import re
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import ValidationError

from .exporter import (
    _grant_income_omitted, ensure_grant_income_artifact_safe, ensure_grant_income_export_safe,
    export_snapshot_fingerprint,
)
from .material_figures import FigureSpec
from .material_jobs import section_admission_hints, snapshot_skill
from .materials import digest, requirements, sources
from .model_config_security import encrypt_config


def _privacy_project(project):
    # Historical catalogue IDs may contain upper case or underscores.
    from .skills import normalize_skill_id
    state = project["state"]
    return {**project, "state": {**state, "skill_id": normalize_skill_id(state.get("skill_id", "innovation-research"))}}


def _copy_bounded(chunks, path, limit):
    total = 0
    with path.open("wb") as out:
        for chunk in chunks:
            total += len(chunk)
            if total > limit:
                raise ValueError("文件超出检查大小限制")
            out.write(chunk)
    return total


def _download(store, key, destination, limit):
    url = f"{store.project_url}/storage/v1/object/{store.bucket}/{quote(key, safe='/')}"
    try:
        with httpx.stream("GET", url, headers=store._headers({"Accept-Encoding": "identity"}),
                          timeout=45, follow_redirects=False) as response:
            if response.status_code != 200:
                raise HTTPException(503, "材料存储暂不可用")
            _copy_bounded(response.iter_raw(32768), destination, limit)
    except httpx.HTTPError:
        raise HTTPException(503, "材料存储暂不可用") from None


class _Frozen:
    """Expose only the frozen inputs used by the Word privacy checks."""
    def __init__(self, source, store, folder=None):
        self.source = source
        self.store = store
        self.folder = folder

    def messages(self, _pid, limit=200):
        return self.source["messages"][-limit:]

    def list_documents(self, _pid):
        return [{k: v for k, v in d.items() if k != "stored_path"} for d in self.source["documents"]]

    def get_document(self, identifier):
        pid = self.source["project"]["id"]
        document = next((d for d in self.list_documents(pid) if d["id"] == identifier), None)
        owner = self.store._identity()["user_id"]
        path = f"{owner}/{pid}/{identifier}.docx"
        if (not document or not re.fullmatch(r"[0-9a-f]{32}", identifier)
                or document.get("storage_path") != path or not self.folder):
            raise ValueError("无法检查学校模板")
        target = Path(self.folder) / "template.docx"
        _download(self.store, path, target, 50_000_000)
        return {**document, "stored_path": str(target)}


def _retrieval(project, kind, target, get_retriever):
    from .private_embeddings import private_embedding_consent, private_embedding_project
    from .retrieval import diagram_material_query, outline_material_query, plan_diagram_title, section_material_query

    if kind == "outline":
        query = outline_material_query(project)
    elif kind == "section":
        query = section_material_query(project, target)
    elif kind == "plan":
        query = diagram_material_query(plan_diagram_title(project))
    else:
        return None
    consent = private_embedding_consent.set(True)
    scope = private_embedding_project.set(project["id"])
    try:
        found = get_retriever().search(project["id"], query, top_k=7 if kind == "section" else 5)
    finally:
        private_embedding_consent.reset(consent)
        private_embedding_project.reset(scope)
    if found.get("retrieval_mode") == "hybrid":
        return {"query": query, "result": {**found, "results": [h for h in found["results"] if h.get("chunk_id")]}}


def material_engine_router(get_store, validate_config, get_retriever):
    router = APIRouter(prefix="/internal/direct")

    @router.post("/material-context")
    def context(body: dict):
        snapshot = body["source"]
        project = snapshot["project"]
        kind, target = body["kind"], body["target"]
        out = {"input_snapshot": digest(sources(project)),
               "conflicting_requirements": any(c["status"] == "needs_confirmation" for c in requirements(project)["conflicts"])}
        if kind == "export":
            with tempfile.TemporaryDirectory() as folder:
                frozen = _Frozen(snapshot, get_store(), folder)
                try:
                    ensure_grant_income_export_safe(frozen, _privacy_project(project), frozen.list_documents(project["id"]))
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from None
        if kind == "figure":
            try:
                plan = next(p for p in project["state"]["_material_plans"] if p["id"] == target)
                out["spec"] = {**FigureSpec.model_validate(plan).model_dump(), "text_confirmed": False}
            except (StopIteration, KeyError, ValidationError):
                raise HTTPException(422, "图表计划无效") from None
        config = None
        if body.get("config") is not None:
            if out["conflicting_requirements"]:
                return out
            try:
                config = validate_config(body["config"])
            except ValidationError:
                raise HTTPException(422, "模型配置格式不正确") from None
            if config["provider"] == "openai_compatible":
                try:
                    out["config_ciphertext"] = encrypt_config(get_store()._identity()["user_id"], config)
                except RuntimeError:
                    raise HTTPException(503, "模型配置加密暂不可用") from None
            elif config["provider"] != "preset":
                raise HTTPException(422, "云端任务需要平台模型或自定义 API")
        if body.get("private_retrieval"):
            found = _retrieval(project, kind, target, get_retriever)
            if found:
                snapshot["private_retrieval"] = out["private_retrieval"] = found
        if config and config["provider"] == "preset" and kind == "section":
            out.update(section_admission_hints(snapshot_skill(snapshot), snapshot, target))
        return out

    @router.post("/material-export-check")
    def export_check(body: dict):
        live, submitted = body["live"], body["submitted"]
        project = live["project"]
        pid = project["id"]
        store = get_store()
        current = (not body.get("current") or
                   export_snapshot_fingerprint(**live) == export_snapshot_fingerprint(**submitted))
        frozen = _Frozen(live, store)
        privacy_project = _privacy_project(project)
        omitted = _grant_income_omitted(frozen, privacy_project, frozen.list_documents(pid))
        response = {"current": current, "omitted": omitted}
        if not current or not omitted:
            return response
        from .chat_context import scholarship_student_facts
        facts, _ = scholarship_student_facts(submitted["messages"], "", submitted["documents"],
                                            include_family_income=True, project_id=pid)
        if not facts.get("不写家庭收入"):
            raise HTTPException(409, "收入使用偏好已变化，请按当前要求重新导出。")
        job_id = body["job_id"]
        if not re.fullmatch(r"[a-f0-9]{32}", job_id) or not re.fullmatch(r"[a-f0-9]{32}", pid):
            raise HTTPException(404, "文件不存在")
        path = f"{store._identity()['user_id']}/{pid}/_material/{job_id}.zip"
        try:
            with tempfile.TemporaryDirectory() as folder:
                bundle = Path(folder) / "bundle.zip"
                word = Path(folder) / "proposal.docx"
                _download(store, path, bundle, 100_000_000)
                with zipfile.ZipFile(bundle) as archive:
                    item = archive.getinfo("proposal.docx")
                    if len(archive.infolist()) > 170 or item.file_size > 150_000_000:
                        raise ValueError()
                    with archive.open(item) as entry:
                        actual = _copy_bounded(iter(lambda: entry.read(32768), b""), word, item.file_size)
                    if actual != item.file_size:
                        raise ValueError()
                ensure_grant_income_artifact_safe(frozen, privacy_project, word)
                with word.open("rb") as verified:
                    response["word_sha256"] = hashlib.file_digest(verified, "sha256").hexdigest()
        except (ValueError, zipfile.BadZipFile, KeyError, OSError):
            raise HTTPException(409, "无法确认导出文件符合当前收入使用偏好，请重新导出。") from None
        return response

    return router
