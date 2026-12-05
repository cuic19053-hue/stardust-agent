"""Cloud admission, historical routing, and track-specific Python execution."""
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from docx import Document
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
import material_worker
from proposal import cloud_business
from proposal.material_jobs import MaterialJobs
from proposal.skills import registry
from proposal.storage import Store


@pytest.fixture
def java(monkeypatch):
    monkeypatch.setenv("STARDUST_BUSINESS_URL", "https://fixture.invalid")
    call = Mock(return_value={"id": "job"})
    monkeypatch.setattr(cloud_business, "call", call)
    return call


def test_entire_catalogue_uses_java_from_admission_to_worker_and_apply(java, monkeypatch):
    store = Mock()
    store._identity.return_value = {"access_token": "student-token"}
    queue = MaterialJobs(store)
    worker = material_worker.CloudQueue.__new__(material_worker.CloudQueue)
    worker.secret = "worker-token"
    tracks = registry.list()
    assert len(tracks) == 35
    for track in tracks:
        project = {"state": {"skill_id": track["id"]}, "owner_id": "student"}
        snapshot = {"project": project, "job_id": "job", "owner_id": "student", "base_revision": 3}
        for kind in ("section", "outline", "plan", "export", "figure"):
            java.return_value = {"id": "job"}
            assert queue.submit("project", kind, "target", snapshot, "user-click") == {"id": "job"}
            path, body = java.call_args.args
            assert (path, java.call_args.kwargs) == ("/v1/tasks/submit", {"token": "student-token"})
            assert body["kind"] == kind and body["payload"]["project"] == {"state": project["state"]}
            assert "owner_id" not in body["payload"]
        # This field is assigned by Java when the authenticated request is admitted.
        admitted = {**snapshot, "business_runtime": "spring-boot"}
        job = {"id": "job", "project_id": "project", "lease": "lease", "payload": admitted}
        reader = Mock(return_value=job)
        monkeypatch.setattr(queue, "_trusted_rpc", reader)
        java.return_value = {"id": "job", "status": "completed"}
        assert queue.call("raw", id="job", project_id="project") == {**java.return_value, "payload": admitted}
        assert java.call_args.args[0] == "/v1/tasks/result"
        queue.apply(job, {})
        assert java.call_args.args[0] == "/v1/tasks/apply"
        for action in ("heartbeat", "checkpoint", "finish"):
            worker.call(action, job)
            java.assert_called_with("/v1/worker/" + action, {"id": "job", "lease": "lease"}, token="worker-token")
    store._rest.assert_not_called()


@pytest.mark.parametrize("project", [
    None, {}, {"state": None}, {"state": []},
    *({"state": {"skill_id": value}} for value in ("invented-track", "", None, 123, [])),
])
def test_unknown_snapshot_is_rejected_before_submission_or_execution(project, java, tmp_path):
    store = Mock()
    payload = {"project": project, "job_id": "job"}
    with pytest.raises(HTTPException) as rejected:
        MaterialJobs(store).submit("project", "outline", "", payload, "click")
    assert rejected.value.status_code == 422
    java.assert_not_called()
    store._rest.assert_not_called()
    checkpoint = Mock()
    with pytest.raises(ValueError, match="赛道"):
        material_worker.execute({"payload": payload}, tmp_path, checkpoint)
    checkpoint.assert_not_called()


def test_pre_java_personal_job_keeps_its_existing_apply_route(java, monkeypatch):
    monkeypatch.setenv("MATERIAL_SUBMIT_SECRET", "x" * 32)
    store = Mock()
    queue = MaterialJobs(store)
    job = {"id": "job", "project_id": "project", "payload": {
        "project": {"state": {"skill_id": "national-scholarship"}}, "base_revision": 3}}
    store._rest.return_value = job
    assert queue.call("raw", id="job", project_id="project") == job
    queue.apply(job, {})
    assert store._rest.call_args.args[0] == "rpc/material_apply"
    java.assert_not_called()


