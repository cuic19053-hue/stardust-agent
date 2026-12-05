#!/usr/bin/env python3
"""Three concurrent Spring clients, isolated local jobs, fresh HTTP sessions and Word contents.

Run with the same local Java, Python and Docker prerequisites as test_direct_workbench.py.
"""
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import httpx
from docx import Document

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "server"), str(ROOT)]
from scripts.cloud_tracks_fixture import OWNER, THIRD_TOKEN, VISITOR, WORKER_TRANSPORT, expect, http, local
from scripts.test_direct_workbench import BYOK, WORD, check_response, denied, engine


@dataclass
class Account:
    name: str
    token: str
    pid: str = ""
    did: str = ""
    original: bytes = b""
    revision: int = 0
    section: str = ""
    export: str = ""
    digest: str = ""
    submitted_at: float = 0
    accepted_at: float = 0
    drafting_at: float = 0
    visible_at: float = 0
    downloaded_at: float = 0

    @property
    def base(self):
        return "/api/projects/" + self.pid

    @property
    def jobs(self):
        return self.base + "/material/jobs"

    @property
    def word(self):
        return f"{self.jobs}/{self.export}/files/proposal.docx?current=true"

    @property
    def template_marker(self):
        return "材料编号-" + self.name

    @property
    def fact(self):
        return "访谈记录-" + self.name


def browser(stack, user):
    return httpx.Client(base_url=f"http://127.0.0.1:{stack.port}", timeout=90, follow_redirects=False,
                        trust_env=False, headers={"Authorization": "Bearer " + user.token})


def prepare(stack, user):
    with browser(stack, user) as web:
        project = check_response(web.post("/api/projects", json={"title": "推免验收", "skill_id": "graduate-recommendation",
                                                                 "has_template": True}))
        user.pid = project["id"]
        outline = check_response(web.get(user.base + "/outline/recommend"))["outline"]
        slot = next(row for row in outline if row["id"] == "research")
        check_response(web.put(user.base + "/outline", json={"outline": outline, "base_outline": project["outline"]}))
        template = Document()
        template.add_paragraph(user.template_marker)
        table = template.add_table(rows=2, cols=2)
        table.cell(0, 0).text = slot["title"]
        table.cell(0, 1).text = "{{section:research}}"
        table.cell(1, 0).text = "学院意见"
        data = io.BytesIO()
        template.save(data)
        user.original = data.getvalue()
        upload = check_response(web.post(user.base + "/documents", params={"kind": "template"},
                                         files={"files": ("form.docx", user.original, WORD)}))["documents"][0]
        assert upload["document"].get("confirmed"), (upload.get("processing_status"), upload.get("error"))
        user.did = upload["document"]["id"]
        latest = check_response(web.get(user.base))
        assert latest["template_document_id"] == user.did
        facts = check_response(web.put(user.base + "/facts/form", json={"expected_revision": latest["material_revision"],
                                   "project": {}, "facts": {"major": "教育学", "experience": user.fact}}))
        user.revision = facts["material_revision"]


def submit_twice(stack, users, kind, key):
    start = threading.Barrier(len(users) * 2)

    def submit(user):
        payload = {"kind": kind, "revision": user.revision, "idempotency_key": key, "target": "",
                   "confirm_paid": False}
        if kind == "section":
            payload.update(target="research", llm_config=BYOK, confirm_paid=True)
        with browser(stack, user) as web:
            start.wait(timeout=30)
            submitted_at = time.monotonic()
            job = check_response(web.post(user.jobs, json=payload), 202)
            accepted_at = time.monotonic()
            assert (job["kind"], job["project_id"], job["status"]) == (kind, user.pid, "pending")
            return job["id"], submitted_at, accepted_at

    with ThreadPoolExecutor(2 * len(users)) as pool:
        receipts = list(pool.map(submit, users * 2))
    ids = [r[0] for r in receipts]
    if kind == "section":
        for i, user in enumerate(users):
            first, second = receipts[i], receipts[len(users) + i]
            user.submitted_at = min(first[1], second[1])
            user.accepted_at = min(first[2], second[2])
    assert ids[:len(users)] == ids[len(users):] and len(set(ids)) == len(users)
    for user, jid in zip(users, ids):
        setattr(user, kind, jid)


def export_worker(stack):
    # PDFium and MuPDF have process-global state. Match the standalone worker's
    # concurrency model so simultaneous exports do not invoke them from sibling threads.
    env = {**stack.env, "PATH": os.environ["PATH"], "HOME": os.environ["HOME"],
           "NO_PROXY": "*", "STARDUST_BUSINESS_SECRET": WORKER_TRANSPORT, "PYTHONDONTWRITEBYTECODE": "1"}
    subprocess.run([sys.executable, str(ROOT / "server/material_worker.py"), "--once"],
                   env=env, cwd=ROOT, check=True, timeout=210)


