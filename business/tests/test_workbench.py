"""HTTP acceptance against a built Java jar, real FastAPI, and a temporary SQLite workspace."""
import io
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "server"))

from business.run import java_executable
from java_chapter_worker import deliver, generate, run_once, save_receipt
from proposal.storage import Store


def ready_gateway_port(log_path, processes, password):
    deadline = time.monotonic() + 20
    with httpx.Client(auth=("student", password), timeout=1, trust_env=False) as probe:
        while time.monotonic() < deadline and all(p.poll() is None for p in processes):
            match = re.search(r"Tomcat started on port (\d+) \(http\)", log_path.read_text(errors="replace"))
            if match:
                port = int(match[1])
                try:
                    if probe.get(f"http://127.0.0.1:{port}/api/config").json().get("java_chapters"):
                        return port
                except (ValueError, httpx.TransportError):
                    pass
            time.sleep(0.2)
    pytest.fail("workbench did not become ready\n" + log_path.read_text(errors="replace")[-5000:])


@pytest.fixture
def password():
    return secrets.token_urlsafe(18)


@pytest.fixture
def workbench(tmp_path, password):
    with running_workbench(tmp_path, password) as clients:
        yield clients


@contextmanager
def running_workbench(tmp_path, password, limit=1, ollama_host=None):
    jar = ROOT / "business/target/innovation-business-0.1.0.jar"
    if not jar.is_file():
        pytest.skip("build the Java workbench jar to run its cross-service acceptance tests")
    store = Store(tmp_path)
    gateway_token, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG", "TMPDIR") if k in os.environ}
    env.update(PROPOSAL_AGENT_DATA_DIR=str(tmp_path),
               STARDUST_CHAPTER_LIMIT=str(limit), PYTHONPATH=os.pathsep.join(map(str, (ROOT, ROOT / "server"))))
    java = java_executable()
    log_path = tmp_path / "process.log"
    with log_path.open("w") as log:
        def spawn(args, *, pass_fds=(), **extra):
            return subprocess.Popen(args, cwd=ROOT, env={**env, **extra}, pass_fds=pass_fds,
                                    stdout=log, stderr=subprocess.STDOUT)

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            backend = listener.getsockname()[1]
            fd = listener.fileno()
            api = spawn([sys.executable, "-m", "uvicorn", "app:app", "--fd", str(fd)],
                        pass_fds=(fd,), STARDUST_LOCAL_GATEWAY_TOKEN=gateway_token)
        processes = [api]
        try:
            gateway = spawn([java, "-jar", str(jar)], STARDUST_PORT="0", STARDUST_PYTHON_PORT=str(backend),
                            STARDUST_PASSWORD=password,
                            STARDUST_WORKER_TOKEN=token, STARDUST_LOCAL_GATEWAY_TOKEN=gateway_token)
            processes.append(gateway)
            port = ready_gateway_port(log_path, processes, password)
            base = f"http://127.0.0.1:{port}"
            with httpx.Client(base_url=base, auth=("student", password), timeout=45, trust_env=False) as student, \
                 httpx.Client(base_url=base, auth=("worker", token), timeout=45, trust_env=False) as worker:
                assert httpx.get(f"http://127.0.0.1:{backend}/api/config").status_code == 403
                if ollama_host is not None:
                    processes.append(spawn([sys.executable, str(ROOT / "server/java_chapter_worker.py")],
                                           STARDUST_PORT=str(port), STARDUST_WORKER_TOKEN=token, OLLAMA_HOST=ollama_host))
                yield student, worker, store
        finally:
            for process in processes:
                process.terminate()
            for process in processes:
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def project_with_material(student):
    assert student.get("/").status_code == 200
    project = student.post("/api/projects", json={"title": "校园图书馆座位观察", "skill_id": "innovation-research"}).raise_for_status().json()
    base = "/api/projects/" + project["id"]
    content = "项目拟通过人工计数记录校园图书馆座位使用情况，比较工作日和周末的空座数量。"
    upload = student.post(base + "/documents", files={"files": ("项目说明.txt", content.encode(), "text/plain")})
    doc = upload.raise_for_status().json()["documents"][0]["document"]
    student.patch("/api/documents/" + doc["id"] + "/confirm", json={"confirmed": True}).raise_for_status()
    student.put(base + "/facts", json={"method": content, "problem": "图书馆空座时段待核实"}).raise_for_status()
    student.put(base + "/outline", json={"outline": [{"id": "six", "title": "研究方法"}]}).raise_for_status()
    return base