def test_personal_worker_requests_personal_inputs_and_exports_personal_docx(tmp_path, monkeypatch):
    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "true")
    store = Store(tmp_path / "source")
    pid = store.create_project(title="奖学金申请")["id"]
    project = store.update_project(pid, state={"skill_id": "national-scholarship", "outline_confirmed": True},
                                   outline=[{"id": "method", "title": "个人学习情况"}],
                                   sections={"method": "学生手写的学习情况。"})
    job = {"kind": "section", "target": "method", "project_id": pid,
           "payload": {"project": project, "input_snapshot": "s", "business_runtime": "spring-boot"}}
    queue = Mock()
    queue.model_opener.return_value = Mock(side_effect=AssertionError("unexpected inference"))
    writing = tmp_path / "writing"
    writing.mkdir()
    result = material_worker.execute(job, writing, Mock(), queue=queue)
    assert result["requires_student_input"] and "个人情况" in result["notice"]
    assert result["content"] == project["sections"]["method"] and "missing_fields" not in result
    queue.model_opener.return_value.assert_not_called()

    exporting = tmp_path / "exporting"
    exporting.mkdir()
    monkeypatch.setattr(material_worker, "check_pages", lambda _folder, report: report)
    report = material_worker.execute({**job, "kind": "export"}, exporting, Mock(), queue=queue)["report"]
    doc = Document(exporting / "output" / report["file"])
    text = doc.element.body.xpath(".//w:t/text()")
    assert "国家奖学金（草稿）" in text and result["content"] in text
    assert {"创新训练项目申报书（草稿）", "申请经费", "指导教师"}.isdisjoint(text)


@pytest.mark.parametrize("track", registry.list(), ids=lambda track: track["id"])
def test_worker_outline_loads_the_submitted_guide(track, tmp_path, monkeypatch):
    from proposal.agent import OllamaAgent

    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "true")
    store = Store(tmp_path / "source")
    pid = store.create_project()["id"]
    project = store.update_project(pid, state={"skill_id": track["id"]})
    job = {"kind": "outline", "project_id": pid, "payload": {"project": project, "input_snapshot": "s"}}
    post = Mock(return_value={"message": {"content": '[{"id":"draft","title":"合成目录"}]'}})
    monkeypatch.setattr(OllamaAgent, "_post", post)
    result = material_worker.execute(job, tmp_path, Mock(), queue=Mock())
    post.assert_called_once()
    system, instruction = post.call_args.args[1]["messages"]
    assert f"当前项目赛道：{track['name']}（{track['id']}）" in system["content"]
    assert f"为“{track['name']}”赛道" in instruction["content"]
    assert result["outline"] == [{"id": "draft", "title": "合成目录"}]


@pytest.mark.parametrize("skill,needs_evidence", [("innovation-research", True), ("grant-application", False)])
def test_only_research_admission_needs_the_research_section_evidence_hint(skill, needs_evidence, java, monkeypatch):
    from proposal import material_jobs

    evidence = Mock(return_value=True)
    monkeypatch.setattr(material_jobs, "section_evidence_available", evidence)
    store = Mock()
    store._identity.return_value = {"access_token": "student-token"}
    payload = {"project": {"state": {"skill_id": skill}, "outline": [{"id": "intro", "title": "个人经历"}]},
               "job_id": "job", "platform": True}
    MaterialJobs(store).submit("project", "section", "intro", payload, "click")
    submission = java.call_args.args[1]
    if needs_evidence:
        evidence.assert_called_once_with(payload, "intro")
        assert submission["section_evidence"]
    else:
        evidence.assert_not_called()
        assert "section_evidence" not in submission


