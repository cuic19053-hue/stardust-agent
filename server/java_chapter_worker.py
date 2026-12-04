"""Run local Ollama chapter jobs claimed from the Spring Boot workbench."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path

import httpx

from material_worker import SnapshotRetriever, hydrate
from proposal.agent import ModelRequestRejected, ModelUnavailable, OllamaAgent
from proposal.generation_safety import review_incomplete
from proposal.tools import ProposalTools

log = logging.getLogger(__name__)


class PreparationError(Exception):
    """Failure before inference started."""


class UnconfirmedGeneration(ModelUnavailable):
    """No deliverable draft. Preserve the transport failure and any confirmed usage."""

    def __init__(self, cause, usage):
        super().__init__(str(cause))
        self.result = {"review_incomplete": True, **usage}


def model_usage(store, project_id):
    fields = ("task_type", "model", "prompt_tokens", "completion_tokens", "total_tokens", "latency_ms", "created_at")
    return {
        "usage": store.get_token_stats(project_id),
        "usage_events": [{key: row[key] for key in fields}
                         for row in store.get_detailed_usage_logs(project_id=project_id)],
    }


def generate(task, folder):
    try:
        store, _ = hydrate({"project_id": task["project_id"], "payload": task["payload"]}, folder)
    except (KeyError, ValueError, OSError) as exc:
        raise PreparationError("无法准备本轮材料") from exc
    retriever = SnapshotRetriever(store, task["project_id"], None)
    host = os.environ.get("OLLAMA_HOST", "").strip()
    if host and "://" not in host:
        host = "http://" + host
    agent = OllamaAgent(store, ProposalTools(store, retriever), base_url=host or None, model=task["model"] or None)
    agent.single_attempt = True
    try:
        result = agent.generate_section(task["project_id"], task["section_id"], persist=False, local_chapter_job=True)
    except ModelRequestRejected:
        # A rejection after a draft exists is already handled by the workflow.
        raise
    except ModelUnavailable as exc:
        raise UnconfirmedGeneration(exc, model_usage(store, task["project_id"])) from exc
    result["review_incomplete"] = review_incomplete(result)
    result.update(model_usage(store, task["project_id"]))
    if result.get("generation_interrupted"):
        result["usage"]["incomplete"] = True
    return result


@contextlib.contextmanager
def heartbeats(client, task):
    stop = threading.Event()

    def maintain():
        while not stop.wait(30):
            try:
                client.post(f"/internal/chapters/{task['id']}/heartbeat",
                            headers={"X-Job-Attempt": task["attempt"]}).raise_for_status()
            except httpx.HTTPError:
                log.warning("章节任务心跳暂未确认")

    thread = threading.Thread(target=maintain, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def save_receipt(folder, task, outcome, result):
    receipt = {"receipt": str(uuid.uuid4()), "outcome": outcome, "result": result, "attempt": task["attempt"]}
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as file:
        json.dump(receipt, file, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    os.replace(file.name, folder / (task["id"] + ".json"))
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def quarantine(path, reason):
    # Preserve the original receipt and attempt for an operator. Never infer a refund.
    path.replace(path.with_suffix(".rejected"))
    log.error("章节回执 %s 已隔离待核对（%s）", path.stem, reason)


def deliver(client, path):
    try:
        receipt = json.loads(path.read_text("utf-8"))
        if not isinstance(receipt, dict):
            raise ValueError
        attempt = receipt.pop("attempt")
        if not (isinstance(attempt, str) and attempt.isascii() and attempt.isprintable()
                and attempt and attempt == attempt.strip()):
            raise ValueError
        response = client.post(f"/internal/chapters/{path.stem}/finish",
                               headers={"X-Job-Attempt": attempt}, json=receipt)
    except (ValueError, KeyError, RecursionError):
        quarantine(path, "回执格式无效")
        return
    if response.status_code in {400, 409, 413, 422}:
        quarantine(path, f"HTTP {response.status_code}")
        return
    if response.status_code in {204, 404}:  # Committed, or no matching job/attempt remains.
        path.unlink(missing_ok=True)
        return
    response.raise_for_status()
    log.warning("章节回执 %s 收到非约定的成功响应，保留原回执稍后重试", path.stem)


def try_deliver(client, path):
    try:
        deliver(client, path)
    except (httpx.HTTPError, OSError):
        log.warning("章节回执 %s 尚未确认，保留原回执稍后重试", path.stem)


def run_once(client, folder, generator=generate):
    # Drain durable receipts first. Lost HTTP acknowledgements never repeat inference.
    for path in sorted(folder.glob("*.json")):
        try_deliver(client, path)
    response = client.post("/internal/chapters/claim")
    response.raise_for_status()
    if response.status_code == 204:
        return False
    task = response.json()
    with heartbeats(client, task), tempfile.TemporaryDirectory() as temporary:
        try:
            result = generator(task, Path(temporary))
            content = result.get("content")
            outcome = "completed" if isinstance(content, str) and content.strip() else "needs_review"
        except (PreparationError, ModelRequestRejected):
            outcome, result = "failed", {}
        except UnconfirmedGeneration as exc:
            log.warning("章节 %s 未取得完整起草结果：%s", task["id"], exc)
            outcome, result = "needs_review", exc.result
        except Exception as exc:
            # The provider may already have processed a request. Leave the hold for review.
            log.warning("章节执行未取得完整回执，等待核对（%s）", type(exc).__name__)
            outcome, result = "needs_review", {}
        save_receipt(folder, task, outcome, result)
    try_deliver(client, folder / (task["id"] + ".json"))
    return True


def main():
    logging.basicConfig(level=logging.INFO)
    folder = Path(os.environ["PROPOSAL_AGENT_DATA_DIR"]) / "chapter-receipts"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    import fcntl
    with (folder / ".worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with httpx.Client(base_url="http://127.0.0.1:" + os.environ.get("STARDUST_PORT", "8080"),
                          auth=("worker", os.environ["STARDUST_WORKER_TOKEN"]), trust_env=False, timeout=20) as client:
            while True:
                try:
                    if run_once(client, folder):
                        continue
                except httpx.HTTPError:
                    log.warning("业务服务暂未确认请求，稍后重试")
                time.sleep(2)


if __name__ == "__main__":
    main()
