"""Exercise the public Spring material workflow for every registered track.

Uses local Docker/PostgREST, the real Java admission, apply, and worker RPCs,
and the real renderer. Only the model reply is synthetic. Build cloud-business
first, then run python scripts/test_direct_material_jobs.py [--track TRACK].
"""
import argparse
import hashlib
import io
import socket
import uuid
import sys
from contextlib import ExitStack
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "server"), str(ROOT)]
from scripts.cloud_tracks_fixture import OWNER, UID, local
from scripts.test_cloud_all_tracks import body, run_track
from scripts.test_direct_workbench import engine, run_worker


class WorkbenchClient:
    """Browser traffic uses Spring. Worker callbacks use their private engine credential."""
    def __init__(self, public, internal, engine_calls):
        self.engine_calls = engine_calls
        self.get = public.get
        self.put = public.put
        self.public = public
        self.internal = internal

    def post(self, path, **kwargs):
        if path == "/api/material/internal/model":
            return self.internal.post(path, **kwargs)
        start = len(self.engine_calls)
        response = self.public.post(path, **kwargs)
        if path.endswith("/apply"):  # run_track applies a completed chapter.
            assert not self.engine_calls[start:], self.engine_calls[start:]
        return response


def check_figure(stack, browser):
    from PIL import Image

    project = body(browser.post("/api/projects", json={"title": "图表流程", "skill_id": "challenge-cup"}))
    pid = project["id"]
    base = f"/api/projects/{pid}"
    outline = [{"id": "intro", "title": "资料整理"}]
    rev = body(browser.put(base + "/outline", json={"outline": outline}))["material_revision"]
    jobs = base + "/material/jobs"

    def generate(kind, target, revision):
        job = body(browser.post(jobs, json={"kind": kind, "target": target, "revision": revision,
                                            "confirm_paid": kind == "plan", "idempotency_key": uuid.uuid4().hex}), 202)
        run_worker()
        url = jobs + "/" + job["id"]
        assert body(browser.get(url))["status"] == "completed"
        assert body(browser.post(url + "/apply", json={}))["applied"]
        return url

    # No confirmed research or chapter text: the worker produces editable placeholders without inference.
    generate("plan", "intro", rev)
    project = body(browser.get(base))
    plan, = project["state"]["_material_plans"]
    assert plan["id"] == "suggested_intro" and not plan["confirmed"]

    image = io.BytesIO()
    Image.new("RGB", (16, 16), (24, 80, 192)).save(image, format="PNG")
    did = uuid.uuid4().hex
    path = f"{UID}/{pid}/{did}.png"
    stack.objects["stardust-project-files/" + path] = image.getvalue()
    stack.sql(f"""insert into documents(id,project_id,original_name,storage_path,kind,content_type)
        values('{did}','{pid}','source.png','{path}','photo','image/png')""")
    rev = body(browser.get(base))["material_revision"]
    plan.update(renderer="upload", document_id=did, confirmed=True)
    body(browser.put(base + "/material/plans", json={"revision": rev, "items": [plan]}))
    rev = body(browser.get(base))["material_revision"]
    url = generate("figure", plan["id"], rev)
    generated = browser.get(url + "/files/figure.png").raise_for_status()
    assert generated.headers["X-Figure-SHA256"] == hashlib.sha256(generated.content).hexdigest()
    with Image.open(io.BytesIO(generated.content)) as picture:
        assert picture.size == (16, 16) and picture.getpixel((0, 0)) == (24, 80, 192)
    asset, = body(browser.get(base))["diagrams"]
    assert asset["material_job_id"] == url.rsplit("/", 1)[1] and not asset["text_confirmed"]
    print("PASS figure plan, confirmed upload, atomic apply and verified PNG", flush=True)


def check_private_word(stack, browser):
    from docx import Document

    pid = body(browser.post("/api/projects", json={"title": "隐私核对", "skill_id": "grant-application"}))["id"]
    base = f"/api/projects/{pid}"
    rev = body(browser.put(base + "/outline", json={"outline": [{"id": "letter", "title": "申请书"}]}))["material_revision"]
    saved = body(browser.put(base + "/sections/letter", json={"content": "尊敬的老师，现申请助学金。",
                                                               "expected_revision": rev, "base_content": ""}))
    stack.sql(f"""insert into messages(project_id,role,content) values('{pid}','user','不要把我家的收入放进申请书。')""")
    jobs = base + "/material/jobs"
    job = body(browser.post(jobs, json={"kind": "export", "revision": saved["material_revision"],
                                        "idempotency_key": uuid.uuid4().hex}), 202)
    run_worker()
    files = f"{jobs}/{job['id']}/files"
    word = browser.get(files + "/proposal.docx?current=true").raise_for_status()
    assert any("现申请助学金" in p.text for p in Document(io.BytesIO(word.content)).paragraphs)
    assert browser.get(files + "/report.json").status_code == 409
    print("PASS private Word inspected against current income preference", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--track", action="append")
    selected = parser.parse_args().track or []
    with ExitStack() as resources:
        sock = resources.enter_context(socket.socket())
        sock.bind(("127.0.0.1", 0))
        stack = resources.enter_context(local(engine_port=sock.getsockname()[1]))
        calls, violations = resources.enter_context(engine(stack, sock))
        import app

        browser = resources.enter_context(httpx.Client(
            base_url=f"http://127.0.0.1:{stack.port}", timeout=90, trust_env=False, follow_redirects=False,
            headers={"Authorization": "Bearer " + OWNER},
        ))
        web = WorkbenchClient(browser, resources.enter_context(TestClient(app.app)), calls)
        catalogue = browser.get("/api/skills").raise_for_status().json()["skills"]
        if set(selected) - {track["id"] for track in catalogue}:
            parser.error("unknown track")
        check_figure(stack, browser)
        check_private_word(stack, browser)
        for track in catalogue:
            if not selected or track["id"] in selected:
                run_track(stack, web, track, direct_engine=stack.env["STARDUST_AI_ENGINE_URL"])
        assert not violations, violations
        assert {"material-context", "figure-specs", "material-export-check"} <= set(calls)


if __name__ == "__main__":
    main()