def submit(student, chapter, key, model=""):
    return student.post(chapter + "/generate", headers={"Idempotency-Key": key}, json={
        "llm_config": {"provider": "ollama", "model": model}}).raise_for_status().json()["job_id"]


def test_duplicate_submission_receipt_conflict_and_word(workbench, tmp_path):
    student, worker, store = workbench
    base = project_with_material(student)
    chapter = base + "/sections/six"
    assert student.post("/internal/chapters/claim").status_code == 403
    assert worker.get(base).status_code == 403
    assert student.post(chapter + "/generate", headers={"Origin": "https://example.org"}).status_code == 403
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = list(pool.map(lambda key: submit(student, chapter, key), ["a", "a", "b", "c"]))
    assert len(set(jobs)) == 1
    job = jobs[0]
    assert student.get("/api/innovation/quota").json() == {"limit": 1, "held": 1, "spent": 0}
    task = worker.post("/internal/chapters/claim").raise_for_status().json()
    assert task["payload"]["chunks"]
    assert worker.post("/internal/chapters/claim").status_code == 204
    manual = "手动确认的定稿内容，仅按观察记录统计座位。"
    student.put(chapter, json={"content": manual}).raise_for_status()
    # Model has already finished. Re-deliver the same on-disk receipt after a lost acknowledgement.
    draft = "模型给出的备选版本。"
    save_receipt(tmp_path, task, "completed", {"content": draft})
    receipt = tmp_path / (job + ".json")
    saved = receipt.read_bytes()
    deliver(worker, receipt)
    receipt.write_bytes(saved)
    deliver(worker, receipt)
    status = student.get(chapter + "/jobs/" + job).raise_for_status().json()
    assert status["result"]["conflict_status"] == "user_edit_preserved"
    assert student.get(base).json()["sections"]["six"] == manual
    versions = student.get(chapter + "/versions").json()["versions"]
    assert sum(v["id"] == job and v["content"] == draft for v in versions) == 1
    assert submit(student, chapter, "b") == job
    assert student.post(chapter + "/generate", json={}).status_code == 402
    assert student.get("/api/innovation/quota").json() == {"limit": 1, "held": 0, "spent": 1}
    exported = student.post(base + "/export", json={}).raise_for_status().json()
    binary = student.get(exported["download_url"]).raise_for_status().content
    with zipfile.ZipFile(io.BytesIO(binary)) as docx:
        xml = docx.read("word/document.xml").decode()
    assert manual in xml and draft not in xml


def test_unconfirmed_uploads_do_not_consume_the_chapter_input_budget(workbench, tmp_path):
    student, worker, store = workbench
    base = project_with_material(student)
    project_id = base.rsplit("/", 1)[-1]
    # Extraction can retain up to one million characters per file before student confirmation.
    text = "未经核对的识别结果。" * 90_000
    for i in range(5):
        name = f"待校对{i}.txt"
        doc = store.add_document(project_id, name, str(tmp_path / name), "material", "text/plain")
        store.update_document_extraction(doc["id"], text, "ready")
    job = submit(student, base + "/sections/six", "confirmed-inputs")
    task = worker.post("/internal/chapters/claim").raise_for_status().json()
    assert task["id"] == job
    pending = [doc for doc in task["payload"]["documents"] if not doc["confirmed"]]
    assert len(pending) == 5 and all(not doc["extracted_text"] for doc in pending)
    assert task["payload"]["chunks"]
    assert store.get_document(pending[0]["id"])["extracted_text"] == text


