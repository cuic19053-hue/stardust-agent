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
from proposal.agent import OllamaAgent
from proposal.generation_safety import review_incomplete
from proposal.tools import ProposalTools

log = logging.getLogger(__name__)


class PreparationError(Exception):
    """Failure before inference started."""


def generate(task, folder):
    try:
        store, _ = hydrate({"project_id": task["project_id"], "payload": task["payload"]}, folder)
    except (KeyError, ValueError, OSError) as exc:
        raise PreparationError("无法准备本轮材料") from exc
    retriever = SnapshotRetriever(store, task["project_id"], None)
    agent = OllamaAgent(store, ProposalTools(store, retriever), model=task["model"] or None)
    agent.single_attempt = True
    result = agent.generate_section(task["project_id"], task["section_id"], persist=False)
    result["review_incomplete"] = review_incomplete(result)
    result["usage"] = store.get_token_stats(task["project_id"])
    result["usage_events"] = [
        {k: row[k] for k in ("task_type", "model", "prompt_tokens", "completion_tokens", "total_tokens", "latency_ms", "created_at")}
        for row in store.get_detailed_usage_logs(project_id=task["project_id"])
    ]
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


def deliver(client, path):
    receipt = json.loads(path.read_text("utf-8"))
    response = client.post(f"/internal/chapters/{path.stem}/finish",
                           headers={"X-Job-Attempt": receipt.pop("attempt")}, json=receipt)
    if response.status_code == 404:  # project deleted while the model was running
        path.unlink(missing_ok=True)
        return
    response.raise_for_status()
    path.unlink(missing_ok=True)


def run_once(client, folder, generator=generate):
    # Drain durable receipts first. Lost HTTP acknowledgements never repeat inference.
    for path in sorted(folder.glob("*.json")):
        deliver(client, path)
    response = client.post("/internal/chapters/claim")
    response.raise_for_status()
    if response.status_code == 204:
        return False
    task = response.json()
    with heartbeats(client, task), tempfile.TemporaryDirectory() as temporary:
        try:
            result = generator(task, Path(temporary))
            outcome = "completed"
        except PreparationError:
            outcome, result = "failed", {}
        except Exception:
            # The provider may already have processed a request. Leave the hold for review.
            log.warning("章节执行未取得完整回执，等待核对")
            outcome, result = "needs_review", {}
        save_receipt(folder, task, outcome, result)
    deliver(client, folder / (task["id"] + ".json"))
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