def work(stack, users, section_key):
    import material_worker
    from proposal.agent import OllamaAgent
    from proposal.workflow import REVIEW_WEIGHTS

    review = {"overall_score": 85, "passed": True, "dimensions": [
        {"name": name, "score": 85, "weight": weight, "comment": "验收"} for name, weight in REVIEW_WEIGHTS.items()],
        "strengths": [], "weaknesses": [], "actionable_revisions": [], "user_action_required": [], "blocking_issues": []}
    arrived = {u.fact: threading.Event() for u in users}
    release = threading.Event()

    def completion(agent, endpoint, body, **kwargs):
        assert section_key and endpoint == "/api/chat"
        prompt = json.dumps(body["messages"], ensure_ascii=False)
        marker, = [u.fact for u in users if u.fact in prompt]
        if body.get("format"):
            return {"message": {"content": json.dumps(review, ensure_ascii=False)}}
        user = next(u for u in users if u.fact == marker)
        if not user.drafting_at:
            user.drafting_at = time.monotonic()
        arrived[marker].set()
        assert release.wait(90), "Concurrent progress probe timed out"
        return {"message": {"content": "本人核对了这份科研经历记录：" + marker + "。"}}

    with patch.dict(os.environ, {"STARDUST_BUSINESS_SECRET": WORKER_TRANSPORT}), \
            patch.object(OllamaAgent, "_post", autospec=True, side_effect=completion), \
            ThreadPoolExecutor(len(users)) as pool:
        futures = [pool.submit(material_worker.run_one, queue=material_worker.CloudQueue()) for _ in users]
        try:
            deadline = time.monotonic() + 65
            for u in users:
                if not arrived[u.fact].wait(max(0, deadline - time.monotonic())):
                    with browser(stack, u) as web:
                        job = check_response(web.get(u.jobs + "/" + u.section))
                    raise AssertionError((u.name, job["status"], job.get("step"), job.get("error")))
            for u in users:
                # A new session has only its user's JWT and persisted request key.
                with browser(stack, u) as web:
                    recovered = check_response(web.get(u.jobs + "/by-request/" + section_key))
                    assert recovered["id"] == u.section
                    running = check_response(web.get(u.jobs + "/" + recovered["id"]))
                    assert running["status"] == "running" and running.get("step"), running["status"]
        finally:
            release.set()
        assert all(f.result(timeout=120) for f in futures)


def apply(stack, user, others):
    with browser(stack, user) as web:
        path = user.jobs + "/" + user.section
        job = check_response(web.get(path))
        assert job["status"] == "completed", (user.name, job["status"], job.get("error"))
        text = job["result"]["content"]
        assert user.fact in text and all(o.fact not in text for o in others if o != user)
        result = check_response(web.post(path + "/apply", json={}))
        assert result["applied"] and not result.get("conflict_status")
        user.revision = result["material_revision"]
        assert check_response(web.post(path + "/apply", json={}))["material_revision"] == user.revision
        assert check_response(web.get(user.base))["sections"]["research"] == text
        user.visible_at = time.monotonic()


def download(stack, user, users, section_key, export_key):
    with browser(stack, user) as web:
        assert [p["id"] for p in check_response(web.get("/api/projects"))["projects"]] == [user.pid]
        latest = check_response(web.get(user.base))
        assert [doc["id"] for doc in latest["documents"]] == [user.did]
        assert web.get(f"/api/documents/{user.did}/file").raise_for_status().content == user.original
        for kind, key, jid in (("jobs", section_key, user.section), ("exports", export_key, user.export)):
            path = f"{user.base}/material/{kind}/by-request/{key}"
            receipt = check_response(web.get(path))
            assert (receipt["id"], receipt["project_id"], receipt["status"]) == (jid, user.pid, "completed"), (
                user.name, kind, receipt["status"], receipt.get("error"))
        result = web.get(user.word).raise_for_status()
        user.downloaded_at = time.monotonic()
        assert result.headers["content-type"].split(";")[0] == WORD
        doc = Document(io.BytesIO(result.content))
        assert user.template_marker in [p.text for p in doc.paragraphs]
        assert latest["sections"]["research"] in doc.tables[0].cell(0, 1).text
        body = " ".join(doc.element.body.xpath(".//w:t/text()"))
        assert "{{section:research}}" not in body
        for other in users:
            if other == user:
                continue
            assert other.template_marker not in body and other.fact not in body
            for path in (other.base, f"/api/documents/{other.did}/file", other.jobs + "/" + other.section,
                         user.jobs + "/" + other.section, other.jobs + "/by-request/" + section_key,
                         other.base + "/material/exports/by-request/" + export_key, other.word):
                denied(web.get(path))
        user.digest = hashlib.sha256(result.content).hexdigest()
        return f"{user.name}: {len(result.content)} bytes, SHA-256 {user.digest}"