@pytest.mark.parametrize("change", ["withdraw", "correct", "delete", "add_confirmed", "new_student_instruction"])
def test_material_change_during_generation_preserves_current_chapter(workbench, tmp_path, change):
    student, worker, store = workbench
    base = project_with_material(student)
    chapter = base + "/sections/six"
    manual = "当前正文，等待核对研究材料。"
    student.put(chapter, json={"content": manual}).raise_for_status()
    job = submit(student, chapter, "before-material-change")
    task = worker.post("/internal/chapters/claim").raise_for_status().json()
    source = task["payload"]["chunks"][0]["document_id"]
    document_url = "/api/documents/" + source
    if change == "new_student_instruction":
        store.add_message(task["project_id"], "user", "不要再引用我上传的材料。")
    elif change == "delete":
        student.delete(document_url).raise_for_status()
    elif change == "add_confirmed":
        added = student.post(base + "/documents", files={"files": (
            "补充观察.txt", "本轮还需对照图书馆实际开门时间进行计数。".encode(), "text/plain",
        )}).raise_for_status().json()["documents"][0]["document"]
        student.patch("/api/documents/" + added["id"] + "/confirm", json={"confirmed": True}).raise_for_status()
    elif change == "correct":
        student.patch(document_url + "/confirm", json={
            "confirmed": True, "corrected_text": "更正：研究只纳入工作日的人工计数记录。",
        }).raise_for_status()
    else:
        student.patch(document_url + "/confirm", json={"confirmed": False}).raise_for_status()

    draft = "根据提交时的旧材料生成的草稿。"
    save_receipt(tmp_path, task, "completed", {"content": draft})
    deliver(worker, tmp_path / (job + ".json"))
    result = student.get(chapter + "/jobs/" + job).raise_for_status().json()["result"]
    assert result["alternative_version_id"] == job
    assert not result.get("material_applied")
    assert student.get(base).raise_for_status().json()["sections"]["six"] == manual
    versions = student.get(chapter + "/versions").raise_for_status().json()["versions"]
    assert any(v["id"] == job and v["content"] == draft and v["source"] == "ai_generated_alternative" for v in versions)


@pytest.mark.skipif(not os.environ.get("STARDUST_TEST_MODEL"), reason="requires a named local Ollama model")
def test_real_ollama_settles_the_observed_response(workbench, tmp_path):
    student, worker, store = workbench
    base = project_with_material(student)
    chapter = base + "/sections/six"
    job = submit(student, chapter, uuid.uuid4().hex, os.environ["STARDUST_TEST_MODEL"])
    task = worker.post("/internal/chapters/claim").raise_for_status().json()
    output = generate(task, tmp_path / "snapshot")
    assert output["content"].strip() and not output.get("requires_student_input")
    save_receipt(tmp_path, task, "completed", output)
    deliver(worker, tmp_path / (job + ".json"))
    assert student.get(chapter + "/jobs/" + job).json()["status"] == "completed"
    if output.get("generation_interrupted"):
        assert output["usage"]["incomplete"] is True and output["review_incomplete"] is True
        assert student.get(base).json()["sections"]["six"] == ""
        latest = student.get(chapter + "/versions").json()["versions"][0]
        assert (latest["source"], latest["content"]) == ("ai_generation_interrupted", output["content"])
        assert student.get("/api/innovation/quota").json() == {"limit": 1, "held": 0, "spent": 0}
    else:
        assert output["usage"]["grand_total_tokens"] > 0
        assert student.get("/api/innovation/quota").json() == {"limit": 1, "held": 0, "spent": 1}
    assert store.get_token_stats(task["project_id"])["grand_total_tokens"] == output["usage"]["grand_total_tokens"]


def test_active_chapter_jobs_only_list_this_projects_effective_statuses(workbench):
    student, worker, store = workbench
    project = store.create_project("任务列表测试")["id"]
    other = store.create_project("其他项目")["id"]

    def active_url(project_id):
        return f"/api/projects/{project_id}/chapter-jobs/active"

    def listing(project_id):
        return student.get(active_url(project_id)).raise_for_status().json()

    assert listing(project) == {"jobs": []}
    assert worker.get(active_url(project)).status_code == 403

    def add_job(db, owner, section, status, deadline=None):
        job = "j" + uuid.uuid4().hex
        db.execute("""INSERT INTO java_chapter_jobs
                      (id,project_id,section_id,base_revision,model,snapshot,status,deadline,result)
                      VALUES (?,?,?,0,'local','{"materials":"测试材料"}',?,?,'{"content":"测试正文"}')""",
                   (job, owner, section, status, deadline))
        quota = {"completed": "spent", "failed": "released", "cancelled": "released"}.get(status, "held")
        db.execute("INSERT INTO java_chapter_quota VALUES(?,?)", (job, quota))
        return job

    with store.connect() as db:
        pending = add_job(db, project, "one", "pending")
        running = add_job(db, project, "two", "running", int(time.time()) + 300)
        expired = add_job(db, project, "three", "running", 0)
        review = add_job(db, project, "four", "needs_review")
        for terminal in ("completed", "failed", "cancelled"):
            add_job(db, project, "past", terminal)
        foreign = add_job(db, other, "one", "pending")

    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        assert listing(project) == {"jobs": [
            {"id": pending, "section_id": "one", "status": "pending"},
            {"id": running, "section_id": "two", "status": "running"},
            {"id": expired, "section_id": "three", "status": "needs_review"},
            {"id": review, "section_id": "four", "status": "needs_review"},
        ]}
        assert listing(other) == {"jobs": [{"id": foreign, "section_id": "one", "status": "pending"}]}
        assert db.execute("SELECT status FROM java_chapter_jobs WHERE id=?", (expired,)).fetchone()[0] == "running"