@pytest.mark.parametrize("skill,title,facts,messages,document_text,expected", [
    ("national-scholarship", "个人学习情况", {}, [], "", False),
    ("national-scholarship", "个人学习情况", {"major": "数学"}, [], "", True),
    ("national-scholarship", "个人学习情况", {"major": "数学"}, ["不要使用我的个人资料"], "", False),
    ("national-scholarship", "个人学习情况", {}, ["我叫张三"], "", True),
    ("grant-application", "家庭经济情况", {}, ["我是数学系学生"], "", False),
    ("grant-application", "家庭经济情况", {}, ["父母务农，家庭负担较重"], "", True),
    ("grant-application", "家庭经济情况", {"family_income": "已确认"}, ["不要写家庭收入"], "", False),
    ("grant-application", "个人经历", {}, [], "姓名：张三", True),
    ("grant-application", "个人经历", {}, ["不要使用上传材料"], "姓名：张三", False),
    ("grant-application", "个人经历", {}, ["不要使用上传材料", "可以重新使用材料"], "姓名：张三", True),
    ("class-collective", "学业表现", {}, [], "", True),
])
def test_personal_preflight_matches_the_actual_worker(
    skill, title, facts, messages, document_text, expected, tmp_path, monkeypatch, java,
):
    from proposal.agent import OllamaAgent
    from proposal.tools import ProposalTools

    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "true")
    store = Store(tmp_path / "source")
    pid = store.create_project()["id"]
    project = store.update_project(pid, state={"skill_id": skill, "outline_confirmed": True, "confirmed_facts": facts},
                                   outline=[{"id": "section", "title": title}])
    payload = {"project": project, "job_id": "job", "input_snapshot": "s", "platform": True,
               "messages": [{"role": "user", "content": text} for text in messages]}
    if document_text:
        payload["documents"] = [{"id": "a" * 32, "kind": "source", "confirmed": True,
                                 "confirmation_origin": "user", "original_name": "evidence.txt",
                                 "extracted_text": document_text}]
    cloud = Mock()
    cloud._identity.return_value = {"access_token": "student-token"}
    MaterialJobs(cloud).submit(pid, "section", "section", payload, "click")
    submission = java.call_args.args[1]
    assert submission["personal_section_needs_model"] is expected
    assert "personal_section_needs_model" not in submission["payload"]

    model = Mock(side_effect=[{"message": {"content": "合成草稿。"}}, {"message": {"content": "{}"}}])
    monkeypatch.setattr(OllamaAgent, "_post", model)
    monkeypatch.setattr(ProposalTools, "search_public_knowledge", lambda *_a, **_kw: {"results": []})
    job = {"project_id": pid, "kind": "section", "target": "section", "payload": payload}
    result = material_worker.execute(job, tmp_path, Mock(), queue=Mock())
    assert model.called is expected
    if not expected:
        assert result["requires_student_input"]


@pytest.mark.parametrize("kind,skill,platform", [
    ("section", "national-scholarship", False), ("outline", "national-scholarship", True),
    ("plan", "national-scholarship", True), ("figure", "national-scholarship", True),
    ("export", "grant-application", False), ("section", "challenge-cup", True),
    ("section", "innovation-research", True),
])
def test_personal_hint_scope(kind, skill, platform, java):
    cloud = Mock()
    cloud._identity.return_value = {"access_token": "student-token"}
    payload = {"project": {"state": {"skill_id": skill}, "outline": [{"id": "s", "title": "个人经历"}]},
               "job_id": "job", "platform": platform}
    MaterialJobs(cloud).submit("p", kind, "s", payload, "click")
    assert "personal_section_needs_model" not in java.call_args.args[1]


def test_browser_cannot_supply_a_preflight_result(java, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from proposal.material_api import register_material_api

    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "true")
    monkeypatch.setenv("MATERIAL_WORKER_READY", "true")
    monkeypatch.setenv("MATERIAL_PLATFORM_JOBS_READY", "true")
    store = Store(tmp_path / "source")
    pid = store.create_project()["id"]
    project = store.update_project(pid, state={"skill_id": "national-scholarship", "outline_confirmed": True,
                                               "confirmed_facts": {"major": "数学"}},
                                   outline=[{"id": "s", "title": "个人学习情况"}])
    monkeypatch.setattr(store, "_rest", Mock(side_effect=AssertionError("unexpected RPC")), raising=False)
    monkeypatch.setattr(store, "_identity", lambda: {"access_token": "student-token", "user_id": "owner"}, raising=False)
    java.side_effect = [None, {"id": "job"}]
    app = FastAPI()
    register_material_api(app, lambda: store, lambda config: config)
    with TestClient(app) as client:
        response = client.post(f"/api/projects/{pid}/material/jobs", json={
            "kind": "section", "target": "s", "revision": project["material_revision"],
            "idempotency_key": "click", "confirm_paid": True, "personal_section_needs_model": False,
        })
    assert response.status_code == 202, response.text
    path, submission = java.call_args.args
    assert path == "/v1/tasks/submit" and submission["personal_section_needs_model"] is True
    assert "personal_section_needs_model" not in submission["payload"]