def project_contract(stack, user, other):
    with browser(stack, user) as web, browser(stack, other) as foreign:
        existing = {p["id"] for p in check_response(web.get("/api/projects"))["projects"]}
        default = check_response(web.post("/api/projects", json={}))
        assert default["title"] == "我的大创项目" and default["state"]["skill_id"] == "innovation-research"
        empty = check_response(web.post("/api/projects/conversation"))
        legacy = check_response(web.post("/api/projects/start"))
        assert "skill_id" not in legacy["state"] and legacy["state"]["template_preference"] == "not_asked"
        assert legacy["messages"] == check_response(web.get("/api/projects/" + legacy["id"]))["messages"]
        projects = check_response(web.get("/api/projects"))["projects"]
        expected = existing | {p["id"] for p in (default, empty, legacy)}
        assert len(projects) == len(expected) and {p["id"] for p in projects} == expected
        base = "/api/projects/" + empty["id"]
        refreshed = check_response(web.get(base))
        empty_row = next(p for p in projects if p["id"] == empty["id"])
        for project in (empty, refreshed, empty_row):
            assert project["title"] == "新对话" and all(project["state"][k] == "" for k in (
                "skill_id", "skill_name", "skill_category"))
            assert not project.get("material", {}).get("enabled")
        assert empty["messages"] == refreshed["messages"] and len(refreshed["messages"]) == 1
        assert refreshed["messages"][0]["role"] == "assistant"
        denied(foreign.get(base))
        selected = check_response(web.post(base + "/skill", json={"skill_id": "graduate-recommendation"}))
        assert selected["state"]["skill_id"] == "graduate-recommendation"
        assert web.post(base + "/skill", json={"skill_id": "challenge-cup"}).status_code == 409
        print("PASS default creation, unassigned conversation and greeting on refresh, one-time track selection, legacy start",
              flush=True)

        # Lower the real server row cap in this disposable stack. Seed equal timestamps to
        # exercise stable ordering across the page boundary.
        stack.sql("update projects set updated_at='2026-01-05T00:00:00Z'; "
                  "alter role authenticator set pgrst.db_max_rows='2'; notify pgrst, 'reload config'")
        for _ in range(50):
            rows = expect(http(stack.restport, "/projects?select=id", headers=web.headers))
            if len(rows) == 2:
                break
            time.sleep(.1)
        assert len(rows) == 2, "Fixture did not enforce PostgREST row cap"
        items = check_response(web.get("/api/projects"))["projects"]
        ids = [p["id"] for p in items]
        assert len(ids) == len(expected) and set(ids) == expected, ("Spring list truncated", len(ids), len(expected))
        assert ids == sorted(ids), "Equal update timestamps must have stable ID order"
        assert not set(ids).intersection(p["id"] for p in check_response(foreign.get("/api/projects"))["projects"])
        print(f"PASS Spring returned all {len(ids)} owned projects across a two-row PostgREST cap", flush=True)


def main():
    users = [Account("青禾", OWNER), Account("白榆", VISITOR), Account("紫荆", THIRD_TOKEN)]
    section_key, export_key = uuid.uuid4().hex, uuid.uuid4().hex
    with ExitStack() as resources:
        sock = resources.enter_context(socket.socket())
        sock.bind(("127.0.0.1", 0))
        stack = resources.enter_context(local(engine_port=sock.getsockname()[1]))
        _, violations = resources.enter_context(engine(stack, sock))
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(lambda u: prepare(stack, u), users))
            print("PASS three JWT owners created projects and uploaded confirmed private templates", flush=True)
            submit_twice(stack, users, "section", section_key)
            work(stack, users, section_key)
            list(pool.map(lambda u: apply(stack, u, users), users))
            print("PASS three overlapping running sections recovered in fresh sessions and applied twice", flush=True)
            submit_twice(stack, users, "export", export_key)
            list(pool.map(export_worker, [stack] * len(users)))
            results = list(pool.map(lambda u: download(stack, u, users, section_key, export_key), users))
        assert len({u.digest for u in users}) == 3
        counts = stack.sql("select project_id,kind,count(*),min(payload->>'business_runtime') "
                           "from material_jobs group by project_id,kind order by 1,2").splitlines()
        assert set(counts) == {f"{u.pid}|{k}|1|spring-boot" for u in users for k in ("section", "export")}
        assert stack.sql("select count(*) from workbench_credit_transactions") == "0"
        assert stack.sql("select coalesce(sum(total_spent_micro_cny),0) from workbench_credit_wallets") == "0"
        assert not violations, violations
        print("\n".join(results), flush=True)
        print("Synthetic concurrency probe, cumulative seconds from HTTP submit (includes test barriers):")
        print("account | pending receipt | draft model invoked | saved chapter read | Word downloaded")
        for user in users:
            milestones = (user.accepted_at, user.drafting_at, user.visible_at, user.downloaded_at)
            assert tuple(sorted(milestones)) == milestones and milestones[0] >= user.submitted_at
            print(user.name, *(f"{t - user.submitted_at:.3f}" for t in milestones), sep=" | ")
        print("PASS six Java-admitted jobs, 42 cross-account denials, zero ledger transactions and zero spend", flush=True)
        project_contract(stack, users[0], users[1])


if __name__ == "__main__":
    main()
