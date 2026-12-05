"""The direct engine checks the supplied snapshot. Spring alone persists acceptance."""
from copy import deepcopy
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.proposal import direct_project_engine as calc
from server.proposal import student_intake_workbench as intake


def client():
    api = FastAPI()
    api.include_router(calc.router)
    return TestClient(api, base_url="http://engine.test/internal/direct/")


def test_intake_confirmation_binds_supplied_project_and_current_messages():
    pid = "a" * 32
    project = {"id": pid, "state": {}}
    messages = [{"role": "user", "content": "我准备提交一份巡河记录。"}]
    turns, revision = intake.read_sources(calc.SnapshotRows(pid, messages=messages), pid)
    model = Mock(model="fixture", provider="openai_compatible")
    model._post.return_value = {"message": {"content": '{"schema_version":"student-intake-v1",'
        '"facts":[{"field":"project.expected_output","record_id":"self","value":"巡河记录","status":"planned",'
        '"evidence":[{"turn_id":"u1","quote":"我准备提交一份巡河记录。"}]}],"follow_up_fields":[]}'}}
    proposed = intake.preview(model, turns, revision)["facts"][0]
    selection = {"confirmed": True, "fact": proposed["fact"], "model": "fixture", "source_revision": revision,
                 "ticket": proposed["ticket"]}
    payload = {"project": project, "messages": messages, "selection": selection}
    with client() as web:
        result = web.post("project-check-intake", json=payload)
        assert result.status_code == 200
        record = result.json()["record"]
        assert result.json()["changed"] and record["fact"] == proposed["fact"]
        assert "state" not in result.json()
        assert web.post("project-check-intake", json={**payload, "messages": []}).status_code == 409
        forged = deepcopy(payload)
        forged["selection"]["ticket"] = "0" * 64
        assert web.post("project-check-intake", json=forged).status_code == 422
        project["state"][intake.ARCHIVE] = [record]
        assert web.post("project-check-intake", json=payload).json() == {"record": record, "changed": False}


def test_fact_update_rechecks_token_before_returning_writable_fields():
    project = {"id": "p", "state": {"budget": "1000元"}, "sections": {"budget": "总预算为1000元。"},
               "outline": [{"id": "budget", "title": "项目预算"}]}
    project["state"]["_pending_fact_update"] = {
        "id": "candidate", "quote": "总预算改为2000元", "changes": {"budget": "2000元"}, "prior": {"budget": "1000元"}}
    with client() as web:
        plan = web.post("project-preview-fact-update", json={"project": project}).json()["plan"]
        body = {"project": project, "token": plan["token"]}
        result = web.post("project-check-fact-update", json=body).json()
        assert result["fields"]["sections"]["budget"] == "总预算为2000元。"
        assert result["fields"]["state"]["confirmed_facts"]["budget"] == "2000元"
        project["sections"]["budget"] = "学生在其他页面修改了预算。"
        assert web.post("project-check-fact-update", json=body).status_code == 409