def test_expired_lease_recovers_without_running_the_model_again(workbench, tmp_path):
    student, worker, store = workbench
    chapter = project_with_material(student) + "/sections/six"
    job = submit(student, chapter, "first")
    task = worker.post("/internal/chapters/claim").raise_for_status().json()
    with store.connect() as db:
        db.execute("UPDATE java_chapter_jobs SET deadline=0 WHERE id=?", (job,))
    status_url = chapter + "/jobs/" + job
    assert student.get(status_url).json()["status"] == "needs_review"
    assert worker.post("/internal/chapters/claim").status_code == 204
    assert submit(student, chapter, "retry") == job
    save_receipt(tmp_path, task, "completed", {"content": "已恢复的回执"})
    deliver(worker, tmp_path / (job + ".json"))
    assert student.get(status_url).json()["result"]["material_applied"]
    assert student.get("/api/innovation/quota").json()["spent"] == 1


def test_release_and_cancel(workbench, tmp_path):
    student, worker, _ = workbench
    chapter = project_with_material(student) + "/sections/six"
    job = submit(student, chapter, "uncertain")
    task = worker.post("/internal/chapters/claim").json()
    save_receipt(tmp_path, task, "needs_review", {})
    deliver(worker, tmp_path / (job + ".json"))
    cancel = chapter + "/jobs/" + job + "/cancel"
    assert student.post(cancel).status_code == 409
    assert student.post(cancel, params={"release_uncertain": "true"}).raise_for_status().json()["cancelled"]
    second = submit(student, chapter, "new-intent")
    assert second != job
    student.post(chapter + "/jobs/" + second + "/cancel").raise_for_status()
    assert student.get("/api/innovation/quota").json() == {"limit": 1, "held": 0, "spent": 0}


@pytest.mark.skipif(not os.environ.get("STARDUST_TEST_CHROME"), reason="requires Chrome executable")
def test_existing_workbench_generate_edit_download(workbench, password, tmp_path):
    from playwright.sync_api import expect, sync_playwright

    student, worker, _ = workbench
    project_with_material(student)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ["STARDUST_TEST_CHROME"])
        page = browser.new_page(http_credentials={"username": "student", "password": password},
                                viewport={"width": 1440, "height": 960})
        page.add_init_script("localStorage.setItem('stardust_onboarding_dismissed','1')")
        page.goto(str(student.base_url), wait_until="domcontentloaded")
        page.locator('[data-target="draft-panel"]').click()
        panel = page.locator("#draft-panel")
        expect(panel.locator("#javaChapterQuota")).to_contain_text("剩余 1 次")
        with page.expect_response(lambda r: r.url.endswith("/six/generate") and r.status == 202):
            panel.get_by_role("button", name="生成草稿", exact=True).click()
        generated = "通过人工计数比较工作日和周末的空座数量。"
        assert run_once(worker, tmp_path, lambda *_: {"content": generated})
        editor = panel.locator("textarea").first
        expect(editor).to_have_value(generated, timeout=12000)
        expect(panel.locator("#javaChapterQuota")).to_contain_text("剩余 0 次")
        if not editor.is_visible():
            panel.locator("#toggleAllSectionsBtn").click()
        manual = "学生定稿：分时段观察并保留原始计数记录。"
        editor.fill(manual)
        with page.expect_response(lambda r: r.url.endswith("/sections/six") and r.request.method == "PUT" and r.ok):
            panel.get_by_role("button", name="保存", exact=True).click()
        page.locator('[data-target="finish-panel"]').click()
        with page.expect_download() as event:
            page.locator("#exportBtn").click()
        with zipfile.ZipFile(event.value.path()) as docx:
            assert manual in docx.read("word/document.xml").decode()
        browser.close()
